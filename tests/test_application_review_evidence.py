import pytest

from cielink.application_review import detail_phone, verify_application


def check(street, house, corpus, utterances):
    address = dict(street=street, house=house, corpus=corpus)
    receipt = {'confirmed_terms': {'address': address}}
    result = verify_application(
        {'outcome': 'order', 'receipt': receipt},
        [{'type': 'final', 'offset_ms': i, 'text': text} for i, text in enumerate(utterances, 1)],
    )
    return result['fields'][0]


@pytest.mark.parametrize('saved_corpus,status', [('13', 'match'), ('3', 'mismatch')])
def test_household_context_is_removed_before_checking_customer_address(saved_corpus, status):
    field = check('улица Пушкина', '12', saved_corpus, [
        'Мы с мужем работаем из дома: у нас видеозвонки одновременно: улица Пушкина, дом 12, корпус 13.',
        'Сколько будем платить после акции?',
    ])
    assert (field['status'], field['offset_ms']) == (status, 1)


@pytest.mark.parametrize('saved_house,status', [('21', 'match'), ('22', 'mismatch')])
def test_last_spoken_house_correction_controls_the_check(saved_house, status):
    field = check('улица Пушкина', saved_house, None, [
        'Добрый день, улица Пушкина, дом 22. Мне нужен интернет в квартиру.',
        'Я ошибся, дом 21. Улица та же.',
        'А какая скорость будет по этому адресу?',
    ])
    assert (field['status'], field['offset_ms']) == (status, 2)


@pytest.mark.parametrize('change', [
    'Дом 21 или дом 23?', 'Нет, дом другой', 'Там ещё литера А.',
])
def test_incomplete_change_does_not_keep_a_false_match(change):
    assert check('улица Пушкина', '21', None, ['Улица Пушкина, дом 21.', change])['status'] == 'unverified'


@pytest.mark.parametrize('question', [
    'А сколько стоит подключение?',
    'Мы с мужем работаем из дома: улица Пушкина, дом 21?',
])
def test_a_question_is_not_evidence_of_the_customer_address(question):
    assert check('улица Пушкина', '21', None, [question])['status'] == 'unverified'


@pytest.mark.parametrize(('action', 'expected'), [
    ('Да, верно.', '+79000007215'), ('Да, верно?', None), ('Нет', None), ('', None),
])
def test_foreign_receipt_cannot_supply_digits_of_a_corrected_number(action, expected):
    session = {'id': 'one', 'phone': '+7 ••• ••• 72 15',
               'receipt': {'session_id': 'another', 'receipt_id': 'r',
                           'confirmed_terms': {'phone': '79999997215'}}}
    evidence = [('playback_ended', 'На какой номер специалист может вам позвонить?'),
                ('final', '8 900 000 12 34'), ('final', 'Ой, точнее, 72 15.'),
                ('playback_interrupted', None), ('playback_ended', 'Номер заканчивается на 7, 2, 1, 5. Всё верно?'),
                ('final', action)]
    events = [{'type': kind, 'offset_ms': i, 'text': text} for i, (kind, text) in enumerate(evidence)]
    assert detail_phone(session, events, receipt_linked=False) == expected
    events[-2]['type'] = 'playback_interrupted'
    assert detail_phone(session, events, receipt_linked=False) is None


def test_bound_saved_phone_needs_no_guess_from_events():
    session = {'id': 'one', 'phone': '+7 ••• ••• 72 15', 'receipt': {'session_id': 'one', 'receipt_id': 'r',
               'confirmed_terms': {'phone': '79000007215'}}}
    assert detail_phone(session, [], receipt_linked=True) == '+79000007215'
    session['receipt']['confirmed_terms']['phone'] = session['phone']
    assert detail_phone(session, [], receipt_linked=True) is None
