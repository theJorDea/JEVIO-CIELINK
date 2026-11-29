from fastapi.testclient import TestClient
import pytest
from cielink.api import create_app


@pytest.fixture(autouse=True)
def isolate_voice_storage(monkeypatch, tmp_path):
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(tmp_path / 'voice-review.db'))
    monkeypatch.setenv('CIELINK_CRM_URL', f'sqlite:///{tmp_path / "voice-crm.db"}')
    monkeypatch.setenv('CIELINK_DEMO_ADDRESS_DB', str(tmp_path / 'voice-addresses.db'))


def test_tariff_comparison_records_bound_quotes_only_on_delivery(monkeypatch):
    import json
    from cielink.review import ReviewStore

    monkeypatch.setenv('CIELINK_TTS', 'text')
    monkeypatch.setenv('CIELINK_LLM_PROVIDER', 'rules')
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        sid = ws.receive_json()['session_id']

        def play(text, at, mode):
            ws.send_json(dict(type='final', text=text, offset_ms=at))
            assert ws.receive_json()['event']['type'] == 'final'
            assert ws.receive_json()['event']['type'] == 'reply_generated'
            reply = ws.receive_json()
            for step, event in enumerate(mode, 1):
                ws.send_json(dict(type=event, reply_id=reply['reply_id'], offset_ms=at + step))
                assert ws.receive_json()['event']['type'] == event
            return reply['text']

        compare = play('Работаем из дома вдвоём, улица Пушкина дом 12 корпус 13', 0,
                       ('playback_started', 'playback_interrupted'))
        assert '950 рублей' in compare
        assert play('Повторите, пожалуйста.', 10, ('playback_started', 'playback_ended')) == compare
        assert 'без акции' in play('Сколько будем платить после акции?', 20, ('text_displayed',))
        selected = play('Берём первый тариф со скидкой', 30, ('text_displayed',))
        assert 'При подключении нужно внести 1450 рублей' in selected

    store = ReviewStore()
    assert store.analyze_next() == 'complete'
    card = store.detail(sid)
    compared = [(event['offset_ms'], json.loads(event['text'])) for event in card['events']
                if event['type'] == 'tariffs_compared']
    assert [at for at, _ in compared] == [12, 21]
    for _, options in compared:
        assert [o['offer_id'] for o in options] == ['demo-promo-400', 't-400-500-monthly']
        assert options[0]['catalog_version'] and options[0]['house_id'] == options[1]['house_id']
    single = [e for e in card['events'] if e['type'] == 'offer_verified' and e['offset_ms'] == 31]
    assert json.loads(single[0]['text'])['offer_id'] == 'demo-promo-400'
    facts = [(f['end_ms'], f['code']) for f in card['findings'] if f.get('code', '').startswith('price_')]
    assert facts == [(12, 'price_match')] * 4 + [(21, 'price_match')] * 2 + [(31, 'price_match')] * 5
    assert card['receipt'] is None


def test_socket_training_protocol_and_correction(monkeypatch):
    monkeypatch.setenv('CIELINK_STT', 'text')
    with TestClient(create_app(), base_url='http://localhost', client=('127.0.0.1', 23000)) as client, \
            client.websocket_connect('/ws/voice') as ws:
        ready = ws.receive_json()
        assert ready['config']['stt'] == 'text' and ready['session_id']
        ws.send_json({'type': 'unknown'})
        assert ws.receive_json()['type'] == 'error'
        seq = 0
        for attempt in range(3):
            for kind, text in [('partial', 'корпус'), ('final', 'учебная улица 18 корпус первый')]:
                ws.send_json({'type': kind, 'text': text, 'offset_ms': attempt * 100})
                e = ws.receive_json()['event']; seq += 1
                assert (e['type'], e['sequence']) == (kind, seq)
            assert ws.receive_json()['event']['type'] == 'reply_generated'; seq += 1
            reply = ws.receive_json()
            assert 'корпус 1' in reply['text'] and '1700' in reply['text']
            for kind in ('playback_started', 'playback_interrupted'):
                payload = {'type': kind, 'reply_id': reply['reply_id'], 'offset_ms': attempt * 100 + 1}
                if kind == 'playback_started':
                    payload['latency_ms'] = 270 + attempt
                ws.send_json(payload)
                recorded = ws.receive_json()['event']; seq += 1
                assert recorded['type'] == kind
                assert recorded.get('latency_ms') == payload.get('latency_ms')
            ws.send_json({'type': 'playback_ended', 'reply_id': reply['reply_id'], 'offset_ms': attempt * 100 + 2})
            ws.send_json({'type': 'final', 'text': 'стоп, корпус второй', 'offset_ms': attempt * 100 + 3})
            e = ws.receive_json()['event']; seq += 1
            assert (e['type'], e['sequence']) == ('final', seq)
            assert ws.receive_json()['event']['type'] == 'reply_generated'; seq += 1
            answer = ws.receive_json()['text']
            assert 'корпус 2' in answer and 'на проверку' in answer and '1700' not in answer
        detail = client.get('/api/sessions/' + ready['session_id']).json()
        assert [e['text'] for e in detail['events'] if e['type'] == 'turn_latency'] == ['270', '271', '272']


