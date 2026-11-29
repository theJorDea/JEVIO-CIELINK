"""Reconcile a saved training application with the customer's final turns."""
import re
from collections.abc import Mapping

from .addresses import DemoAddressAdapter
from .consultation import normalize_address_utterance, split_household_needs
from .consent import is_phone_confirmation
from .trial_address_turn import AddressDraft
from .trial_funnel import PRODUCTS, phrase_for, read_phone_input
from .voice_routing import split_social

_TYPES = {
    'квартира': r'\b(?:квартир[аеуы]|в квартиру|для квартиры)\b',
    'частный дом': r'\bчастн(?:ый|ом|ого) дом[ае]?\b',
    'бизнес': r'\b(?:для бизнеса|для офиса|в офис|для юридического лица)\b',
}
_ROUTERS = (
    ('basic', 'Базовый Wi-Fi', r'\b(?:базов\w*|первый вариант)\b'),
    ('dual-band', 'Двухдиапазонный Wi-Fi', r'\b(?:двухдиапазон\w*|второй вариант)\b'),
    ('own', 'Свой роутер', r'\b(?:свой|собственн\w*) роутер\w*\b'),
)
_CHOICE = re.compile(r'\b(?:выбираю|выберу|беру|возьму|возьмем|давайте|хочу|у меня)\b')
_PHONE_PROMPT = re.compile(r'\b(?:номер (?:телефона|для связи)|номер заканчивается|последние четыре цифры|на какой номер)\b', re.I)
_SPEED_CHOICE = re.compile(r'(?:ну )?(?:давайте|выбираю|возьму|беру) (?:тариф |вот |на )?(\d{2,4})(?: мегабит\w*| мбит)?')
_PHONE_STEP = re.compile(r'\b(?:нет|неверно|неправильно|другой номер)\b')
_ADDRESS_COMPONENT = re.compile(r'\b(?:литера|строение|дробь)\b')
_ADDRESS_DETAIL = re.compile(r'\b(?:дом|корпус|улица|проспект|переулок)\s+(?!(?:та же|прежняя)\b)\w+')


def _address_evidence(draft, text):
    """Parse only what the caller said. The saved address is never a parsing hint."""
    body, social = split_social(text)
    if social or not body:
        return None
    question = '?' in body
    body, _ = split_household_needs(body, DemoAddressAdapter.split_street)
    statement = normalize_address_utterance(body, known_corpus=draft.corpus)
    if not statement:
        return None
    detail = bool(_ADDRESS_DETAIL.search(statement))
    uncertain = detail and re.search(r'\b(?:или|либо|не уверен[а]?|не помню|возможно)\b', statement)
    if question and not uncertain:
        return None
    if not uncertain and not _ADDRESS_COMPONENT.search(statement):
        if result := draft.update(statement):
            return result
    # When a subsequent address change cannot be verified, the old address no
    # longer proves a match. Questions about a tariff leave the evidence intact.
    if uncertain or _ADDRESS_COMPONENT.search(statement) or (
            detail and not re.search(
                r'\b(?:сколько|како[йея]|почему|где|можно ли|подскажите|будут проверять)\b', statement)):
        draft.street = draft.house = draft.corpus = None
        return 'ask', None
    return None


def _address_key(text):
    if not isinstance(text, str) or _ADDRESS_COMPONENT.search(phrase_for(text)):
        return None
    draft = AddressDraft()
    result = draft.update(text)
    if not result or result[0] != 'lookup':
        return None
    return phrase_for(result[1])


def _phone_tail(value):
    if not isinstance(value, str):
        return None
    digits = ''.join(re.findall(r'[0-9]', value))
    if len(digits) >= 4:
        return digits[-4:]
    return None


class _SpokenContact:
    def __init__(self):
        self.contact = self.prefix = self.readback = self.confirmed = None
        self.in_phone_step = False

    def observe(self, kind, text, offset):
        if kind in ('reply_generated', 'playback_started', 'playback_interrupted'):
            self.readback = None
        if not isinstance(text, str) or not text.strip():
            return False
        if kind in {'playback_ended', 'text_displayed'}:
            self.in_phone_step = bool(_PHONE_PROMPT.search(text))
            tail = re.search(r'номер заканчивается на\s+((?:\d[ ,]*){4})(?![ ,]*\d)', text, re.I)
            self.readback = re.sub(r'\D', '', tail[1]) if tail else None
        if kind != 'final' or not self.in_phone_step:
            return False
        phrase = phrase_for(text)
        if number := read_phone_input(text):
            self.readback = self.confirmed = None
            if number.number:
                self.contact = (number.number, offset)
                self.prefix = number.number[:-4]
            elif len(number.digits) == 4 and self.prefix:
                self.contact = (self.prefix + number.digits, offset)
            else:
                self.contact = None
                self.prefix = number.known_prefix
            return True
        if _PHONE_STEP.fullmatch(phrase):
            self.contact = self.confirmed = self.readback = None
            if 'другой номер' in phrase:
                self.prefix = None
            return True
        if self.contact and self.readback == self.contact[0][-4:] and '?' not in text and is_phone_confirmation(phrase):
            self.confirmed = self.contact[0]
        self.readback = None
        return False


