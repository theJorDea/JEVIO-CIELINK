import asyncio
from uuid import uuid4
import pytest
from cielink.domain import SessionState, SessionContext
from cielink.domain import UnresolvedAddress
from cielink.consultation import Consultation
from cielink.consent import ConfirmedDialogue
from cielink.quotes import FixtureQuoteAdapter
from cielink.crm import OperationStore
from cielink.review import _audit_delivery


@pytest.fixture
def case():
    from tempfile import NamedTemporaryFile
    from pathlib import Path
    with NamedTemporaryFile(delete=False) as f:
        path = Path(f.name)
    try:
        store = OperationStore(f'sqlite:///{path}')
        state = SessionState(context=SessionContext(session_id=uuid4().hex, channel='web'))
        dialogue = ConfirmedDialogue(Consultation(FixtureQuoteAdapter()), store)
        yield dialogue, lambda text: asyncio.run(dialogue.respond(state, text)), store
    finally:
        path.unlink(missing_ok=True)


def test_interrupted_terms_cannot_be_accepted_and_ack_is_not_consent(case):
    d, say, store = case
    terms = say('Учебная 18 корпус один')
    assert all(s in terms for s in ('внести 1700 рублей', 'доплат нет', '1700 рублей в месяц', 'свой роутер'))
    key = d.proposal.key
    assert say('да, подключайте') == terms  # client interrupted before price
    d.delivered()
    assert say('да, я слышу') == terms and store.lookup_operation(key) is None
    d.delivered()
    assert 'на какой номер' in say('да').lower()
    assert store.lookup_operation(key) is None
    contact = say('8 900 000 12 34')
    assert '1, 2, 3, 4' in contact
    assert say('да, верно') == contact and store.lookup_operation(key) is None
    d.delivered()
    answer = say('да, верно')
    receipt = store.lookup_operation(key)
    assert receipt.confirmed_terms['prompt'] == terms and receipt.confirmed_terms['phone'] == '79000001234'
    assert receipt.operation_type == 'order' and f'Номер заявки {receipt.spoken_reference}.' in answer
    assert f'Номер заявки {receipt.spoken_reference}.' in say('да, подключайте')


def test_speaks_naturally_and_audits_the_same_quote(case):
    dialogue, say, store = case
    assert say('Алло.').startswith('Да, я вас слышу.')
    assert say('Как у тебя дела?').startswith('Всё хорошо, спасибо!')
    assert say('Okay.') == 'Хорошо, я слушаю.'
    assert dialogue.proposal is None

    reply = say('Здравствуйте, улица Учебная, дом 18, корпус первый.')
    proposal = dialogue.proposal
    assert proposal.kind == 'order' and store.lookup_operation(proposal.key) is None
    findings = list(_audit_delivery(reply, proposal.terms['offer'], None))
    assert len(findings) == 3
    assert all(code == 'price_match' for code, _ in findings)


def test_conversational_address_budget_and_price_questions(case):
    dialogue, say, store = case
    assert 'Назовите улицу' in say('Мне нужен домашний интернет для работы.')
    say('Здравствуйте, я хочу провести домашний интернет на Учебной, дом 18, первый корпус, бюджет не больше 2000 в месяц.')
    first = dialogue.proposal
    assert first.terms['address']['house_id'] == 'training-house-a'
    assert first.terms['monthly_budget'] == '2000'
    dialogue.delivered()
    assert say('А сколько нужно внести сразу?') == 'При подключении нужно внести 1700 рублей.'
    assert say('А сколько я буду платить?') == '1700 рублей в месяц.'
    assert store.lookup_operation(first.key) is None
    assert 'Отправить запрос на проверку' in say('Стоп, корпус второй.')
    assert dialogue.proposal.terms['monthly_budget'] == '2000'


def test_recovers_when_recognition_drops_the_budget_amount(case):
    dialogue, say, _ = case
    reply = say('Хочу провести интернет на Учебной улице, дом 18, 1 корпус, бюджет не больше рублей в месяц.')
    assert 'Назовите сумму' in reply and dialogue.proposal is None
    assert '1700 рублей в месяц' in say('2000 рублей.')
    assert dialogue.proposal.terms['address']['house_id'] == 'training-house-a'
    assert dialogue.proposal.terms['monthly_budget'] == '2000'