def test_browser_from_other_site_cannot_open_local_session():
    from starlette.websockets import WebSocketDisconnect
    with TestClient(create_app()) as client:
        with pytest.raises(WebSocketDisconnect) as err:
            with client.websocket_connect('/ws/voice', headers={'origin': 'https://elsewhere.invalid'}):
                pytest.fail('foreign origin accepted')
        assert err.value.code == 1008


@pytest.mark.parametrize('path', ['/voice', '/static/voice.js'])
def test_browser_stand_is_served(path):
    with TestClient(create_app()) as client:
        assert client.get(path).status_code == 200


def test_farewell_returns_hangup_action_and_finishes_session(monkeypatch):
    monkeypatch.setenv('CIELINK_STT', 'text')
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        assert ws.receive_json()['type'] == 'ready'
        ws.send_json({'type': 'final', 'text': 'Пока', 'offset_ms': 1})
        assert ws.receive_json()['event']['type'] == 'final'
        assert ws.receive_json()['event']['type'] == 'reply_generated'
        reply = ws.receive_json()
        assert reply['text'] == 'До свидания!'
        assert reply['action'] == 'hangup'


def test_router_selection_leads_to_confirmed_order_and_a_natural_close(tmp_path, monkeypatch):
    from cielink.review import ReviewStore

    monkeypatch.setenv('CIELINK_TTS', 'text')
    monkeypatch.setenv('CIELINK_CRM_URL', f'sqlite:///{tmp_path / "crm.db"}')
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(tmp_path / 'review.db'))
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        sid = ws.receive_json()['session_id']
        offset = 0

        def say(text, *, heard=True):
            nonlocal offset
            offset += 2
            ws.send_json({'type': 'final', 'text': text, 'offset_ms': offset})
            assert ws.receive_json()['event']['type'] == 'final'
            assert ws.receive_json()['event']['type'] == 'reply_generated'
            reply = ws.receive_json()
            if heard:
                ws.send_json({'type': 'text_displayed', 'reply_id': reply['reply_id'], 'offset_ms': offset + 1})
                assert ws.receive_json()['event']['type'] == 'text_displayed'
            return reply

        say('Я хотел бы подключить интернет.')
        assert '1700' in say('Товарищеский проспект, дом 9.')['text']
        assert '3900' in say('А помогите мне роутер подобрать.')['text']
        choice = say('Давайте второй вариант.')['text']
        assert all(token in choice for token in ('3900', '1700', 'Оформить заявку?'))
        total = say('Сколько всего при подключении?')['text']
        assert '1700 рублей в месяц' in total and 'всего 5600 рублей' in total
        assert 'На какой номер' in say('Да, оформляйте.')['text']
        assert '1700' in say('А какой тариф?')['text']
        assert 'первые семь цифр' in say('+7 0001234.')['text']
        progress = say('Всё готово?')['text']
        assert 'Адрес записан' in progress and 'первые семь цифр' in progress and 'Номер заявки' not in progress
        assert 'последние четыре цифры' in say('Плюс семь, девятьсот, ноль ноль ноль.')['text']
        assert '1, 2, 3, 4' in say('Один два три четыре.')['text']
        assert 'последние четыре цифры' in say('Нет.')['text']
        assert '7, 2, 1, 5' in say('Ой, точнее, 72 15.', heard=False)['text']
        assert '7, 2, 1, 5' in say('Да, верно.')['text']
        saved = say('Да, верно.')
        assert 'Номер заявки' in saved['text'] and 'Остались вопросы?' in saved['text']
        assert 'action' not in saved and '79000007215' not in saved['text']
        assert 'согласовать подключение' in say('Так и что дальше?')['text']
        assert 'найти вашу заявку' in say('А что значит номер?')['text']
        assert '1700' in say('Какой тариф вы оформили?')['text']
        farewell = say('Нет, спасибо.')
        assert farewell['action'] == 'hangup' and 'Хорошего дня' in farewell['text']

    detail = ReviewStore().detail(sid)
    assert detail['status'] == 'finished' and detail['outcome'] == 'order'
    assert detail['phone'] == '+7 ••• ••• 72 15'
    terms = detail['receipt']['confirmed_terms']
    assert terms['phone'] == '79000007215' and terms['equipment']['id'] == 'dual-band'
    assert terms['offer']['offer_id'] == 't-400-500-monthly'


