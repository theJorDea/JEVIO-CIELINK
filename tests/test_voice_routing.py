from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from cielink import gemini
from cielink.api import create_app


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    model = AsyncMock(return_value='Пинг измеряется в миллисекундах.')
    monkeypatch.setattr(gemini, 'explain', model)
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        assert ws.receive_json()['type'] == 'ready'
        offset = 0

        def say(text, route):
            nonlocal offset
            offset += 1
            ws.send_json({'type': 'final', 'text': text, 'offset_ms': offset})
            assert ws.receive_json()['event']['type'] == 'final'
            event = ws.receive_json()['event']
            reply = ws.receive_json()
            assert event['type'] == 'reply_generated' and reply['type'] == 'reply'
            assert event['route'] == reply['route'] == route
            return reply['text']

        yield say, model


def test_social_mixed_and_sensitive_turns_stay_local(session):
    say, model = session
    assert 'Здравствуйте' in say('Привет!', 'local:greeting')
    assert 'свидания' in say('Спасибо, пока!', 'local:farewell')
    assert 'адрес' in say('До свидания, сколько стоит подключение?', 'local:payment')
    mixed = say('Что такое Wi-Fi? И проверьте мой платёж.', 'local:payment')
    assert 'радиосигналу' in mixed and 'счёта' in mixed
    assert 'специалисту' in say('Привет, нужен специалист!', 'local:crm')
    assert 'специалисту' in say('Да, передайте специалисту', 'local:crm')  # not delivered
    say('Что такое Wi-Fi? Адрес: Учебная, дом 18', 'local:consultation')
    assert '3900' in say('Здравствуйте, какие есть роутеры?', 'local:equipment')
    assert '3900' in say('Беру второй', 'local:equipment')
    model.assert_not_awaited()


def test_only_standalone_education_uses_gemini_and_invalidates_proposal(session):
    say, model = session
    say('Нужен специалист', 'local:crm')
    assert say('Привет! Что такое пинг? Спасибо, пока!', 'gemini:education') == model.return_value
    model.assert_awaited_once_with('что такое пинг')
    assert 'не создаю' in say('Да, передайте специалисту', 'local:crm')


@pytest.mark.parametrize('bad', [None, '', 'Подключение за 500 рублей!', 'Я уже записал вас к мастеру.',
                                 'Сделаем за полцены.'])
def test_model_cannot_quote_or_promise_and_failure_is_local(session, bad):
    say, model = session
    model.return_value = bad
    assert 'радиосигналу' in say('Как работает Wi-Fi?', 'local:education_fallback')
    model.assert_awaited_once()


def test_router_consultation_smoke_in_one_socket(session):
    say, model = session
    model.return_value = 'Роутер соединяет устройства в сеть.'
    assert say('Что такое роутер?', 'gemini:education') == model.return_value
    assert '3900' in say('Привет, сколько стоит роутер?', 'local:equipment')
    assert 'не оформляю' in say('Пока не оформляйте', 'local:crm')
    assert '2400' in say('Мне надо поставить роутер домой', 'local:equipment')
    assert '2400' in say('Давайте первый вариант', 'local:equipment')
    assert '3900' in say('Нет, второй', 'local:equipment')
    price = say('А это разово или в месяц?', 'local:equipment')
    assert '3900' in price and 'один раз' in price
    model.assert_awaited_once_with('что такое роутер')


def test_real_conversation_in_one_socket(session, monkeypatch):
    say, model = session
    classifier = AsyncMock(return_value='unknown')
    monkeypatch.setattr(gemini, 'classify_equipment_intent', classifier)
    say('Какие есть роутеры?', 'local:equipment')
    for text, price in [
        ('Давайте первый вариант. А, нет, давайте лучше второй.', '3900'),
        ('Я понял, что у вас 2 варианта. Давайте мне первый.', '2400'),
        ('Хорошо, можно всё-таки второй?', '3900'),
    ]:
        assert price in say(text, 'local:equipment')
    assert 'адрес' not in say('Я понял', 'local:equipment')
    price = say('А это разово или в месяц?', 'local:equipment')
    assert '3900' in price and 'один раз' in price
    say('Хочу подключить интернет', 'local:consultation')
    assert 'слушаю' in say('А.', 'local:filler')
    assert 'Пожалуйста' in say('Хорошо, спасибо', 'local:thanks')
    mixed = say('Что такое Wi-Fi? И проверьте мой платёж.', 'local:payment')
    assert 'радиосигналу' in mixed and 'личном кабинете' in mixed
    model.assert_not_awaited()
    classifier.assert_not_awaited()


