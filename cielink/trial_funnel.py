"""Deterministic next steps for the read-only consultation trial."""
import json
import re
from dataclasses import dataclass
from decimal import Decimal

from .equipment_intent import classify_equipment
from .quotes import FIXTURES

ROUTERS = json.loads((FIXTURES / 'equipment.json').read_text(encoding='utf-8'))
PRODUCTS = {item['id']: item for item in json.loads(
    (FIXTURES / 'catalog.json').read_text(encoding='utf-8'))['offers']}
_PROMO = re.compile(r'\b(?:акци\w*|скид\w*|промокод\w*)\b')
_CONNECTION = re.compile(r'\b(?:интернет\w*|вай\s*фай)\b')
_CONNECT = re.compile(r'\b(?:подключ\w*|провести|поставить|установить|себе поставить)\b')
_CONNECTION_SHORT = re.compile(
    r'(?:(?:а|ну|да) )?(?:(?:(?:меня|я) )?интересует (?:новое )?подключение(?: интернета)?'
    r'|(?:новое )?подключение(?: интернета)?(?: интересует)?|подключить(?: интернет)?)'
)
_APPLICATION_REQUEST = re.compile(
    r'\b(?:(?:оставить|оформить|подать|создать|сделать) (?:новую )?заявку'
    r'|заявку (?:оставить|оформить|подать|создать|сделать))\b'
)
_NOT_NEW = re.compile(
    r'\b(?:не (?:хочу|надо|нужно|интересует|могу|буду|оформляйте|подключайте|подключ\w*|оформ\w*|оставл\w*)'
    r'|статус заявки|моя заявка|отмен\w*|уже (?:подключ\w*|оформ\w*|остав\w*)|не работает)\b'
)

_YES = re.compile(r'(?:ну )?(?:да(?: да| готов[а]?| подходит| верно| правильно| конечно| давайте| оформляйте)?|'
                  r'верно|в[сc][её] верно|правильно|подходит|согласен|согласна|давайте|готов[а]?|оформляйте)')
_NEXT = re.compile(r'(?:ну )?(?:давайте )?(?:что дальше|какой следующий шаг|продолжим)')
_NO = re.compile(r'^(?:нет(?:$| это| номер)|не надо\b|не оформляйте\b|не хочу\b|пока не\b|я подумаю\b)')
_PHONE = re.compile(r'^(?:(?:мой |тестовый |номер |телефона |телефон |плюс )+)?([+\d() -]+)$')
_PHONE_CORRECTION = re.compile(r'^(?:(?:ой|нет|точнее|поправка|последние четыре цифры)[ ,.:!-]+)+')
_PHONE_PREFIX = re.compile(r'^\+?[78][ -]+\(?([0-9]{3})\)?[ -]+([0-9]{3})(?=$|[ -])')
_GREETING_PREFIX = re.compile(r'^(?:(?:алло|здравствуйте|привет|добрый день|добрый вечер|доброе утро) )+')
_DIGITS = dict(zip('ноль один два три четыре пять шесть семь восемь девять'.split(), '0123456789'))
_TEENS = dict(zip(('десять одиннадцать двенадцать тринадцать четырнадцать пятнадцать шестнадцать '
                  'семнадцать восемнадцать девятнадцать').split(), range(10, 20)))
_TENS = dict(zip('двадцать тридцать сорок пятьдесят шестьдесят семьдесят восемьдесят девяносто'.split(), range(20, 100, 10)))
_HUNDREDS = dict(zip('сто двести триста четыреста пятьсот шестьсот семьсот восемьсот девятьсот'.split(), range(100, 1000, 100)))
_UNITS_WORD = '|'.join(word for word in _DIGITS if word != 'ноль')
_BELOW_HUNDRED = rf"(?:{'|'.join(_TEENS)}|(?:{'|'.join(_TENS)})(?: (?:{_UNITS_WORD}))?|{_UNITS_WORD})"
_PHONE_WORDS = re.compile(rf"\b(?:(?:{'|'.join(_HUNDREDS)})(?: {_BELOW_HUNDRED})?|{_BELOW_HUNDRED}|ноль)\b")
_PHONE_NUMBERS = {**_TEENS, **_TENS, **_HUNDREDS, **{word: int(value) for word, value in _DIGITS.items()}}


def asking_application_progress(phrase: str) -> bool:
    return bool(re.search(
        r'\b(?:что (?:вы )?(?:уже )?(?:записали|собрали)|какие данные (?:есть|нужны|вы собрали)|'
        r'чего не хватает|(?:все|все ли) данные|все (?:готово|нормально) (?:для|с) заявк\w*)\b', phrase
    ))


def phrase_for(text: str) -> str:
    return ' '.join(re.sub(r'[^\w+]+', ' ', text.casefold().replace('ё', 'е')).split())