def test_replays_greeting_promo_question_and_unheard_house(case):
    dialogue, say, store = case
    assert 'слышу' in say('Алло, здравствуйте.')
    assert 'чуть иначе' in say('Ну, чтобы ещё чё-то делать.')
    assert 'я слушаю' in say('Okay.')
    clarification = say('Улица Пушкина, дом Колотушкина. Подскажите, пожалуйста, корпус 13.')
    assert 'улица Пушкина, корпус 13' in clarification and 'Какой номер дома?' in clarification
    assert 'Улицу уже записал' in say('А подскажите, что вы можете сделать? Мне нужно с акциями разобраться.')
    assert '950 рублей' in say('Номер дома 12.')
    proposal = dialogue.proposal
    assert proposal.terms['address']['house_id'] == 'demo-pushkina-12-k13'
    assert '1450 рублей' in say('А после акции сколько?')
    assert store.lookup_operation(proposal.key) is None


def test_polite_connection_request_and_correction_before_street(case):
    dialogue, say, store = case
    assert say('Здравствуйте, я хотел бы узнать, можно ли мне интернет подключить домой?').startswith('Здравствуйте! Проверю')
    assert 'Чтобы проверить подключение' in say('Интернета.')
    answer = say('Дом 1, корпус 3. Нет, точнее, корпус 5.')
    assert 'дом 1 корпус 5' in answer and 'Как называется улица?' in answer
    assert dialogue.proposal is None

    answer = say('Улица Пушкина.')
    assert 'корпус 5' in answer and '1700 рублей' in answer
    assert dialogue.proposal.terms['address']['house_id'] == 'demo-pushkina-1-k5'
    assert store.lookup_operation(dialogue.proposal.key) is None


def test_equipment_followups_use_the_local_catalog_and_unknowns_go_to_a_specialist(case):
    dialogue, say, store = case
    say('Учебная улица, дом 18, корпус 1.')
    for question in ('А сколько стоит роутер?', 'А он один или есть несколько вариантов?', 'Цену роутера.'):
        answer = say(question)
        assert '2400' in answer and '3900' in answer and '1700' not in answer
        assert dialogue.proposal is None
    assert say('А интернет сколько стоит в месяц?') == '1700 рублей в месяц.'
    question = 'А есть гарантия на роутер?'
    assert 'Передать ваш вопрос специалисту?' in say(question)
    proposal = dialogue.proposal
    assert store.lookup_operation(proposal.key) is None
    dialogue.delivered()
    say('Да, передайте специалисту.')
    saved = store.lookup_operation(proposal.key)
    assert saved.operation_type == 'handoff' and saved.confirmed_terms['question'] == question


def test_equipment_choice_advances_the_conversation_and_requires_delivery(case):
    dialogue, say, store = case
    assert '3900' in say('Мне надо поставить роутер домой.')
    assert '2400' in say('А первый сколько стоит?') and dialogue.proposal is None
    answer = say('Я понял, давайте первый вариант.')
    assert 'Выбрали Базовый' in answer and '2400' in answer and '3900' not in answer
    proposal = dialogue.proposal
    assert say('да') == answer and store.lookup_operation(proposal.key) is None
    dialogue.delivered()
    assert 'На какой номер' in say('да')
    assert '1, 2, 3, 4' in say('Восемь, девятьсот, ноль ноль ноль, двенадцать, тридцать четыре.')
    dialogue.delivered()
    assert 'Номер обращения' in say('Да, правильно.')
    saved = store.lookup_operation(proposal.key)
    assert saved.operation_type == 'handoff' and saved.confirmed_terms['equipment']['id'] == 'basic'


def test_equipment_fallback_uses_model_label_and_catalog_price(case, monkeypatch):
    dialogue, say, _ = case

    async def classify(phrase):
        assert 'тот' in phrase
        return 'second'

    monkeypatch.setattr('cielink.consultation.classify_equipment', classify)
    say('Какие есть роутеры?')
    answer = say('Тогда мне бы тот, что ловит на двух частотах.')
    assert 'Двухдиапазонный' in answer and '3900' in answer
    assert dialogue.proposal.terms['equipment']['id'] == 'dual-band'