def test_model_suggestion_does_not_create_a_confirmable_proposal(session, monkeypatch):
    say, _ = session
    classifier = AsyncMock(return_value='second')
    monkeypatch.setattr(gemini, 'classify_equipment_intent', classifier)
    say('Какие есть роутеры?', 'local:equipment')
    assert 'беру второй' in say('Давайте скорее второй', 'local:equipment')
    classifier.assert_awaited_once()
    assert 'не создаю' in say('Да, передайте специалисту', 'local:crm')


def test_unstructured_voice_turn_uses_conversation_llm(monkeypatch, tmp_path):
    class ConversationModel:
        def respond(self, text, *, context, history):
            if text == 'Кто такие, блять?':
                assert history == []
                return 'Я голосовой помощник SkyNet. Чем могу помочь?'
            assert text == 'А чем именно?'
            assert history[-1] == {'role': 'assistant', 'content': 'Я голосовой помощник SkyNet. Чем могу помочь?'}
            return 'Могу рассказать, как подключить домашний интернет.'

    from cielink import voice
    monkeypatch.setattr(voice.VoiceLLM, 'from_env', classmethod(lambda cls: ConversationModel()))
    monkeypatch.chdir(tmp_path)
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        assert ws.receive_json()['type'] == 'ready'
        for offset, (text, expected) in enumerate([
            ('Кто такие, блять?', 'Я голосовой помощник SkyNet. Чем могу помочь?'),
            ('А чем именно?', 'Могу рассказать, как подключить домашний интернет.'),
        ], 1):
            ws.send_json({'type': 'final', 'text': text, 'offset_ms': offset})
            assert ws.receive_json()['event']['type'] == 'final'
            event = ws.receive_json()['event']
            reply = ws.receive_json()
            assert event['route'] == 'llm:conversation'
            assert reply['text'] == expected


def test_out_of_scope_region_is_answered_by_local_rules(session):
    say, model = session

    answer = say('В Москве.', 'local:scope')

    assert 'Санкт-Петербурге' in answer and 'Ленинградской области' in answer
    model.assert_not_awaited()


@pytest.mark.parametrize('text', [
    'Я вас перебил, можете повторить, пожалуйста?',
    'Ой, не расслышала. Можно ещё раз?',
    'Извините, что вы только что сказали?',
])
def test_natural_repeat_returns_last_reply_and_keeps_consent_pending(session, text):
    say, _ = session
    offer = say('Учебная улица, дом 18 корпус 1', 'local:consultation')
    assert say(text, 'local:repeat') == offer
    assert say('Да', 'local:crm') == offer


def test_move_and_unknown_building_after_interruption(session):
    say, _ = session
    assert 'Оформить заявку?' in say('Учебная улица, дом 18 корпус 1', 'local:consultation')
    updated = say('Секунду, это я сейчас тут живу. Переезжаю во второй!', 'local:consultation')
    assert 'корпус 2' in updated and 'проверку' in updated and 'рублей' not in updated
    other = say('Нет, всё-таки корпус 99.', 'local:consultation')
    assert 'корпус 99' in other and 'проверку' in other and 'рублей' not in other
    assert 'Оформить заявку?' not in say('Да, подключайте', 'local:crm')