@dataclass(frozen=True)
class PhoneInput:
    digits: str
    explicit_prefix: bool
    correction: bool
    known_prefix: str | None

    @property
    def number(self) -> str | None:
        if len(self.digits) == 11 and self.digits[0] in '78':
            return '7' + self.digits[1:]
        if len(self.digits) == 10 and not self.explicit_prefix:
            return '7' + self.digits
        return None


def read_phone_input(text: str) -> PhoneInput | None:
    text = ' '.join(text.casefold().replace('ё', 'е').split())
    text, correction = _PHONE_CORRECTION.subn('', text.strip(' .,!?'))
    text = re.sub(r'^(?:запишите|да вот|вот)[ ,:]+', '', text)
    text = _PHONE_WORDS.sub(lambda match: str(sum(_PHONE_NUMBERS[word] for word in match[0].split())), text)
    text = re.sub(r',\s*(?=\d)', ' ', text)
    match = _PHONE.fullmatch(text)
    if not match:
        return None
    spoken = match[1].strip()
    digits = ''.join(re.findall(r'[0-9]', spoken))
    if not digits:
        return None
    explicit_prefix = (spoken.startswith('+') or text.startswith('плюс ')
                       or (len(digits) >= 7 and bool(re.match(r'^[78][ -]', spoken))))
    lead = _PHONE_PREFIX.match(spoken)
    known_prefix = '7' + lead[1] + lead[2] if lead and 7 <= len(digits) < 11 else None
    return PhoneInput(digits, explicit_prefix, bool(correction), known_prefix)


def bill(offer: dict) -> str:
    periods = offer['periods']
    first = periods[0]
    if not first['months']:
        return f"{first['monthly_price']} рублей в месяц"
    duration = first['months']
    ending = 'месяцев' if 11 <= duration % 100 <= 14 else {1: 'месяц', 2: 'месяца', 3: 'месяца', 4: 'месяца'}.get(duration % 10, 'месяцев')
    length = 'первый месяц' if duration == 1 else f'первые {duration} {ending}'
    return f"{length} по {first['monthly_price']} рублей, затем {periods[-1]['monthly_price']} рублей в месяц"