def test_explicit_decline_with_farewell_ends_without_receipt(monkeypatch, tmp_path):
    from cielink.review import ReviewStore

    monkeypatch.setenv('CIELINK_REVIEW_DB', str(tmp_path / 'review.db'))
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        sid = ws.receive_json()['session_id']
        ws.send_json({'type': 'final', 'text': 'Нет, заявку не оформляйте, до свидания.', 'offset_ms': 1})
        assert ws.receive_json()['event']['type'] == 'final'
        assert ws.receive_json()['event']['type'] == 'reply_generated'
        reply = ws.receive_json()
        assert reply['action'] == 'hangup'
        assert 'Хорошего дня' in reply['text']
    detail = ReviewStore().detail(sid)
    assert detail['outcome'] == 'no_action' and detail['receipt'] is None


def test_interrupted_offer_repeat_and_context_from_live_call(monkeypatch, tmp_path):
    from cielink.review import ReviewStore

    monkeypatch.setenv('CIELINK_LLM_PROVIDER', 'none')
    monkeypatch.setenv('CIELINK_TTS', 'browser')
    monkeypatch.setenv('CIELINK_REVIEW_DB', str(tmp_path / 'review.db'))
    monkeypatch.setenv('CIELINK_CRM_URL', f'sqlite:///{tmp_path / "crm.db"}')
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        sid = ws.receive_json()['session_id']
        offset = 0

        def event(kind, **fields):
            nonlocal offset
            offset += 1
            ws.send_json(dict(type=kind, offset_ms=offset, **fields))
            assert ws.receive_json()['event']['type'] == kind

        def say(text):
            event('final', text=text)
            assert ws.receive_json()['event']['type'] == 'reply_generated'
            return ws.receive_json()

        offer = say('Товарищеский проспект, дом 9.')
        event('playback_started', reply_id=offer['reply_id'])
        event('playback_interrupted', reply_id=offer['reply_id'])
        repeated = say('Oh, sorry, перебил. Чё ещё раз?')
        assert repeated['route'] == 'local:repeat'
        assert repeated['text'] == offer['text'] and repeated['reply_id'] != offer['reply_id']
        assert say('Да.')['text'] == offer['text']  # interrupted offer did not authorize the next step
        assert 'Оформить заявку?' in say('Подключить бы мне интернет.')['text']
        assert 'Товарищеский, дом 9' in say('А какой я адрес сказал?')['text']
        assert '1700 рублей в месяц' in say('Условия подключения.')['text']
        assert '1700 рублей в месяц' in say('Ну какая цена? Сколько будет мне это стоить?')['text']
        assert 'номер для связи' in say('Угу, это всё, что от меня надо?')['text']
        followup = say('Что ещё мне нужно?')
        assert 'номер для связи' in followup['text']
        event('playback_started', reply_id=followup['reply_id'])
        event('playback_ended', reply_id=followup['reply_id'])
        assert 'На какой номер' in say('Да, оформляйте.')['text']
    assert ReviewStore().detail(sid)['receipt'] is None
