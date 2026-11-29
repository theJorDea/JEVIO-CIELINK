import asyncio

import pytest

from cielink.consent import ConfirmedDialogue
from cielink.consultation import Consultation
from cielink.crm import OperationStore
from cielink.domain import SessionContext, SessionState
from cielink.quotes import DUAL_CALLS, FixtureQuoteAdapter, REMOTE_WORK


def run_call(tmp_path, turns):
    async def exercise():
        state = SessionState(context=SessionContext(session_id='family', channel='web'))
        rules = Consultation(FixtureQuoteAdapter())
        dialogue = ConfirmedDialogue(rules, OperationStore(f'sqlite:///{tmp_path / "crm.db"}'))
        try:
            await turns(state, dialogue, lambda text: dialogue.respond(state, text))
        finally:
            await rules.reads.close()
    asyncio.run(exercise())


def test_family_can_compare_change_and_order_one_verified_tariff(tmp_path):
    async def turns(state, dialogue, say):
        answer = await say('У нас с мужем созвоны одновременно. Хотелось бы, чтобы в этот раз завис только кот на заднем плане.')
        assert 'улицу' in answer
        comparison = await say('Улица Пушкина, дом 12, корпус 13.')
        assert all(part in comparison for part in ('Учебная акция 400', '950 рублей', '3 месяцев',
                                                   'затем 1450 рублей', 'T-400 / T-500', '1700 рублей'))
        assert state.address.house_id == 'demo-pushkina-12-k13'
        assert state.needs == [DUAL_CALLS] and dialogue.proposal is None
        assert state.active_offer is None
        assert 'условия' in await say('да')
        quoted = await say('А когда акция закончится, сколько мы будем платить?')
        assert quoted == ('Первый — 1450 рублей в месяц после акции. Второй — 1700 рублей в месяц без акции. '
                          'Какой тариф выбираете?')
        assert await say('Сколько будем платить после акции?') == quoted
        assert dialogue.proposal is None
        await say('Давайте второй тариф')
        previous = dialogue.proposal.key
        assert state.active_offer.offer_id == 't-400-500-monthly'
        await say('Берём первый тариф со скидкой')
        assert dialogue.proposal.key != previous
        assert dialogue.proposal.terms['offer']['offer_id'] == 'demo-promo-400'
        dialogue.delivered()
        assert 'номер' in await say('Оформляйте')
        await say('8 900 000 12 34')
        dialogue.delivered()
        assert 'Номер заявки' in await say('Всё верно')
        assert dialogue.receipt.confirmed_terms['needs'] == [DUAL_CALLS]
        assert dialogue.receipt.confirmed_terms['offer']['offer_id'] == 'demo-promo-400'
        assert dialogue.store.lookup_operation(previous) is None
    run_call(tmp_path, turns)


@pytest.mark.parametrize('unclear', [
    'Берём второй тариф со скидкой', 'Хочу первый без акции', 'Не хочу первый тариф',
    'Берём первый или второй', 'Берём первый тариф со скидкой?',
])
def test_conflicting_or_negative_features_cannot_select_an_offer(tmp_path, unclear):
    async def turns(state, dialogue, say):
        await say('Улица Пушкина дом 12 корпус 13, работаем из дома вдвоём')
        await say(unclear)
        assert state.active_offer is None and dialogue.proposal is None
        answer = await say('Не первый, а второй без скидки')
        assert '1700 рублей' in answer and state.active_offer.offer_id == 't-400-500-monthly'
        assert dialogue.proposal.terms['offer']['offer_id'] == 't-400-500-monthly'
    run_call(tmp_path, turns)


@pytest.mark.parametrize(('choice', 'offer'), [
    ('Берём 1-й тариф со скидкой.', 'demo-promo-400'), ('2-й', 't-400-500-monthly'),
    ('1', 'demo-promo-400'), ('2', 't-400-500-monthly'),
])
def test_asr_numeric_selection_requires_presented_tariffs(tmp_path, choice, offer):
    async def turns(state, dialogue, say):
        await say('Пушкина дом 12 корпус 13, работаем из дома вдвоём')
        await say(choice)
        assert dialogue.proposal.terms['offer']['offer_id'] == offer
    run_call(tmp_path, turns)


def test_comparison_uses_current_budget_and_building(tmp_path):
    async def turns(state, dialogue, say):
        await say('Пушкина, дом 12, корпус 13')
        assert 'Какой тариф выбираете' in await say('Сравните тарифы')
        await say('Давайте второй тариф')
        assert state.active_offer.offer_id == 't-400-500-monthly'
        await say('Бюджет до 1800 в месяц')
        assert dialogue.proposal.terms['offer']['offer_id'] == 't-400-500-monthly'
        previous_key = dialogue.proposal.key
        cheaper = await say('Бюджет до 1500 в месяц')
        assert 'превышает новый бюджет' in cheaper
        assert dialogue.proposal.key != previous_key and dialogue.store.lookup_operation(previous_key) is None
        assert '1450 рублей' in cheaper and '1700 рублей' not in cheaper
        assert state.active_offer.offer_id == 'demo-promo-400'
        only = await say('Беру второй тариф')
        assert 'только один тариф' in only and dialogue.proposal is None
        await say('Стоп, корпус 14')
        assert state.active_offer is None and dialogue.proposal.kind == 'coverage_request'
        assert '1700 рублей' not in await say('Беру второй тариф')
        assert state.active_offer is None
    run_call(tmp_path, turns)


@pytest.mark.parametrize(('text', 'need'), [
    ('Улица Пушкина, дом 12, корпус 13, работаем из дома вдвоём.', REMOTE_WORK),
    ('Работаем из дома вдвоём, улица Пушкина дом 12 корпус 13.', REMOTE_WORK),
    ('Пушкина дом 12 корпус 13 у нас с мужем созвоны одновременно', DUAL_CALLS),
    ('У нас с мужем созвоны одновременно на улице Пушкина дом 12 корпус 13', DUAL_CALLS),
])
def test_work_and_address_in_one_turn(tmp_path, text, need):
    async def turns(state, dialogue, say):
        answer = await say(text)
        assert 'Какой тариф выбираете' in answer
        assert state.address.house_id == 'demo-pushkina-12-k13'
        assert state.needs == [need] and dialogue.proposal is None
        await say('Берём вариант без акции')
        assert state.active_offer.offer_id == 't-400-500-monthly'
    run_call(tmp_path, turns)


def test_asr_colons_separate_both_needs_from_the_address(tmp_path):
    async def turns(state, dialogue, say):
        answer = await say('Мы с мужем работаем из дома: у нас видеозвонки одновременно: улица Пушкина, дом 12, корпус 13.')
        assert state.address.house_id == 'demo-pushkina-12-k13'
        assert set(state.needs) == {REMOTE_WORK, DUAL_CALLS}
        assert 'Какой тариф выбираете' in answer and dialogue.proposal is None
    run_call(tmp_path, turns)