@dataclass
class TrialFunnel:
    stage: str = 'idle'
    router: dict | None = None
    phone: str | None = None
    phone_prefix: str | None = None
    delivered: bool = False
    promo_followup: bool = False

    def reset_for_address(self, offer: dict | None):
        self.stage = 'equipment' if offer else 'idle'
        self.phone = self.phone_prefix = self.router = None
        self.delivered = self.promo_followup = False

    @property
    def masked_phone(self):
        return f'+7 ••• ••• {self.phone[-4:-2]} {self.phone[-2:]}' if self.phone else None

    def question(self, offer: dict) -> str:
        if self.stage == 'equipment':
            return 'Будете пользоваться своим роутером или подобрать вам вариант?'
        if self.stage == 'router_pick':
            return 'Какой вариант вам подходит?'
        if self.stage == 'terms':
            advance = Decimal(offer['advance'])
            charges = sum(map(Decimal, offer['mandatory_charges'].values()))
            equipment = self.router['price_rub'] if self.router else 0
            router_terms = (f' В эту сумму входит {advance} рублей на счёт и {equipment} рублей за роутер.'
                            if equipment and not charges else '')
            return f'При подключении — {advance + charges + equipment} рублей.{router_terms} Интернет — {bill(offer)}. Вам подходят условия?'
        if self.stage == 'phone':
            if self.phone_prefix:
                return 'Продиктуйте, пожалуйста, последние четыре цифры номера.'
            return 'Назовите, пожалуйста, тестовый номер телефона для заявки.'
        if self.stage == 'phone_confirm':
            tail = ', '.join(list(self.phone[-4:]))
            return f'Номер заканчивается на {tail}. Я правильно записал?'
        if self.stage == 'application':
            return 'Номер подтверждён. Оформляем учебную заявку на подключение?'
        return ''

    def _advance(self, stage: str, offer: dict) -> str:
        self.stage = stage
        return self.question(offer)

    def _promotions(self, facts: dict) -> str:
        if not facts:
            return 'Акцию проверю по адресу. Назовите улицу и номер дома, пожалуйста.'
        if facts.get('coverage_status') != 'available':
            return 'По этому адресу акцию пока подтвердить не могу.'
        offers = facts.get('offers') or ([facts['offer']] if facts.get('offer') else [])
        promotion = next((offer for offer in offers if offer['periods'][0]['months']), None)
        if promotion:
            return f'Да, по этому адресу есть учебная акция: {bill(promotion)}.'
        if offers:
            return f'По этому адресу скидка не подтверждена. Подтверждённый тариф стоит {bill(offers[0])}.'
        return 'Подтверждённых условий акции по этому адресу пока нет.'

    async def reply(self, text: str, phrase: str, facts: dict, contact: PhoneInput | None) -> tuple[str, str] | None:
        promo = _PROMO.search(phrase) or (self.promo_followup and phrase in {'есть', 'точно', 'есть или нет', 'или нет'})
        self.promo_followup = bool(promo)
        if promo:
            return self._promotions(facts), 'catalog:promotion'
        offer = facts.get('offer')
        intent = _GREETING_PREFIX.sub('', phrase)
        wants_connection = not _NOT_NEW.search(intent) and (
            _CONNECTION_SHORT.fullmatch(intent) or _APPLICATION_REQUEST.search(intent)
            or (_CONNECTION.search(intent) and _CONNECT.search(intent))
            or intent == 'интернет' or (' ' + intent).endswith((' хотел бы подключить', ' хочу подключить'))
        )
        if phrase in {'алло', 'алё', 'але', 'слышно', 'вы меня слышите'}:
            question = self.question(offer) if offer else ''
            return ('Да, я вас слышу. ' + question).strip(), 'funnel:ping'
        if not offer:
            if asking_application_progress(phrase):
                if not facts.get('address'):
                    self.stage = 'address'
                    return 'Пока не подтверждён адрес. Назовите улицу и номер дома для проверки.', 'funnel:address'
                return 'Адрес записан. Для заявки ещё нужно подтвердить возможность подключения и тариф.', 'funnel:progress'
            if wants_connection and not facts:
                self.stage = 'address'
                return 'Подскажу. По какому адресу хотите подключить интернет?', 'funnel:address'
            if phrase in {'не', 'нет'} and self.stage == 'address':
                return 'Хорошо. Если захотите проверить подключение, назовите улицу и номер дома.', 'funnel:address'
            if wants_connection and facts:
                if facts.get('coverage_status') == 'unavailable':
                    return 'По этому адресу подключение недоступно. Проверим другой адрес?', 'funnel:address'
                return 'Для этого дома пока нет подтверждённых условий. Хотите проверить другой адрес?', 'funnel:address'
            if not facts and ((self.stage == 'router_pick' and re.search(r'перв|втор|базов|двухдиапазон|разниц|лучше|вариант', phrase)) or re.search(r'роутер.*(?:стоит|цен|вариант)|(?:стоит|цен|вариант|поставить|нужен)\w*.*роутер', phrase)):
                intent = await classify_equipment(text)
                if intent in {'first', 'second', 'basic', 'dual-band'}:
                    product = ROUTERS[int(intent in {'second', 'dual-band'})]
                    return f'{product["name"]} стоит {product["price_rub"]} рублей разово. Хотите также проверить подключение по адресу?', 'catalog:equipment'
                return self._router_list(), 'funnel:router_pick'
            return None
        if self.stage == 'completed':
            return '', 'funnel:completed'
        if asking_application_progress(phrase):
            progress = 'Адрес и тариф проверены. '
            if self.stage == 'application':
                progress += 'Номер для связи подтверждён. '
            elif self.phone:
                progress += 'Номер для связи записан, осталось сверить его. '
            else:
                progress += 'Номер для связи ещё не подтверждён. '
            return progress + self.question(offer), 'funnel:progress'
        if self.stage in {'phone', 'phone_confirm', 'application'}:
            if contact:
                if number := contact.number:
                    self.phone = number
                    self.phone_prefix = None
                    return self._advance('phone_confirm', offer), 'funnel:phone_confirm'
                if contact.known_prefix:
                    self.phone = None
                    self.phone_prefix = contact.known_prefix
                    return self._advance('phone', offer), 'funnel:phone'
                prefix = self.phone[:-4] if self.phone else self.phone_prefix
                if prefix and len(contact.digits) == 4 and (self.stage != 'application' or contact.correction):
                    self.phone = prefix + contact.digits
                    self.phone_prefix = None
                    return self._advance('phone_confirm', offer), 'funnel:phone_confirm'
                if self.stage != 'application' or contact.correction:
                    self.phone = None
                    self.phone_prefix = prefix
                    return self._advance('phone', offer), 'funnel:phone_retry'
            if self.stage == 'phone_confirm' and (phrase == 'не' or _NO.search(phrase)):
                self.phone_prefix = self.phone[:-4]
                self.phone = None
                return self._advance('phone', offer), 'funnel:phone'
            if self.stage == 'phone' and re.search(r'\d|телефон|номер', phrase) and not _NO.search(phrase):
                return self.question(offer), 'funnel:phone_retry'
            if wants_connection:
                return self.question(offer), f'funnel:{self.stage}'
        if _NO.search(phrase) and self.stage in {'terms', 'phone', 'application'}:
            self.phone = self.phone_prefix = None
            self.stage = 'paused'
            return 'Хорошо, заявку пока не оформляю. Если появятся вопросы по условиям, подскажу.', 'funnel:paused'
        resume = _NEXT.fullmatch(phrase) or re.fullmatch(r'(?:давайте )?оформим|оформить|оформляем', phrase)
        if resume or (wants_connection and _APPLICATION_REQUEST.search(phrase)):
            if self.stage == 'paused':
                return self._advance('terms', offer), 'funnel:terms'
            if question := self.question(offer):
                return question, f'funnel:{self.stage}'
        if _YES.fullmatch(phrase):
            if self.stage in {'terms', 'phone_confirm', 'application'} and not self.delivered:
                return self.question(offer), f'funnel:{self.stage}'
            if self.stage == 'terms':
                return self._advance('phone', offer), 'funnel:phone'
            if self.stage == 'phone_confirm':
                return self._advance('application', offer), 'funnel:application'
            if self.stage == 'application':
                if not self.phone:
                    return self._advance('phone', offer), 'funnel:phone'
                return '', 'funnel:commit'
            if self.stage == 'equipment':
                return self._router_list(), 'funnel:router_pick'
            if self.stage in {'router_pick', 'phone'}:
                return self.question(offer), f'funnel:{self.stage}'
        if re.search(r'\b(?:свой|собственн\w*)\s+(?:вай\s*фай|роутер\w*)\b|\bроутер\w*\s+(?:уже\s+)?есть\b', phrase):
            self.router = self.phone = None
            return self._advance('terms', offer), 'funnel:terms'
        equipment_discussion = self.stage in {'equipment', 'router_pick'} or 'роутер' in phrase
        if equipment_discussion:
            option = re.search(r'\b(перв\w*|втор\w*|базов\w*|двухдиапазон\w*)\b', phrase)
            asking_price = re.search(r'\b(?:сколько|стоит|цена)\b', phrase)
            short_followup = re.fullmatch(r'а (?:первый|второй)(?: вариант)?', phrase)
            if option and (asking_price or short_followup):
                product = ROUTERS[int(option[0].startswith(('втор', 'двухдиапазон')))]
                return f'{product["name"]} стоит {product["price_rub"]} рублей разово. ' + self.question(offer), 'catalog:equipment'
            cleaned = re.sub(r'\s+(?:возьм[её]м|берем|возьму)(?:[ .]+что ли)?[.! ]*$', '', text, flags=re.I)
            intent = await classify_equipment(cleaned)
            labels = {'first': 0, 'second': 1, 'basic': 0, 'dual-band': 1}
            if intent in labels:
                self.router = ROUTERS[labels[intent]]
                self.phone = None
                return f'Выбрали {self.router["name"]}. ' + self._advance('terms', offer), 'funnel:terms'
            if re.search(r'\b(?:лучше|разница|отлич\w*)\b', phrase):
                self.stage = 'router_pick'
                return ('Для обычных домашних задач подойдёт базовый. Двухдиапазонный поддерживает два диапазона Wi-Fi. '
                        'Какой вам ближе?'), 'catalog:equipment'
            if re.search(r'\b(?:подберем|подберите|подобрать|покажите|варианты|какие роутеры|нет роутера)\b', phrase):
                return self._router_list(), 'funnel:router_pick'
        if 'вообще' not in phrase and re.search(r'\b(?:тариф\w*|играть|скорост\w*)\b|\b(?:давайте|беру|возьмем)\s+(?:вот\s+)?\d{2,4}\b', phrase):
            return self._tariff(phrase, offer), 'catalog:tariff'
        if self.stage in {'phone', 'phone_confirm', 'application'} and not text.rstrip().endswith('?'):
            return 'Давайте продолжим. ' + self.question(offer), f'funnel:{self.stage}'
        return None

    def _router_list(self):
        self.stage = 'router_pick'
        choices = ', '.join(f'{item["name"]} — {item["price_rub"]} рублей' for item in ROUTERS)
        return f'{choices}. За роутер платите один раз. Какой вариант вам подходит?'

    def _tariff(self, phrase: str, offer: dict):
        product = PRODUCTS[offer['offer_id']]
        speeds = product['speed_options_mbps']
        asked = re.search(r'\b(\d{2,4})\b', phrase)
        if asked and int(asked[1]) not in speeds:
            prefix = 'Такую скорость по вашему адресу я подтвердить не могу. '
        else:
            prefix = ''
        return prefix + f'По адресу подтверждён тариф со скоростью до {max(speeds)} мегабит в секунду, {bill(offer)}. ' + self.question(offer)
