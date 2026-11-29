"""Explicit scope-bound, delivered-offer consent; shared by web and SIP."""
import asyncio
import re
from dataclasses import dataclass
from uuid import uuid4

from .consultation import Consultation
from .crm import OperationStore
from .domain import Address, SessionState
from .trial_funnel import asking_application_progress, phrase_for, read_phone_input


@dataclass
class Proposal:
    kind: str
    key: str
    terms: dict
    prompt: str
    delivered: bool = False
    collecting_phone: bool = False
    phone: str | None = None
    phone_prefix: str | None = None
    phone_needs_groups: bool = False
    reminder: str | None = None
    contact_reminded: bool = False
    contact_deferred: bool = False

    @property
    def awaiting_number(self) -> bool:
        return self.collecting_phone and not (self.phone or self.phone_prefix or self.phone_needs_groups)

    def pause_contact(self) -> str:
        self.contact_deferred = True
        self.delivered = False
        return 'Пока отложим оформление. Когда захотите продолжить, можете продиктовать телефон.'

    def expected_prompt(self) -> str:
        return self.contact_prompt() if self.collecting_phone else self.reminder or self.prompt

    def answer_contact_question(self, answer: str) -> str:
        self.delivered = False
        if self.contact_reminded or self.contact_deferred:
            return answer
        self.contact_reminded = True
        return f'{answer} {self.contact_prompt()}'

    def contact_prompt(self) -> str:
        if self.phone:
            tail = ', '.join(self.phone[-4:])
            return f'Номер заканчивается на {tail}. Всё верно?'
        if self.phone_prefix:
            return 'Подскажите последние четыре цифры номера.'
        if self.phone_needs_groups:
            return 'Номер услышала не полностью. Продиктуйте первые семь цифр, включая код страны.'
        return 'На какой номер специалист может вам позвонить?'


_ALLOWED = {
    'order': {'да подключайте', 'подключайте', 'да оформляйте', 'оформляйте',
              'да оформляйте заявку на подключение', 'давайте оформим', 'да давайте оформим', 'да давайте'},
    'coverage_request': {'да проверьте адрес', 'проверьте адрес', 'да отправьте на проверку'},
    'handoff': {'да передайте специалисту', 'передайте специалисту'},
}
_ORDER_INTENT = re.compile(
    r'(?:(?:ну|да|хорошо|ладно|конечно|согласен|согласна|я понял[а]?) )*'
    r'(?:(?:давайте )?(?:оформим|оформляйте|подайте|подавайте)'
    r'|(?:я )?(?:готов[а]?|хочу) (?:оформить|оформлять|подать|оставить))'
    r'(?: (?:мне )?(?:заявку|заказ)(?: на (?:подключение(?: интернета)?|интернет))?)?(?: пожалуйста)?'
)
_COVERAGE_INTENT = re.compile(
    r'(?:да |хорошо )?(?:отправьте|передайте|оформите) (?:этот )?запрос на проверку(?: (?:адреса|дома))?'
)
_CONSULTED = re.compile(r'(?:да )?(?:я )?(?:все (?:уже )?(?:узнал[а]?|уяснил[а]?)|(?:уже )?все понятно)(?: уже)?')
_AFFIRM = {'да', 'да верно', 'верно', 'все верно', 'правильно', 'да правильно', 'да все верно'}
_CLOSE = {'нет', 'нет спасибо', 'больше ничего', 'нет больше ничего', 'вопросов нет',
          'нет вопросов', 'все понятно', 'все спасибо', 'это все', 'хорошего дня', 'до свидания'}
