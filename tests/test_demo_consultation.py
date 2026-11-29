import asyncio

from cielink.consultation import Consultation
from cielink.domain import SessionContext, SessionState
from cielink.quotes import FixtureQuoteAdapter


def test_simulated_calls_reuse_real_address_and_only_quote_available_houses(tmp_path, monkeypatch):
    monkeypatch.setenv('CIELINK_DEMO_ADDRESS_DB', str(tmp_path / 'addresses.sqlite3'))

    async def call(house):
        rules = Consultation(FixtureQuoteAdapter())
        state = SessionState(context=SessionContext(session_id='test', channel='web'))
        answer = await rules.respond(state, f'Улица Космонавтов, дом {house}, корпус 4.')
        address = state.address
        assert address.street.casefold() == 'улица космонавтов'
        assert (address.house, address.corpus) == (str(house), '4')
        assert rules.describe(address) in answer
        followup = await rules.respond(state, 'Ну ладно, а сколько будет стоить всё?')
        assert '?' not in followup
        if rules.coverage_status == 'available':
            assert state.active_offer.house_id == address.house_id
            assert f'{state.active_offer.periods[-1].monthly_price} рублей в месяц' in followup
            due = state.active_offer.advance + sum(state.active_offer.mandatory_charges.values())
            assert f'При подключении — {due} рублей' in followup
        else:
            assert rules.coverage_status == 'unavailable'
            assert state.active_offer is None and 'рублей' not in followup
        await rules.reads.close()
        return rules.coverage_status, address.house_id

    seen = {}
    for house in range(1, 51):
        status, house_id = asyncio.run(call(house))
        seen[status] = house, house_id
        if len(seen) == 2:
            break
    assert set(seen) == {'available', 'unavailable'}
    for status, (house, house_id) in seen.items():
        assert asyncio.run(call(house)) == (status, house_id)


def test_total_after_router_selection_is_not_a_router_only_question():
    async def exercise():
        rules = Consultation(FixtureQuoteAdapter())
        state = SessionState(context=SessionContext(session_id='router-total', channel='web'))
        await rules.respond(state, 'улица Пушкина дом 1 корпус 5')
        await rules.respond(state, 'Какие есть роутеры?')
        await rules.respond(state, 'Давайте первый вариант.')
        question = 'Ну ладно, а сколько будет стоить всё?'
        answer = await rules.respond(state, question)
        assert 'При подключении — 1700 рублей' in answer and '1700 рублей в месяц' in answer
        assert '2400 рублей разово' in answer and 'всего 4100 рублей' in answer
        state.active_offer.mandatory_charges['equipment'] = 2400
        included = await rules.respond(state, question)
        assert 'При подключении — 4100 рублей' in included and '1700 рублей в месяц' in included
        assert 'разово' not in included and '6500' not in included
        await rules.reads.close()

    asyncio.run(exercise())


def test_spoken_house_corrections_lookup_only_the_final_house():
    async def exercise():
        rules = Consultation(FixtureQuoteAdapter())
        state = SessionState(context=SessionContext(session_id='corrected-house', channel='web'))
        try:
            response = await rules.respond(state, 'Смотрите, улица Лесная, дом 20, корпус 1. А, нет, дом двадцать три, квартира 14.')
            assert state.address.house_id == 'demo-2-23' and state.address.corpus is None
            assert rules.proposed_action == 'order' and rules.unresolved_address is None
            assert all(term not in response.casefold() for term in ('смотрите', 'квартира', '14', 'дом 20'))
            assert rules.lookup_trace['address']['query'] == 'улица лесная дом двадцать три'
            await rules.respond(state, 'Да нет, я могу ещё раз повторить.')
            await rules.respond(state, '23.')
            assert state.address.house_id == 'demo-2-23' and rules.proposed_action == 'order'
            corrected = await rules.respond(state, 'Ой, нет, дом двадцать два.')
            assert state.address.house_id == 'demo-2-22'
            assert state.active_offer is None and rules.proposed_action == 'coverage_request'
            assert 'дом 22' in corrected
        finally:
            await rules.reads.close()

    asyncio.run(exercise())


def test_ambiguous_or_unrelated_trailing_speech_never_becomes_a_manual_address():
    async def exercise():
        for detail in ('дом 20 или 23', 'дом 20 мой вопрос совсем другой'):
            rules = Consultation(FixtureQuoteAdapter())
            state = SessionState(context=SessionContext(session_id='uncertain-house', channel='web'))
            try:
                answer = await rules.respond(state, 'Улица Лесная, ' + detail)
                assert 'номер дома' in answer and detail not in answer
                assert rules.proposed_action is None and rules.unresolved_address is None
                assert state.address is None and rules.pending_street == 'улица Лесная'
                await rules.respond(state, '23')
                assert state.address.house_id == 'demo-2-23'
            finally:
                await rules.reads.close()

    asyncio.run(exercise())


def test_address_survives_spoken_connection_intro_and_move_between_buildings():
    async def exercise():
        for separator, first, second in [(', ', '18, корпус 1', '2-й'), (' ', 'восемнадцать, корпус один', 'второй')]:
            rules = Consultation(FixtureQuoteAdapter())
            state = SessionState(context=SessionContext(session_id='spoken-move', channel='web'))
            try:
                await rules.respond(state, f'Хочу провести интернет в квартиру{separator}учебная улица, дом {first}.')
                assert state.address.house_id == 'training-house-a' and state.active_offer
                await rules.respond(state, '18.')
                assert state.address.house_id == 'training-house-a'
                await rules.respond(state, f'Ой, секунду я переезжаю, правильный корпус {second}.')
                assert state.address.house_id == 'uchebnaya-18-k2'
                assert state.active_offer is None and rules.proposed_action == 'coverage_request'
                await rules.respond(state, 'Добрый день. Улица Пушкина, дом двадцать два. Мне нужен интернет в квартиру.')
                assert state.address.house_id == 'demo-1-22' and rules.coverage_status == 'unavailable'
                await rules.respond(state, 'Я ошибся, дом двадцать один. Улица та же.')
                assert state.address.house_id == 'demo-1-21' and state.active_offer
            finally:
                await rules.reads.close()

    asyncio.run(exercise())
