import asyncio
import json

import httpx
import pytest

from cielink import live_advisor
from cielink.live_advisor import AdvisorClient, AdvisorSession, MODEL, POLZA_ORIGIN


def completed_advice(action, evidence=1, *, finish_reason='stop'):
    return httpx.Response(200, json={'choices': [{
        'finish_reason': finish_reason,
        'message': {'content': json.dumps({'action': action, 'evidence_turn': evidence})},
    }]})


@pytest.mark.parametrize(('action', 'evidence', 'finish_reason', 'status'), [
    ('clarify_house', 2, 'stop', 'observed'),
    ('clarify_street', 2, 'stop', 'invalid'),
    ('clarify_house', 99, 'stop', 'invalid'),
    ('write_crm', 2, 'stop', 'invalid'),
    ('clarify_house', 2, 'length', 'invalid'),
])
def test_advice_requires_a_missing_field_and_real_evidence(action, evidence, finish_reason, status):
    async def exercise():
        def respond(request):
            payload = json.loads(request.content)
            assert str(request.url) == f'{POLZA_ORIGIN}/api/v1/chat/completions'
            assert payload['model'] == 'openai/gpt-6-luna' and payload['reasoning']['effort'] == 'none'
            assert payload['response_format']['json_schema']['strict'] is True
            context = json.loads(payload['messages'][-1]['content'])
            assert context['turns'][0]['text'] == '[номер скрыт]'
            assert 'Лесная' not in payload['messages'][-1]['content']
            return completed_advice(action, evidence, finish_reason=finish_reason)

        async with httpx.AsyncClient(base_url=POLZA_ORIGIN, transport=httpx.MockTransport(respond)) as http:
            session = AdvisorSession(AdvisorClient(http))
            session.observe(revision=1, address_revision=0, offset=0, text='семь два один пять',
                            reason=None, missing=[], local_reply=None, protect=False, is_current=lambda: True)
            session.observe(revision=2, address_revision=1, offset=100, text='Лесная',
                            reason='address_ambiguity', missing=['house'], local_reply='Уточнение адреса',
                            protect=True, is_current=lambda: True)
            await session.task
            event = json.loads(session.events[0][1])
            assert event['status'] == status and event['provider'] == 'polza' and event['model'] == MODEL
            assert (event.get('action') == action) == (status == 'observed')
            assert len(session.events) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize(('http_status', 'status'), [(401, 'provider_error'), (None, 'timeout')])
def test_provider_failure_is_recorded_and_releases_capacity(monkeypatch, http_status, status):
    async def exercise():
        async def respond(_request):
            if http_status is None:
                await asyncio.Event().wait()
            return httpx.Response(http_status)

        monkeypatch.setattr(live_advisor, 'TIMEOUT', 0.02)
        async with httpx.AsyncClient(base_url=POLZA_ORIGIN, transport=httpx.MockTransport(respond)) as http:
            advisor = AdvisorClient(http)
            session = AdvisorSession(advisor)
            session.observe(revision=1, address_revision=0, offset=0, text='В смысле?',
                            reason='unclear_intent', missing=[], local_reply='Уточнение запроса',
                            protect=False, is_current=lambda: True)
            await session.task
            event = json.loads(session.events[0][1])
            assert event['status'] == status and event.get('http_status') == http_status
            assert advisor.active == 0

    asyncio.run(exercise())


def test_overloaded_advisor_skips_instead_of_queuing(monkeypatch):
    async def exercise():
        entered, release = asyncio.Event(), asyncio.Event()

        async def respond(_request):
            entered.set()
            await release.wait()
            return completed_advice('none')

        monkeypatch.setattr(live_advisor, 'MAX_CONCURRENT', 1)
        async with httpx.AsyncClient(base_url=POLZA_ORIGIN, transport=httpx.MockTransport(respond)) as http:
            provider = AdvisorClient(http)
            first, second = AdvisorSession(provider), AdvisorSession(provider)
            turn = dict(revision=1, address_revision=0, offset=0, text='В смысле?',
                        reason='unclear_intent', missing=[], local_reply='Уточнение запроса',
                        protect=False, is_current=lambda: True)
            first.observe(**turn)
            try:
                await asyncio.wait_for(entered.wait(), 1)
                second.observe(**turn)
                await asyncio.wait_for(second.task, 1)
                assert json.loads(second.events[0][1])['status'] == 'busy'
                assert not first.task.done()
            finally:
                release.set()
            await first.task
            assert json.loads(first.events[0][1])['status'] == 'observed'
            assert provider.active == 0

    asyncio.run(exercise())