def test_fast_barge_in_before_client_interrupt_callback(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        ws.receive_json()
        ws.send_json({'type': 'final', 'offset_ms': 1, 'text': 'Нужен специалист'})
        ws.receive_json()
        ws.receive_json()
        first = ws.receive_json()
        ws.send_json({'type': 'playback_started', 'reply_id': first['reply_id'], 'offset_ms': 2})
        assert ws.receive_json()['event']['type'] == 'playback_started'
        ws.send_json({'type': 'final', 'offset_ms': 3, 'text': 'Что?'})
        ws.receive_json()
        ws.receive_json()
        second = ws.receive_json()
        assert second['text'] == first['text'] and second['route'] == 'local:repeat'


def test_unconfigured_polza_advertises_local_rules(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('CIELINK_LLM_PROVIDER', 'polza')
    monkeypatch.delenv('POLZA_API_KEY', raising=False)
    monkeypatch.delenv('CIELINK_ADVISOR_POLZA_API_KEY', raising=False)
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        assert ws.receive_json()['config']['llm'] == 'rules'


@pytest.mark.parametrize('provider', ['openai-compatible', 'ollama', 'polza'])
def test_conversation_cannot_announce_a_saved_order(tmp_path, monkeypatch, provider):
    from cielink.voice_llm import VoiceLLM

    monkeypatch.chdir(tmp_path)

    def invent_order(self, text, **kwargs):
        return 'Ваша заявка принята.'

    monkeypatch.setattr(VoiceLLM, 'respond', invent_order)
    monkeypatch.setattr(VoiceLLM, 'from_env', classmethod(lambda cls: VoiceLLM(
        provider=provider, model='test', base_url='http://unused.invalid', api_key=None, timeout=1)))
    # A new socket constructs the voice model from the patched provider.
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        ws.receive_json()
        ws.send_json({'type': 'final', 'text': 'Кто вы такие?', 'offset_ms': 1})
        assert ws.receive_json()['event']['type'] == 'final'
        generated = ws.receive_json()['event']
        assert generated['operation'] is None and generated['route'] != 'llm:conversation'
        assert 'заявка принята' not in ws.receive_json()['text'].lower()


@pytest.mark.parametrize('label,used', [('speed', True), ('order', False), ('Попросите имя', False), ('timeout', False)])
def test_unfamiliar_offer_question_can_only_select_a_verified_fact(tmp_path, monkeypatch, label, used):
    from cielink import voice
    from unittest.mock import Mock

    model = Mock(timeout=.10)
    model.offer_topic.side_effect = TimeoutError if label == 'timeout' else None
    model.offer_topic.return_value = label
    monkeypatch.setattr(voice.VoiceLLM, 'from_env', classmethod(lambda cls: model))
    monkeypatch.chdir(tmp_path)
    with TestClient(create_app()).websocket_connect('/ws/voice') as ws:
        ws.receive_json()
        def turn(text, offset):
            ws.send_json({'type': 'final', 'text': text, 'offset_ms': offset})
            ws.receive_json()
            event = ws.receive_json()['event']
            return event, ws.receive_json()
        turn('Учебная улица, дом 18 корпус 1', 1)
        event, reply = turn('Подскажите, насколько шустро всё полетит?', 2)
        model.offer_topic.assert_called_once()
        model.respond.assert_not_called()
        assert event['operation'] is None
        assert (reply['route'] == 'llm:offer_topic') == used
        assert 'имя' not in reply['text'].lower()
        if used:
            assert 'мегабит' in reply['text']


def test_pending_hint_only_for_opted_in_technical_comparison(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('CIELINK_ADVISOR_POLZA_API_KEY', 'test')
    monkeypatch.setattr(gemini, 'explain', AsyncMock(return_value=None))
    with TestClient(create_app()).websocket_connect('/ws/voice', headers={'X-Cielink-Wait-Cue': '1'}) as ws:
        ws.receive_json()
        for i, question in enumerate(['Что такое пинг?', 'Чем отличается пинг от скорости интернета?'], 1):
            ws.send_json({'type': 'final', 'text': question, 'offset_ms': i})
            assert ws.receive_json()['event']['type'] == 'final'
            if i == 2:
                assert ws.receive_json() == {'type': 'lookup_pending', 'input_offset_ms': i}
            assert ws.receive_json()['event']['type'] == 'reply_generated'
            assert 'Пинг' in ws.receive_json()['text']