def detail_phone(session, events, *, receipt_linked):
    receipt = session.get('receipt')
    if receipt_linked and isinstance(receipt, dict):
        terms = receipt.get('confirmed_terms')
        saved = terms.get('phone') if isinstance(terms, dict) else None
        if isinstance(saved, str) and (parsed := read_phone_input(saved)) and parsed.number:
            return '+' + parsed.number
    stored = session.get('phone')
    if isinstance(stored, str) and (parsed := read_phone_input(stored)) and parsed.number:
        return '+' + parsed.number
    tail = _phone_tail(stored)
    if not tail:
        return None
    spoken = _SpokenContact()
    for event in events:
        spoken.observe(event['type'], event.get('text'), event['offset_ms'])
    if spoken.confirmed and spoken.confirmed[-4:] == tail:
        return '+' + spoken.confirmed
    return None


def verify_application(session, events, *, demo_equipment=None):
    """Return evidence and unresolved fields. Never write to CRM or infer missing digits."""
    if session.get('outcome') not in {'order', 'demo_application'}:
        return None
    receipt = session.get('receipt')
    terms = (receipt.get('confirmed_terms') or {}) if isinstance(receipt, Mapping) else {}
    draft = AddressDraft()
    address = property_type = router = speed = None
    spoken = _SpokenContact()
    for event in events:
        text = event.get('text')
        kind, ms = event['type'], event['offset_ms']
        if spoken.observe(kind, text, ms) or kind != 'final' or not isinstance(text, str) or not text.strip():
            continue
        phrase = phrase_for(text)
        if result := _address_evidence(draft, text):
            address = (result[1], ms) if result[0] == 'lookup' else None
        for label, pattern in _TYPES.items():
            if re.search(pattern, phrase) and '?' not in text and not phrase.startswith('не '):
                property_type = (label, ms)
        if '?' not in text and _CHOICE.search(phrase) and not phrase.startswith('не '):
            for option, label, pattern in _ROUTERS:
                if re.search(pattern, phrase):
                    router = ((option, label), ms)
            if requested_speed := _SPEED_CHOICE.fullmatch(phrase):
                speed = (int(requested_speed[1]), ms)

    saved_address = session.get('address')
    stored = terms.get('address')
    if isinstance(stored, Mapping) and stored.get('street') and stored.get('house'):
        components = [('корпус', 'corpus'), ('литера', 'letter'), ('строение', 'structure'), ('дробь', 'fraction')]
        saved_address = ', '.join([f"{stored['street']}, дом {stored['house']}",
                                   *(f'{label} {stored[field]}' for label, field in components if stored.get(field))])
    saved_phone = terms.get('phone') or session.get('phone')
    evidence_address, evidence_ms = address or (None, None)
    address_key = _address_key(saved_address)
    if address_key is None or evidence_address is None:
        address_status = 'unverified'
    elif address_key == phrase_for(evidence_address):
        address_status = 'match'
    else:
        address_status = 'mismatch'

    fields = [{'field': 'address', 'label': 'Адрес', 'status': address_status, 'offset_ms': evidence_ms,
               'heard': evidence_address if address_status == 'mismatch' else None}]
    saved_tail = _phone_tail(saved_phone)
    heard_number, contact_ms = spoken.contact or (None, None)
    saved_contact = read_phone_input(saved_phone) if isinstance(saved_phone, str) else None
    phone_status = 'unverified'
    if heard_number and saved_tail:
        same = (heard_number == saved_contact.number if saved_contact and saved_contact.number
                else heard_number[-4:] == saved_tail)
        phone_status = 'match' if same else 'mismatch'
    heard_phone = None
    if phone_status == 'mismatch':
        heard_phone = ('отличаются цифры перед последними четырьмя' if heard_number[-4:] == saved_tail
                       else '•• ' + heard_number[-4:])
    fields.append({'field': 'phone', 'label': 'Телефон', 'status': phone_status, 'offset_ms': contact_ms,
                   'heard': heard_phone})

    equipment = terms.get('equipment') or demo_equipment
    if isinstance(equipment, Mapping) and router:
        (option, name), offset = router
        if equipment.get('id') and option != equipment['id']:
            fields.append({'field': 'router', 'label': 'Роутер', 'status': 'mismatch', 'offset_ms': offset,
                           'heard': name})

    offer = terms.get('offer') or session.get('offer')
    if speed and isinstance(offer, Mapping):
        value, offset = speed
        allowed = PRODUCTS.get(offer.get('offer_id'), {}).get('speed_options_mbps', [])
        if allowed and value not in allowed:
            fields.append({'field': 'tariff', 'label': 'Тариф', 'status': 'mismatch', 'offset_ms': offset,
                           'heard': f'{value} Мбит/с'})

    if property_type and session.get('connection_type'):
        label, offset = property_type
        if phrase_for(str(session['connection_type'])) in _TYPES and phrase_for(str(session['connection_type'])) != label:
            fields.append({'field': 'connection_type', 'label': 'Тип подключения', 'status': 'mismatch',
                           'offset_ms': offset, 'heard': label})

    return {
        'status': 'review' if any(field['status'] != 'match' for field in fields) else 'checked',
        'phone_scope': 'full' if saved_contact and saved_contact.number else 'last_four',
        'connection_type': property_type[0] if property_type else None,
        'equipment': {'name': equipment.get('name'), 'price_rub': equipment.get('price_rub')}
                     if isinstance(equipment, Mapping) else None,
        'fields': fields,
    }