_FAREWELL = re.compile(
    r'(?:нет )?(?:(?:заявку не оформляйте|не оформляйте(?: заявку)?|не надо) )?'
    r'(?:спасибо )?(?:до свидания|до встречи|всего доброго|хорошего дня|пока)'
    r'|нет спасибо'
)
_STATUS_QUESTION = {'все готово', 'все уже готово', 'это все для заявки', 'чего еще не хватает'}
_CONTEXT_PROGRESS = re.compile(
    r'(?:это все что от меня надо|что еще (?:мне )?(?:нужно|надо)|что (?:мне )?нужно от меня|что дальше)'
)
_COVERAGE_ADDRESS = re.compile(
    r'(?:(?:повторите|напомните|подскажите)(?: пожалуйста)? )?'
    r'(?:какой адрес (?:вы будете проверять|будут проверять|будете проверять|проверят|отправите на проверку)'
    r'|по какому адресу (?:будет проверка|проверят подключение|будут проверять подключение))'
)
_PHONE_DECLINED = re.compile(
    r'(?:(?:я|нет|пока) )*(?:(?:не хочу|не буду|не готов[а]?) (?:пока )?'
    r'(?:давать|оставлять|называть|диктовать|сообщать|указывать) (?:свой )?(?:телефон|номер)(?: телефона)?'
    r'|(?:телефон|номер)(?: телефона)? (?:пока )?(?:не (?:дам|скажу|оставлю|хочу (?:давать|оставлять))))'
)
_INTRODUCTION = re.compile(
    r'(?:(?:а|да|ну) )?(?:меня зовут [а-я]+(?: [а-я]+)?|[а-я]+(?: [а-я]+)? меня зовут)'
)
_CONTACT_ACK = re.compile(r'(?:(?:ну|да) )*(?:все в целом(?: понятно)?|в целом(?: все)? понятно)')
_PHONE_VERIFIED = re.compile(
    r'(?:да )?(?:(?:этот |мой )?номер(?: телефона)? (?:верный|правильный|верен|правилен)'
    r'|(?:номер )?(?:записан|записали) (?:верно|правильно)|(?:вы )?правильно записали(?: номер)?)'
)
_ADDRESS_RECALL = re.compile(
    r'(?:какой (?:я )?адрес (?:я )?(?:сказал[аи]?|назвал[аи]?|вы (?:записали|услышали))'
    r'|какой у вас (?:записан )?адрес|повторите (?:мой )?адрес)'
)
_ORDER_FOLLOWUP = re.compile(
    r'(?:условия подключения|какие (?:у вас )?условия подключения|расскажите (?:про |об )?условия подключения'
    r'|подключить бы мне интернет|(?:я )?хочу подключить интернет)'
)
_SAVED = {
    'order': ('Заявка на подключение оформлена.', 'заявки',
              'Специалист сможет позвонить и согласовать подключение.'),
    'coverage_request': ('Запрос на проверку дома сохранён.', 'обращения',
                         'По этому запросу специалист сможет проверить, можно ли подключить дом.'),
    'handoff': ('Вопрос для специалиста записан.', 'обращения',
                'По номеру обращения можно уточнить статус вашего вопроса.'),
}
_NEXT_STEP = re.compile(
    r'\b(?:что дальше|какой следующий шаг|(?:что|чего) (?:мне )?(?:теперь )?(?:делать|ждать)'
    r'|как (?:со мной свяжутся|вы со мной свяжетесь)|когда (?:мне )?(?:позвонят|подключат))\b'
)


def is_phone_confirmation(phrase):
    return phrase in _AFFIRM or bool(_PHONE_VERIFIED.fullmatch(phrase))


