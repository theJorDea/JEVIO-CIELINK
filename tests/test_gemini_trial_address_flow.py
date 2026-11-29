from unittest.mock import AsyncMock

from fastapi.testclient import TestClient
from cielink import gemini_trial as trial


def test_partial_address_is_not_a_coverage_result(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('CIELINK_TRIAL_REMOTE_DIALOGUE', '1')
    generated = AsyncMock(return_value='Пожалуйста!')
    monkeypatch.setattr(trial, 'generate', generated)
    with TestClient(trial.app).websocket_connect('/ws/voice') as ws:
        ws.receive_json()
        def say(text):
            ws.send_json({'type': 'final', 'offset_ms': 1, 'text': text})
            return ws.receive_json()
        for fragment in ['А, ну пусть будет дом 3.', 'Том 3, корпус 4.', 'Ну хорошо, давайте другой адрес посмотрим.', 'А корпус 5.', 'Дом 4, корпус 7.']:
            assert say(fragment)['route'] == 'address:clarify'
        negative = say('Улица Колотушкина, дом 3.')
        assert negative['route'] == 'address:lookup' and 'не можем подключить' in negative['text']
        positive = say('Улица Пушкина, дом 1, корпус 5. Сколько стоит подключение?')
        assert positive['route'] == 'address:lookup' and '1700' in positive['text']
        say('Какие тарифы вообще существуют?')
        generated.assert_awaited_once()


def test_replay_uses_verified_catalog_and_needs_delivered_application_prompt(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    generated = AsyncMock(return_value='Ответ на свободный вопрос.')
    monkeypatch.setattr(trial, 'generate', generated)
    client = TestClient(trial.app, client=("127.0.0.1", 50000), base_url="http://127.0.0.1")
    with client.websocket_connect('/ws/voice') as ws:
        sid = ws.receive_json()['session_id']
        last = None

        def say(text, *, heard=True):
            nonlocal last
            if last and heard:
                ws.send_json({'type': 'playback_ended', 'reply_id': last['reply_id'], 'offset_ms': 1})
            ws.send_json({'type': 'final', 'offset_ms': 2, 'text': text})
            last = ws.receive_json()
            return last

        for phrase in ('Не хочу оставлять заявку.', 'Проверить статус заявки.'):
            assert say(phrase)['route'] != 'funnel:address'
        for phrase in ('Здравствуйте, интернет.', 'Здравствуйте, хотел бы подключить.',
                       'Здравствуйте, я хотел бы заявку оставить.', 'Подключение интересует.',
                       'Меня интересует подключение.', 'Подключение.'):
            result = say(phrase)
            assert result['route'] == 'funnel:address' and 'адрес' in result['text']
        assert 'если захотите' in say('Не.')['text'].casefold()
        assert say('Здравствуйте, я хотел бы интернет себе поставить.')['route'] == 'funnel:address'
        address = say('Улица Пушкина, дом 3, квартира 1.')
        assert address['route'] == 'address:lookup' and '1700' in address['text'] and 'роутером' in address['text']
        assert say('Ну, давайте подберём.')['route'] == 'funnel:router_pick'
        assert '2400' in say('А подожди, а первый вариант сколько стоит?')['text']
        assert '3900' in say('А второй?')['text']
        assert 'Какой вам ближе?' in say('Ага, и какой лучше выбрать?')['text']
        assert '5600' in say('Ну, давайте, давайте второй вариант возьмём. Что ли.')['text']
        unsupported = say('Ну давайте вот 800.')
        assert unsupported['route'] == 'catalog:tariff' and 'подтвердить не могу' in unsupported['text']
        assert 'скидка не подтверждена' in say('А есть скидки какие-нибудь?')['text']
        assert say('Есть?')['route'] == 'catalog:promotion'
        assert 'подходят условия' in say('Ну, давайте, что дальше?')['text']
        assert say('Да.')['route'] == 'funnel:phone'
        incomplete = say('8 900 000 123.')
        assert incomplete['route'] == 'funnel:phone' and 'последние четыре' in incomplete['text']
        assert '1, 2, 3, 4' in say('Ой, точнее, 12 34.')['text']
        ws.send_json({'type': 'playback_interrupted', 'reply_id': last['reply_id'], 'offset_ms': 2})
        assert '7, 2, 1, 5' in say('Ой, точнее, 72 15.', heard=False)['text']
        assert '7, 2, 1, 5' in say('Меня интересует подключение.')['text']
        assert '7, 2, 1, 5' in say('Да, верно.', heard=False)['text']
        assert say('Да, верно.')['route'] == 'funnel:application'
        ws.send_json({'type': 'playback_interrupted', 'reply_id': last['reply_id'], 'offset_ms': 2})
        assert say('Да, готов.', heard=False)['route'] == 'funnel:application'
        saved = say('Да, оформляйте.')
        again = say('Да, оформляйте.')
        assert saved['route'] == again['route'] == 'funnel:completed'
        assert 'Номер заявки' in saved['text'] and saved['text'].split()[-1] == again['text'].split()[-1]
    detail = client.get(f'/api/sessions/{sid}').json()
    assert detail['outcome'] == 'demo_application'
    assert detail['phone'] == '+7 ••• ••• 72 15'
    receipt = detail['receipt']
    assert receipt['spoken_reference'] > 0
    assert receipt['confirmed_terms']['phone'] == detail['phone']
    crm = trial.OperationStore('sqlite:///local-data/crm.sqlite3')
    assert crm.lookup_reference(receipt['spoken_reference']).session_id == sid
    assert '79000007215' not in str(detail)
    assert sum(event['type'] == 'demo_application_confirmed' for event in detail['events']) == 1
    assert '900 000' not in str(detail)
    assert all(event.get('text') not in {'Ой, точнее, 12 34.', 'Ой, точнее, 72 15.'} for event in detail['events'])
    generated.assert_not_awaited()


def test_promo_uses_verified_periods_for_current_house(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    generated = AsyncMock()
    monkeypatch.setattr(trial, 'generate', generated)
    with TestClient(trial.app).websocket_connect('/ws/voice') as ws:
        ws.receive_json()
        def say(text):
            ws.send_json({'type': 'final', 'offset_ms': 1, 'text': text})
            return ws.receive_json()['text']
        assert 'адрес' in say('Какие есть акции?')
        say('Улица Пушкина, дом 12, корпус 13.')
        promo = say('Есть скидка?')
        assert 'первые 3 месяца по 950 рублей' in promo and 'затем 1450 рублей' in promo
        say('Нет, корпус 14.')
        assert '950' not in say('А акция?')
    generated.assert_not_awaited()

def test_bad_house_recovers_only_missing_address_part(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with TestClient(trial.app).websocket_connect('/ws/voice') as ws:
        ws.receive_json()

        def say(text, expected_route):
            ws.send_json({'type': 'final', 'offset_ms': 1, 'text': text})
            reply = ws.receive_json()
            assert reply['route'] == expected_route
            return reply['text']

        assert 'адрес' in say('Здорово, я интернет мне надо подключить.', 'funnel:address')
        prompt = say('Улица Пушкина, дом Тушкина, там квартира 1.', 'address:clarify')
        assert 'улица Пушкина' in prompt and 'Какой номер дома?' in prompt
        assert 'Тариф и роутер' in say('Вместе.', 'address:clarify')
        assert 'номер дома' in say('Подключение.', 'address:clarify')
        assert 'Номер дома я не разобрал' in say('Я уже сказал.', 'address:clarify')
        assert 'дом 3' in say('Три.', 'address:lookup')
        say('У меня свой роутер.', 'funnel:terms')
        assert 'Какой момент' in say('Не понял.', 'local:clarify')