def test_correction_with_old_consent_can_only_create_new_check(case):
    d, say, store = case
    say('Учебная 18 корпус один'); key = d.proposal.key; d.delivered()
    consent = say('стоп, корпус второй')
    d.delivered()
    assert say('да оформляйте') == consent and store.lookup_operation(key) is None
    d.delivered(); say('да проверьте адрес')
    assert d.receipt.operation_type == 'coverage_request'
    assert d.receipt.confirmed_terms['address']['corpus'] == '2'
    assert d.receipt.confirmed_terms['offer'] is None


def test_decline_or_no_service_never_creates_order(case):
    d, say, _ = case
    say('Учебная 18/2')
    assert 'недоступно' in say('да')
    assert d.no_action and d.receipt is None
    assert 'акцию предложить не могу' in say('А акция есть?')
    assert '1700' in say('Учебная 18 корпус один')
    assert not d.no_action and d.proposal is not None


def test_house_number_recovery_requires_prior_street(case):
    d, say, _ = case
    say('DOM3.')
    assert d.consultation.pending_house is None
    assert 'номер дома' in say('Улица Пушкина, дом Тушкина')
    assert 'дом 3' in say('DOM3.').lower()
    assert d.proposal is not None


def test_deferral_after_price_retires_offer(case):
    dialogue, say, store = case
    say('Учебная 18 корпус один')
    key = dialogue.proposal.key
    dialogue.delivered()
    assert 'не оформляю' in say('Я подумаю')
    say('да, подключайте')
    assert dialogue.finished and store.lookup_operation(key) is None


def test_explicit_handoff_or_refusal(case):
    d, say, store = case
    prompt = say('хочу оператора'); key = d.proposal.key; d.delivered()
    assert say('да') == prompt and store.lookup_operation(key) is None
    d.delivered()
    assert say('да оформляйте') == prompt and store.lookup_operation(key) is None
    say('не надо'); say('да')
    assert d.finished and store.lookup_operation(key) is None


def test_unknown_full_address_can_be_sent_for_manual_coverage_check(case, monkeypatch):
    d, say, store = case

    async def unresolved(_phrase):
        return UnresolvedAddress(status='not_found')

    monkeypatch.setattr(d.consultation, '_resolve', unresolved)
    prompt = say('Учебная улица, дом 999, корпус 4')

    assert 'ручную проверку' in prompt
    assert d.proposal is not None and d.proposal.kind == 'coverage_request'
    assert d.proposal.terms['address'] is None
    assert d.proposal.terms['address_text'] == 'учебная улица дом 999 корпус 4'
    key = d.proposal.key
    d.delivered()
    receipt_text = say('Да, проверьте адрес')
    receipt = store.lookup_operation(key)
    assert receipt is not None and receipt.operation_type == 'coverage_request'
    assert receipt.confirmed_terms['address_text'] == 'учебная улица дом 999 корпус 4'
    assert receipt_text.startswith('Запрос на проверку дома сохранён. Номер обращения')


def test_unknown_spoken_address_with_intro_can_be_sent_for_manual_check(case, monkeypatch):
    d, say, store = case

    async def unresolved(_phrase):
        return UnresolvedAddress(status='not_found')

    monkeypatch.setattr(d.consultation, '_resolve', unresolved)
    prompt = say('Так ладно, я живу на Учебной улице, дом 3, квартира 49')

    assert 'ручную проверку' in prompt
    assert d.proposal is not None and d.proposal.kind == 'coverage_request'
    key = d.proposal.key
    d.delivered()
    receipt_text = say('Да, проверьте адрес')
    receipt = store.lookup_operation(key)
    assert receipt is not None and receipt.operation_type == 'coverage_request'
    assert receipt_text.startswith('Запрос на проверку дома сохранён. Номер обращения')
    assert 'question' not in receipt.confirmed_terms



@pytest.mark.parametrize('approval', [
    'Да, давайте оформим заявку.', 'Я понял, я готов оформлять заявку.',
    'Хорошо, подайте заявку на подключение, пожалуйста.',
])
def test_natural_approval_moves_to_contact_only_after_terms_were_heard(case, approval):
    dialogue, say, store = case
    terms = say('Учебная улица, дом 18, корпус один')
    key = dialogue.proposal.key
    assert say(approval) == terms
    dialogue.delivered()
    assert 'На какой номер' in say(approval)
    assert dialogue.proposal.key == key and store.lookup_operation(key) is None