class ConfirmedDialogue:
    def __init__(self, consultation: Consultation, store: OperationStore):
        self.consultation = consultation
        self.store = store
        self.proposal = None
        self.last_order = None
        self.heard_order = None
        self.receipt = None
        self.finished = False
        self.farewell = False

    @property
    def no_action(self):
        return self.finished or self.consultation.coverage_status == 'unavailable'

    @staticmethod
    def is_farewell(text):
        return bool(_FAREWELL.fullmatch(phrase_for(text)))

    def delivered(self, spoken_text: str | None = None):
        if self.proposal:
            if spoken_text is None or spoken_text.endswith(self.proposal.expected_prompt()):
                self.proposal.delivered = True
                if self.proposal.kind == 'order' and not self.proposal.collecting_phone:
                    self.heard_order = self.last_order

    def repeat(self, text: str) -> str:
        # A repeat request never confirms an order. The new playback must end
        # before an answer to the repeated prompt can count as consent.
        if self.proposal:
            self.proposal.delivered = False
            if self.proposal.kind == 'order' and not self.proposal.collecting_phone:
                self.heard_order = None
        return text

    def _current_order(self, state):
        if (not state.address or not state.active_offer or state.pending_clarification
                or self.consultation.coverage_status != 'available' or not self.last_order):
            return None
        request, offer, prompt, equipment = self.last_order
        selected = self.consultation.selected_equipment if self.consultation.discussing_equipment else None
        if (offer == state.active_offer and equipment == selected
                and request == self.consultation._request(state, state.address)):
            return prompt, equipment

    def _resume_order(self, state, *, accept_heard=False):
        if self.proposal and self.proposal.kind == 'order':
            p = self.proposal
            return self.repeat(p.expected_prompt())
        if terms := self._current_order(state):
            prompt, equipment = terms
            heard = self.heard_order is self.last_order
            self._propose(state, 'order', prompt, equipment=equipment)
            if accept_heard and heard:
                self.proposal.collecting_phone = True
                return self.proposal.contact_prompt()
            return prompt

    @property
    def masked_phone(self):
        phone = self.receipt.confirmed_terms.get('phone') if self.receipt else None
        return f'+7 ••• ••• {phone[-4:-2]} {phone[-2:]}' if phone else None

    @staticmethod
    def _without_proposal(state):
        if not state.address:
            return 'Заявку не создаю. Назовите адрес подключения.'
        if state.pending_clarification:
            return 'Уточните обозначение дома. Заявку не создаю.'
        if 'роутер' in state.needs:
            return 'Условия подключения без собственного роутера не подтверждены. Заявку не создаю.'
        return 'Адрес уже известен. Для заявки нужно подтвердить полные условия.'

    def _application_progress(self, state):
        p = self.proposal
        if p and p.kind == 'coverage_request':
            return self.repeat(f'Подключение ещё не подтверждено. Для проверки достаточно сказать «да, проверьте адрес». {p.prompt}')
        if state.pending_clarification:
            return 'Адрес записан не полностью. Уточните обозначение дома.'
        if not state.address:
            if street := self.consultation.pending_street:
                return f'{street[0].upper() + street[1:]} у меня уже есть. Для заявки нужен номер дома.'
            return 'Для заявки пока нет проверенного адреса. Назовите улицу и номер дома.'
        address = self.consultation.describe(state.address)
        if self.consultation.coverage_status == 'unavailable':
            return f'Адрес записан: {address}. Подключение там недоступно. Могу проверить другой адрес.'
        if self.consultation.coverage_status != 'available' or not state.active_offer:
            return f'Адрес записан: {address}. Для заявки ещё нужно подтвердить подключение и условия тарифа.'
        status = f'Адрес записан: {address}. Условия тарифа проверены. '
        if p and p.kind == 'order':
            if p.collecting_phone:
                return status + ('Номер записан, его нужно сверить. ' if p.phone else 'Осталось записать номер для связи. ') + p.contact_prompt()
            return status + 'Осталось согласовать условия и записать номер для связи. ' + p.expected_prompt()
        return status + 'Для заявки ещё нужно подтвердить условия и номер для связи.'

    async def respond(self, state: SessionState, text: str) -> str:
        phrase = phrase_for(text)
        if '?' not in text:
            if _ORDER_INTENT.fullmatch(phrase):
                phrase = 'оформляйте'
            elif _COVERAGE_INTENT.fullmatch(phrase):
                phrase = 'да проверьте адрес'
        if self.is_farewell(text):
            self.proposal = self.last_order = None
            self.finished = self.farewell = True
            if self.receipt:
                return 'Спасибо за звонок. Хорошего дня!'
            return ('Хорошо, заявку не оформляю. Хорошего дня!'
                    if 'оформляйте' in phrase or phrase == 'нет спасибо' else 'До свидания!')
        if self.receipt:
            return await self._after_save(state, text, phrase)
        if self.finished:
            return 'Обращение завершено без заявки.'
        if phrase == 'пока не оформляйте' or re.fullmatch(
                r'(?:я )?(?:пока )?не готов[а]? (?:оформлять|оформить|оставлять|оставить)(?: заявку)?', phrase):
            self.proposal = self.last_order = None
            return 'Хорошо, ничего не оформляю. Можем продолжить консультацию.'
        p = self.proposal
        if '?' in text and (phrase in _AFFIRM or any(phrase in words for words in _ALLOWED.values())
                            or _ORDER_INTENT.fullmatch(phrase) or _COVERAGE_INTENT.fullmatch(phrase)):
            return self.repeat(p.expected_prompt()) if p else self._without_proposal(state)
        followup = re.sub(r'^(?:(?:а|ну|угу|так|слушайте) )+', '', phrase)
        if _COVERAGE_ADDRESS.fullmatch(followup):
            if p and p.kind == 'coverage_request':
                return self.repeat(p.prompt)
            if state.address:
                address = self.consultation.describe(state.address)
                if self.consultation.coverage_status == 'unknown':
                    prompt = f'{address}. Подключение ещё не подтверждено. Отправить запрос на проверку дома?'
                    return self._propose(state, 'coverage_request', prompt)
                if p:
                    p.delivered = False
                if self.consultation.coverage_status == 'available':
                    return f'Записан адрес: {address}. По учебной базе подключение уже подтверждено.'
                return f'Записан адрес: {address}.'
            return 'Назовите улицу, дом и корпус для проверки адреса.'
        if _ADDRESS_RECALL.fullmatch(followup):
            if p:
                p.delivered = False
            if state.address:
                return f'Записала {self.consultation.describe(state.address)}. Всё верно?'
            if p and p.kind == 'coverage_request' and p.terms.get('address_text'):
                return f'Для ручной проверки записала адрес: {p.terms["address_text"]}. Всё верно?'
            if street := self.consultation.pending_street:
                return f'Записала улицу {street}. Какой номер дома?'
            return 'Адрес пока не записан. Назовите улицу и номер дома.'
        if asking_application_progress(phrase) or (
                (followup in _STATUS_QUESTION or _CONTEXT_PROGRESS.fullmatch(followup))
                and (p or state.address or self.consultation.connection_requested)):
            if not p and self._current_order(state):
                self._resume_order(state)
            return self._application_progress(state)
        if _CONSULTED.fullmatch(phrase) and p:
            if p.contact_deferred:
                return 'Хорошо, оформление отложено. Спасибо за звонок.'
            if p.kind == 'order' and p.delivered and not p.collecting_phone:
                p.reminder = 'Оформить заявку на выбранных условиях?'
            return self.repeat(p.expected_prompt())
        if _ORDER_FOLLOWUP.fullmatch(followup) and (reply := self._resume_order(state)):
            return reply
        if p and p.collecting_phone:
            if p.awaiting_number and '?' not in text:
                if _INTRODUCTION.fullmatch(phrase):
                    p.delivered = False
                    return 'Приятно познакомиться.'
                if _CONTACT_ACK.fullmatch(phrase):
                    return 'Хорошо.' if p.contact_deferred else p.pause_contact()
            if _PHONE_DECLINED.fullmatch(phrase):
                p.phone = p.phone_prefix = None
                p.phone_needs_groups = p.delivered = False
                p.contact_deferred = True
                return 'Хорошо, отложим оформление. Можем продолжить обсуждать тариф.'
            if reply := await self._collect_phone(state, p, text, phrase):
                return reply
        clarifying = state.pending_clarification is not None and phrase in {'да', 'нет'}
        if not clarifying and phrase in {'нет', 'не надо', 'не оформляйте', 'отказываюсь', 'не хочу', 'подумаю', 'я подумаю', 'мне надо подумать'}:
            self.proposal = None
            self.finished = True
            return 'Хорошо, ничего не оформляю.'
        if not clarifying and (phrase in _AFFIRM or any(phrase in words for words in _ALLOWED.values())):
            if not p:
                if self.consultation.coverage_status == 'unavailable':
                    return 'По этому адресу подключение недоступно. Могу проверить другой адрес.'
                if phrase in _ALLOWED['order'] and (reply := self._resume_order(state, accept_heard=phrase != 'да давайте')):
                    return reply
                if phrase in _AFFIRM and self._current_order(state) and self.heard_order is self.last_order:
                    return 'Вы хотите оформить заявку на озвученных условиях? Скажите «давайте оформим заявку».'

                return self._without_proposal(state)
            short_confirmation = phrase in _AFFIRM and (p.kind == 'order' or 'equipment' in p.terms)
            if not p.delivered or (phrase not in _ALLOWED[p.kind] and not short_confirmation):
                p.delivered = False
                return p.expected_prompt()
            if p.kind == 'order' or 'equipment' in p.terms:
                p.collecting_phone = True
                p.delivered = False
                return p.contact_prompt()
            return await self._save(state, p)
        if phrase in {'угу', 'да я слышу', 'я слышу', 'слышу'}:
            if p:
                p.delivered = False
                return p.expected_prompt()
            return self._without_proposal(state)
        self.proposal = None
        if phrase in {'хочу оператора', 'переведите на оператора', 'нужен специалист'}:
            kind, prompt = 'handoff', 'Передать специалисту ваш вопрос и собранные условия?'
        else:
            prompt = await self.consultation.respond(state, text)
            kind = self.consultation.proposed_action
            if not kind:
                if self.consultation.needs_rephrase:
                    if p:
                        self.proposal = p
                        if p.awaiting_number:
                            p.delivered = False
                            if p.contact_deferred:
                                return 'Не совсем разобрала. Что вы хотели сказать?'
                            if p.contact_reminded:
                                return p.pause_contact()
                            p.contact_reminded = True
                            return 'Я слушаю. Вы хотели что-то уточнить?'
                        if p.kind == 'order' and p.delivered and not p.collecting_phone:
                            p.reminder = 'Оформить заявку на выбранных условиях?'
                        return self.repeat(p.expected_prompt())
                    if state.address and self.consultation.presented_tariffs and not state.active_offer:
                        return 'Какой из двух тарифов вам подходит — первый или второй?'
                    if self._current_order(state):
                        return 'По вашему адресу есть предложение. Для перехода к оформлению скажите «оформляйте».'
                address = state.address.model_dump(mode='json') if state.address else None
                if (p and p.collecting_phone and not state.pending_clarification
                        and p.terms['address'] == address
                        and (p.kind != 'order' or (state.active_offer
                              and p.terms['offer'] == state.active_offer.model_dump(mode='json')
                              and p.terms['needs'] == state.needs))):
                    self.proposal = p
                    return p.answer_contact_question(prompt)
                return prompt
            if not state.address and kind != 'handoff' and not self.consultation.unresolved_address:
                return prompt
        equipment = (self.consultation.selected_equipment
                     if self.consultation.discussing_equipment and kind in {'order', 'handoff'} else None)
        if kind == 'order':
            self.last_order = (self.consultation._request(state, state.address), state.active_offer, prompt, equipment)
        if (kind == 'order' and p and p.collecting_phone and p.kind == 'order'
                and self.consultation.lookup_trace.get('quote') and p.terms['needs'] != state.needs
                and p.terms['offer'] == state.active_offer.model_dump(mode='json')
                and p.terms['address'] == state.address.model_dump(mode='json')
                and p.terms.get('equipment') == equipment
                and p.terms['budget_today'] == (str(state.budget_today) if state.budget_today is not None else None)
                and p.terms['monthly_budget'] == (str(state.monthly_budget) if state.monthly_budget is not None else None)):
            # A use case was added and the same price and offer were verified again.
            self.proposal = p
            p.terms.update(needs=list(state.needs), revisions=dict(state.revisions))
            return p.answer_contact_question(self.consultation.usage_advice(state))
        return self._propose(state, kind, prompt, question=text if kind == 'handoff' else None,
                             equipment=equipment)

    async def _collect_phone(self, state, p, text, phrase):
        contact = read_phone_input(text)
        if contact:
            p.contact_deferred = False
            prefix = p.phone[:-4] if p.phone else p.phone_prefix
            if contact.number:
                p.phone, p.phone_prefix = contact.number, None
            elif prefix and len(contact.digits) == 4 and not contact.explicit_prefix:
                p.phone, p.phone_prefix = prefix + contact.digits, None
            elif p.phone_needs_groups and len(contact.digits) == 7 and contact.digits.startswith(('7', '8')):
                p.phone, p.phone_prefix = None, '7' + contact.digits[1:]
            else:
                p.phone = None
                p.phone_prefix = contact.known_prefix or (p.phone_prefix if not contact.explicit_prefix else None)
            p.phone_needs_groups = not p.phone and not p.phone_prefix
        elif phrase in {'другой номер', 'номер другой', 'нет другой номер', 'нет номер другой'}:
            p.phone = p.phone_prefix = None
            p.phone_needs_groups = False
        elif p.phone and phrase in {'нет', 'неверно', 'неправильно', 'нет неверно', 'нет неправильно'}:
            p.phone, p.phone_prefix = None, p.phone[:-4]
        elif p.awaiting_number and (phrase in _AFFIRM or phrase in _ALLOWED[p.kind]):
            p.delivered = False
            if p.contact_deferred:
                if phrase in _AFFIRM or phrase == 'да давайте':
                    return 'Слушаю вас.'
                p.contact_deferred = p.contact_reminded = False
                return p.contact_prompt()
            if p.contact_reminded:
                return 'Слушаю.'
            p.contact_reminded = True
            return 'Можете продиктовать телефон по цифрам.'
        elif is_phone_confirmation(phrase):
            if p.phone and p.delivered and '?' not in text:
                return await self._save(state, p)
        elif phrase in _ALLOWED[p.kind]:
            p.contact_deferred = False
        else:
            return None
        p.contact_reminded = False
        p.delivered = False
        return p.contact_prompt()

    async def _save(self, state, p):
        if p.kind == 'order':
            if not p.phone or not p.delivered:
                return p.contact_prompt()
            address = state.address.model_dump(mode='json') if state.address else None
            offer = state.active_offer.model_dump(mode='json') if state.active_offer else None
            if (not address or not offer or state.pending_clarification or self.consultation.coverage_status != 'available'
                    or address != p.terms['address'] or offer != p.terms['offer'] or state.needs != p.terms['needs']):
                self.proposal = self.last_order = None
                return 'Данные подключения изменились. Проверим адрес и условия заново перед оформлением.'
        if p.phone:
            p.terms['phone'] = p.phone
        args = dict(session_id=state.context.session_id, operation_key=p.key,
                    operation_type=p.kind, confirmed_terms=p.terms)
        try:
            self.receipt = await asyncio.to_thread(self.store.record_operation, **args)
        except TimeoutError:
            self.receipt = await asyncio.to_thread(self.store.recover_operation, **args)
        self.proposal = None
        summary, label, next_step = _SAVED[p.kind]
        if p.kind == 'handoff' and p.phone:
            next_step = 'Специалист сможет связаться с вами по указанному номеру.'
        message = f'{summary} Номер {label} {self.receipt.spoken_reference}. {next_step}'
        return message if state.context.channel == 'sip' else message + ' Остались вопросы?'

    async def _after_save(self, state, text, phrase):
        self.finished = phrase in _CLOSE
        if self.finished:
            return 'Спасибо за звонок. Хорошего дня!'
        summary, label, next_step = _SAVED[self.receipt.operation_type]
        if _COVERAGE_ADDRESS.fullmatch(phrase) and self.receipt.operation_type == 'coverage_request':
            saved = self.receipt.confirmed_terms
            address = saved.get('address_text')
            if saved.get('address'):
                address = self.consultation.describe(Address.model_validate(saved['address']))
            if address:
                return f'Для проверки указан адрес: {address}. Номер обращения {self.receipt.spoken_reference}.'
        phone = self.receipt.confirmed_terms.get('phone')
        if phone and re.search(r'\b(?:телефон\w*|(?:какой|какому) номер (?:вы |будут )?(?:записал\w*|позвон\w*))\b', phrase):
            return f'Номер для связи заканчивается на {", ".join(phone[-4:])}.'
        if self.receipt.operation_type == 'handoff' and phone:
            next_step = 'Специалист сможет связаться с вами по указанному номеру.'
        if _NEXT_STEP.search(phrase):
            if re.search(r'\bкогда\b', phrase):
                return 'Время пока не назначено. ' + next_step
            return next_step + ' Могу ещё с чем-нибудь помочь?'
        if re.search(r'\b(?:что (?:значит|означает)|зачем нужен) (?:этот )?номер\b', phrase):
            subject = {'order': 'вашу заявку', 'coverage_request': 'запрос на проверку дома',
                       'handoff': 'ваш вопрос'}[self.receipt.operation_type]
            return f'Это номер {label}. По нему можно найти {subject} в журнале.'
        if re.search(r'\b(?:номер|идентификатор)\b', phrase) or phrase in _ALLOWED[self.receipt.operation_type]:
            return f'{summary} Номер {label} {self.receipt.spoken_reference}. По нему можно найти обращение.'
        answer = await self.consultation.respond(state.model_copy(deep=True), text)
        if self.consultation.proposed_action:
            return 'Обращение уже сохранено. Что хотите уточнить по нему?'
        return answer

    def _propose(self, state, kind, prompt, *, question=None, equipment=None):
        self.heard_order = None
        self.proposal = Proposal(kind, uuid4().hex, {
            'address': state.address.model_dump(mode='json') if state.address else None,
            'address_text': self.consultation.unresolved_address if not state.address else None,
            'offer': state.active_offer.model_dump(mode='json') if state.active_offer and kind == 'order' else None,
            'budget_today': str(state.budget_today) if state.budget_today is not None else None,
            'monthly_budget': str(state.monthly_budget) if state.monthly_budget is not None else None,
            'revisions': dict(state.revisions), 'prompt': prompt, 'needs': list(state.needs),
        }, prompt)
        if question is not None:
            self.proposal.terms['question'] = question
        if equipment:
            self.proposal.terms['equipment'] = dict(equipment)
        return prompt