def test_questions_and_hesitation_during_contact_keep_the_phone_step(case):
    d, say, store = case
    terms = say('Учебная 18 корпус один')
    d.delivered()
    assert 'На какой номер' in say('Давайте оформим заявку')
    key = d.proposal.key
    speed = say('Я хотел бы узнать скорость подключения.')
    assert '400 или 500' in speed and 'На какой номер' in speed
    game = say('Ну, чтобы вот играть можно было в основном.')
    assert 'задержка' in game and 'На какой номер' not in game
    assert d.proposal.key == key and terms not in game
    assert 'Онлайн-игры' in d.proposal.terms['needs']
    assert 'На какой номер' not in say('Как-то вот так')
    assert d.proposal.contact_deferred and 'оформление отложено' in say('Да я всё узнал уже')
    assert say('Я готов оформлять заявку') == d.proposal.contact_prompt()
    say('8 900 000 12 34')
    d.delivered()
    assert 'Номер заявки' in say('Всё верно')
    assert store.lookup_operation(key).confirmed_terms['needs'] == ['Онлайн-игры']


@pytest.mark.parametrize('introduction', ['Марина, меня зовут.', 'А меня зовут Ольга.'])
def test_paused_contact_distinguishes_introduction_ack_and_explicit_resumption(case, introduction):
    d, say, store = case
    terms = say('Учебная 18 корпус один')
    d.delivered(terms)
    ask = say('Да, давайте оформим заявку')
    key = d.proposal.key
    d.delivered(ask)
    assert say('Да, давайте.') == 'Можете продиктовать телефон по цифрам.'
    assert say('Я понял, я готов оформлять заявку') == 'Слушаю.'
    assert 'отложим оформление' in say('Кажется, вот так')
    assert d.proposal.contact_deferred
    assert '400 или 500' in say('Какая скорость подключения?')
    assert say('А завтра') != 'Приятно познакомиться.'
    assert say('Да всё в целом.') == 'Хорошо.'
    assert say(introduction) == 'Приятно познакомиться.'
    assert say('Да, давайте.') == 'Слушаю вас.'
    assert say('Да') == 'Слушаю вас.' and d.proposal.contact_deferred
    assert 'оформление отложено' in say('Я всё узнал уже')
    assert d.proposal.key == key and store.lookup_operation(key) is None
    assert say('Давайте оформим заявку') == ask and not d.proposal.contact_deferred
    readback = say('8 900 000 12 34')
    assert say('Да, номер верный') == readback and store.lookup_operation(key) is None
    d.delivered(readback)
    assert 'Номер заявки' in say('Да, номер верный')
    saved = store.lookup_operation(key).confirmed_terms
    assert saved['phone'] == '79000001234' and 'name' not in saved


def test_questions_conditionals_and_negation_cannot_accept_delivered_terms(case):
    d, say, store = case
    for phrase in ('А если захотим оформить заявку?', 'Я не готов оформлять заявку.',
                   'Давайте оформим заявку?', 'Оформляйте?', 'Да?',
                   'Если будет дешевле, давайте оформим заявку'):
        say('Учебная 18 корпус один')
        d.delivered()
        key = d.proposal.key
        answer = say(phrase)
        assert not (d.proposal and d.proposal.collecting_phone)
        assert 'На какой номер' not in answer and store.lookup_operation(key) is None


def test_side_questions_pause_contact_reminders_and_refusal_does_not_create_order(case):
    d, say, store = case
    say('Учебная 18 корпус 1')
    d.delivered()
    say('Давайте оформим заявку')
    key = d.proposal.key
    assert 'На какой номер' in say('Какая скорость подключения?')
    assert 'На какой номер' not in say('Сколько стоит после акции?')
    assert '1700 рублей' in say('Можно подробнее?')
    assert 'На какой номер' in say('Что дальше?')
    assert 'отложим' in say('Я не хочу оставлять номер телефона')
    assert 'На какой номер' not in say('Какая скорость подключения?')
    assert 'оформление отложено' in say('Я всё узнал')
    assert store.lookup_operation(key) is None
    assert 'На какой номер' in say('Да, давайте оформим заявку')
    last_digits = say('8 900 000 12 34')
    assert '1, 2, 3, 4' in last_digits
    assert say('Да, номер верный') == last_digits
    d.delivered(last_digits)
    assert 'Номер заявки' in say('Да, номер верный')


def test_interrupted_or_requoted_offer_cannot_inherit_delivery_through_questions(case):
    d, say, store = case
    terms = say('Учебная 18 корпус 1')
    say('Какая скорость подключения?')
    assert say('Давайте оформим заявку') == terms
    d.delivered(terms)
    replacement = say('Учебная 18 строение 1')
    key = d.proposal.key
    assert '2000 рублей' in replacement
    say('Какая скорость подключения?')
    assert say('Оформляйте') == replacement
    assert not d.proposal.collecting_phone and store.lookup_operation(key) is None


def test_unknown_answer_reprompts_the_current_step(case):
    d, say, store = case
    say('Учебная 18 корпус один')
    key = d.proposal.key
    d.delivered()
    reminder = say('Так вот в общем-то')
    assert reminder == 'Оформить заявку на выбранных условиях?'
    assert say('Да') == reminder
    d.delivered(reminder)
    assert 'На какой номер' in say('Да')
    assert store.lookup_operation(key) is None


def test_coverage_query_repeats_corrected_building_and_accepts_scoped_confirmation(case):
    d, say, store = case
    say('Учебная улица дом 18 корпус первый')
    prompt = say('Стоп, корпус второй')
    key = d.proposal.key
    assert 'корпус 2' in prompt
    recall = say('Повторите, пожалуйста, какой адрес будут проверять?')
    assert 'корпус 2' in recall and 'Отправить запрос' in recall
    assert say('Да отправьте запрос на проверку адреса') == recall
    assert store.lookup_operation(key) is None
    d.delivered(recall)
    assert 'Номер обращения' in say('Да отправьте запрос на проверку адреса')
    assert store.lookup_operation(key).confirmed_terms['address']['corpus'] == '2'
    result = say('Повторите пожалуйста какой адрес будут проверять.')
    assert 'корпус 2' in result and 'Номер обращения' in result


@pytest.mark.parametrize('confirmation', ['Да, номер верный.', 'Номер правильный.', 'Да, правильно записали номер.'])
def test_confirmation_of_contact_requires_full_number_and_delivered_readback(case, confirmation):
    d, say, store = case
    terms = say('Учебная улица дом 18 корпус один')
    key = d.proposal.key
    d.delivered(terms)
    say('Давайте оформим заявку')
    say('8 900 000 12.')
    d.delivered()
    assert 'последние четыре' in say(confirmation)
    assert store.lookup_operation(key) is None
    readback = say('12 34')
    assert say(confirmation) == readback and store.lookup_operation(key) is None
    for unclear in ('Да, номер верный?', 'Кажется, номер верный'):
        d.delivered(readback)
        assert say(unclear) == readback and store.lookup_operation(key) is None
    d.delivered(readback)
    assert 'Номер заявки' in say(confirmation)
    assert store.lookup_operation(key).confirmed_terms['phone'] == '79000001234'


def test_unrelated_how_much_question_is_not_a_tariff_query(case):
    d, say, _ = case

    answer = say('Сколько будет 3 плюс 2?')

    assert 'Цена зависит от адреса' not in answer
    assert d.proposal is None


def test_address_intro_is_removed_and_negotiated_budget_is_recorded(case):
    d, say, _ = case

    first = say('Смотри, товарищеский проспект, дом 9')

    assert 'Проспект Товарищеский' in first
    assert 'Проспект Смотри' not in first
    second = say('Слишком дорого, можем за 10 рублей договориться')
    assert 'бюджет' in second.lower()
    assert d.consultation.quotes is not None


def test_incomplete_unknown_address_still_asks_for_missing_slot(case, monkeypatch):
    d, say, _ = case

    async def unresolved(_phrase):
        return UnresolvedAddress(status='not_found')

    monkeypatch.setattr(d.consultation, '_resolve', unresolved)
    answer = say('Учебная улица')

    assert 'Какой номер дома' in answer
    assert d.proposal is None

def test_application_progress_and_incomplete_phone_never_claim_saved(case):
    dialogue, say, store = case
    assert 'нет проверенного адреса' in say('Чего не хватает?')
    terms = say('Учебная 18 корпус один')
    key = dialogue.proposal.key
    status = say('Что уже записали?')
    assert 'Адрес записан' in status and 'номер' in status and status.endswith(terms)
    dialogue.delivered(terms)
    say('Да, оформляйте.')
    say('8 900 000 12.')
    progress = say('Какие данные есть?')
    assert 'Осталось записать номер' in progress and 'последние четыре' in progress
    assert store.lookup_operation(key) is None
    contact = say('12 34')
    assert '1, 2, 3, 4' in contact
    dialogue.delivered('Пожалуйста.')
    assert say('Да, верно.') == contact and store.lookup_operation(key) is None
    dialogue.delivered(contact)
    assert 'Номер заявки' in say('Да, верно.')
    assert store.lookup_operation(key).confirmed_terms['phone'] == '79000001234'


@pytest.mark.parametrize('truncated', ['+7 0001234.', '+7 001234.', '+7 900 0 0 0.'])
def test_truncated_phone_is_recovered_in_explicit_groups(case, truncated):
    dialogue, say, store = case
    terms = say('Учебная 18 корпус один')
    key = dialogue.proposal.key
    dialogue.delivered(terms)
    say('Да, оформляйте.')

    retry = say(truncated)
    assert 'номер услышала не полностью' in retry.lower() and 'первые семь' in retry
    say('Да, верно.')
    assert store.lookup_operation(key) is None
    assert 'последние четыре' in say('плюс семь девять ноль ноль ноль ноль ноль')
    assert 'последние четыре' in say('один два')
    contact = say('один два три четыре')
    assert '1, 2, 3, 4' in contact
    dialogue.delivered(contact)
    corrected = say('Ой, точнее, семь два один пять.')
    assert '7, 2, 1, 5' in corrected
    assert say('Да, верно.') == corrected and store.lookup_operation(key) is None
    dialogue.delivered(corrected)
    assert 'Номер заявки' in say('Да, верно.')
    assert store.lookup_operation(key).confirmed_terms['phone'] == '79000007215'


def test_unknown_house_number_keeps_the_previously_dictated_street(case):
    d, say, _ = case
    say('Улица Лесная.')
    for reply in ('Номер дома не знаю.', 'Не помню номер дома.'):
        assert 'Улица Лесная у меня уже есть' in say(reply)
        assert d.consultation.pending_street == 'улица Лесная'
        assert d.consultation.lookup_trace == {}
        assert d.proposal is None
    assert 'Лесная, дом 23' in say('Двадцать три.')


def test_saved_handoff_explains_whats_next_and_what_the_reference_means(case):
    d, say, store = case
    prompt = say('Хочу оператора.')
    key = d.proposal.key
    d.delivered(prompt)
    say('Да, передайте специалисту.')
    receipt = store.lookup_operation(key)
    assert receipt is not None
    next_step = say('И чего мне теперь ждать?')
    assert 'уточнить статус' in next_step and 'позвон' not in next_step
    assert 'найти ваш вопрос в журнале' in say(f'Что значит номер {receipt.spoken_reference}?')
    assert f'Номер обращения {receipt.spoken_reference}' in say('Да, передайте специалисту.')
    assert store.lookup_operation(key) == receipt


def test_coverage_progress_and_address_recall_keep_the_request_scoped(case, monkeypatch):
    dialogue, say, store = case

    async def no_match(phrase):
        return UnresolvedAddress(status='not_found')

    monkeypatch.setattr(dialogue.consultation, '_resolve', no_match)
    prompt = say('Учебная улица, дом 999, корпус 4')
    key = dialogue.proposal.key
    dialogue.delivered(prompt)
    recall = say('Какой я адрес назвал?')
    assert 'дом 999 корпус 4' in recall
    dialogue.delivered(recall)
    assert say('Да') == prompt and store.lookup_operation(key) is None
    progress = say('А что дальше?')
    assert 'да, проверьте адрес' in progress and progress.endswith(prompt)
    assert say('Да, проверьте адрес') == prompt and store.lookup_operation(key) is None
    dialogue.delivered(prompt)
    assert 'Номер обращения' in say('Да, проверьте адрес')
    receipt = store.lookup_operation(key)
    assert receipt.operation_type == 'coverage_request' and receipt.confirmed_terms['offer'] is None
    assert 'дом 999 корпус 4' in receipt.confirmed_terms['address_text']
