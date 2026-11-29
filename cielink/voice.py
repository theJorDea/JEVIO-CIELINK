"""Local browser bridge for the voice training stand."""
import asyncio
from copy import copy
import json
import re
from .call_analysis import _SENSITIVE
from .consent import ConfirmedDialogue
from .crm import OperationStore
from . import review_recording
from .review import ReviewStore
from dataclasses import asdict
from anyio import CancelScope
import os
from .consultation import Consultation
from .quotes import FixtureQuoteAdapter
from .voice_routing import explanation, local_route, payment_answer, payment_request, split_social
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import Field, NonNegativeInt, TypeAdapter, ValidationError

from .domain import Contract, SessionContext, SessionState, PartialInput, FinalInput, handle_input
from .live_advisor import AdvisorSession
from .voice_llm import VoiceLLM, VoiceLLMError
from .trial_funnel import phrase_for

STATIC = Path(__file__).with_name('static')
router = APIRouter()
router.include_router(review_recording.router)

_SUPPORTED_REGION = re.compile(
    r'\b(?:санкт[- ]петербург\w*|спб|ленинградск\w*\s+област\w*|ленобласт\w*)\b',
    re.IGNORECASE,
)
_OUT_OF_SCOPE_REGION = re.compile(
    r'\b(?:москв\w*|московск\w*\s+област\w*|новосибирск\w*|екатеринбург\w*|'
    r'казан\w*|краснодар\w*|соч\w*|псковск\w*|мурманск\w*|вологодск\w*)\b',
    re.IGNORECASE,
)


_REPEAT = re.compile(
    r'(?:(?:а|ой|oh|sorry|извините|простите|(?:я )?(?:вас )?перебил[аи]?|'
    r'(?:я )?не (?:расслышал[аи]?|услышал[аи]?)) )*'
    r'(?:(?:(?:можно|можете) )?повтори(?:те|ть)?(?: (?:это|еще раз|что вы сказали))?'
    r'|можно еще раз'
    r'|(?:что|че) еще раз|что вы (?:только что )?сказали|скажите еще раз|еще раз)'
    r'(?: пожалуйста)?'
)


_OFFER_QUESTION = re.compile(r'\?|\b(?:подскаж\w*|интересу\w*|узнать|объясн\w*|почему|сколько|како\w*)\b', re.I)
_OFFER_FACTS = {
    'speed': 'Какая скорость?',
    'recurring': 'Какой тариф?',
    'after_promo': 'Сколько после акции?',
    'upfront': 'Сколько всего при подключении?',
}


def _repeat_request(text, interrupted):
    phrase = phrase_for(text)
    return _REPEAT.fullmatch(phrase) or (interrupted and phrase in {'а', 'что', 'че'})


def _safe_conversation_text(text):
    return bool(text and not _SENSITIVE.search(text) and not re.search(r'\d|\bsk_', text, re.I))


class VoiceConfig(Contract):
    stt: Literal['browser', 'text']
    tts: Literal['browser', 'text']
    llm: Literal['rules', 'ollama', 'openai-compatible', 'polza', 'none']
    mode: Literal['sequential', 'early', 'speculative']

    @classmethod
    def load(cls):
        return cls(stt=os.getenv('CIELINK_STT', 'browser'), tts=os.getenv('CIELINK_TTS', 'browser'),
                   llm=VoiceLLM.configured_provider(),
                   mode=os.getenv('CIELINK_READ_MODE', 'speculative'))


class Playback(Contract):
    type: Literal['playback_started', 'playback_ended', 'playback_interrupted', 'text_displayed']
    reply_id: str
    offset_ms: NonNegativeInt
    latency_ms: Annotated[int, Field(strict=True, ge=0, le=120_000)] | None = None


INPUT = TypeAdapter(Annotated[Playback | PartialInput | FinalInput, Field(discriminator='type')])


@router.get('/voice', include_in_schema=False)
def voice_page():
    return FileResponse(STATIC / 'voice.html')


@router.get('/static/voice.js', include_in_schema=False)
def voice_script():
    return FileResponse(STATIC / 'voice.js', media_type='text/javascript')


class _VoiceConsultation(Consultation):
    # The consent layer can write CRM or consult, never both in one turn. Mark
    # the latter at the boundary rather than duplicating its phrase classifier.
    read_only = False
    obsolete = False

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.voice_llm = VoiceLLM.from_env()
        self.voice_history: list[dict[str, str]] = []
        self.allow_freeform = True
        self.allow_offer_question = True
        self.hangup_requested = False

    async def _resolve(self, phrase):
        result = await super()._resolve(phrase)
        if self.obsolete:
            # Even a cancellation-ignoring address adapter may not select a
            # new request on the coordinator after a correction took ownership.
            raise asyncio.CancelledError
        return result

    async def respond(self, state, text):
        self.read_only = True
        self.needs_rephrase = False
        self.proposed_action = None
        body, social = split_social(text)
        if social:
            self.route = social
            if social == 'local:thanks':
                return 'Пожалуйста!'
            if social == 'local:filler':
                return 'Да, слушаю вас.'
            if social == 'local:farewell':
                return 'До свидания!'
            return ('Да, я вас слышу. Чем могу помочь?' if text.casefold().startswith('ал')
                    else 'Здравствуйте! Чем могу помочь?')
        text = body
        if _OUT_OF_SCOPE_REGION.search(text) and not _SUPPORTED_REGION.search(text):
            self.route = 'local:scope'
            return ('Сейчас я помогаю только с подключением в Санкт-Петербурге и Ленинградской области. '
                    'Назовите адрес в этом регионе, если хотите проверить подключение.')
        self.route = local_route(text)
        if payment_request(text):
            return payment_answer(text)
        if educational := await explanation(text, on_comparison=getattr(self, 'on_comparison', None)):
            answer, self.route = educational
            return answer
        answer = await super().respond(state, text)
        if 'equipment' in self.lookup_trace or (self.discussing_equipment and self.proposed_action == 'handoff'):
            self.route = 'local:equipment'
        if (self.needs_rephrase and state.address and state.active_offer and self.voice_llm
                and self.allow_offer_question and _OFFER_QUESTION.search(text) and _safe_conversation_text(text)):
            # Resolve an unfamiliar question about terms to a server-owned fact. There
            # are no model-selectable transitions for consent, coverage or mutations.
            timeout = min(self.voice_llm.timeout, 1.4)
            try:
                topic = await asyncio.wait_for(
                    asyncio.to_thread(self.voice_llm.offer_topic, text, timeout=timeout), timeout)
                if canonical_question := _OFFER_FACTS.get(topic):
                    answer = await super().respond(state, canonical_question)
                    self.route = 'llm:offer_topic'
            except (VoiceLLMError, TimeoutError):
                pass
        elif self._can_use_freeform(state, answer) and _safe_conversation_text(text):
            try:
                candidate = await asyncio.wait_for(
                    asyncio.to_thread(self.voice_llm.respond, text,
                                      context=self._voice_context(state), history=self.voice_history),
                    timeout=getattr(self.voice_llm, 'timeout', 2.0),
                )
                if VoiceLLM.valid_social_reply(candidate):
                    answer = candidate
                    self.needs_rephrase = False
                    self.route = 'llm:conversation'
            except (VoiceLLMError, TimeoutError):
                pass
        return answer

    def _can_use_freeform(self, state, answer: str) -> bool:
        in_consultation = (state.address or state.pending_clarification or self.connection_requested
                           or self.pending_street or self.pending_house or self.discussing_equipment
                           or self.presented_tariffs or self.unresolved_address)
        return bool(self.voice_llm and self.allow_freeform and not in_consultation
                    and not self.proposed_action and not self.lookup_trace
                    and (self.needs_rephrase or answer == 'Подскажу. По какому адресу вы хотите подключить интернет?'))

    def _voice_context(self, state) -> str:
        if state.address:
            stage = 'адрес уже записан, обсуждаем подключение'
        elif self.pending_street:
            stage = 'улица уже известна, нужен номер дома'
        elif self.pending_house:
            stage = 'номер дома уже известен, нужна улица'
        else:
            stage = 'выясняем, с чем помочь'
        return (
            f'Этап: {stage}. Проверенные условия подключения {"есть" if state.active_offer else "ещё не получены"}.'
        )


async def _routed_turn(dialogue, rules, state, text, *, previous, interrupted):
    # Keep proposal invalidation, delivery and transaction semantics owned by
    # ConfirmedDialogue. A branch which never enters consultation is local CRM.
    rules.hangup_requested = False
    rules.allow_freeform = not (dialogue.proposal or dialogue.receipt)
    rules.allow_offer_question = not (dialogue.receipt or (dialogue.proposal and dialogue.proposal.collecting_phone))
    if previous and _repeat_request(text, interrupted):
        rules.route = 'local:repeat'
        return dialogue.repeat(previous), rules.route
    body, social = split_social(text)
    if social == 'local:farewell':
        rules.route = social
        rules.hangup_requested = True
        dialogue.proposal = None
        answer = await (dialogue.respond(state, text) if dialogue.receipt else rules.respond(state, text))
        return answer, rules.route
    if dialogue.is_farewell(text):
        rules.route = 'local:farewell'
        rules.hangup_requested = True
        return await dialogue.respond(state, text), rules.route
    rules.route = 'local:crm'
    answer = await dialogue.respond(state, text if social else body)
    if dialogue.farewell or (dialogue.receipt and dialogue.finished):
        rules.hangup_requested = True
    return answer, rules.route


@router.websocket('/ws/voice')
async def voice_socket(ws: WebSocket):
    # Browsers must not connect to the local training service from another site.
    origin = ws.headers.get('origin')
    if origin and origin not in {f"http://{ws.headers['host']}", f"https://{ws.headers['host']}"}:
        await ws.close(code=1008)
        return
    config = VoiceConfig.load()
    await ws.accept()
    sid = uuid4().hex
    state = SessionState(context=SessionContext(session_id=sid, channel='web'))
    review = await asyncio.to_thread(ReviewStore)
    await asyncio.to_thread(review.start_session, sid)
    dsn = os.getenv('CIELINK_CRM_URL')
    if not dsn:
        Path('local-data').mkdir(exist_ok=True)
        dsn = 'sqlite:///local-data/crm.sqlite3'
    store = await asyncio.to_thread(OperationStore, dsn)
    rules = _VoiceConsultation(FixtureQuoteAdapter(), config.mode)
    comparing = False
    async def comparison_started():
        nonlocal comparing
        comparing = True
        if ws.headers.get('x-cielink-wait-cue') == '1':
            await ws.send_json({'type': 'lookup_pending', 'input_offset_ms': reply_offset})
    rules.on_comparison = comparison_started
    if rules.voice_llm is None and config.llm not in {'none', 'rules'}:
        config.llm = 'rules'
    consultation = ConfirmedDialogue(rules, store)
    provider = getattr(ws.app.state, 'live_advisor', None)
    advisor = AdvisorSession(provider) if provider else None
    active_reply = None
    started = False
    spoken_text = None
    interrupted = False
    spoken_offer = None
    price_evidence = ('offer_verified', None)
    async def record(kind, offset, text=None, **metrics):
        await asyncio.to_thread(review.append_event, sid, kind, offset, text, **metrics)
    seq = 0
    incoming = asyncio.create_task(ws.receive_text())
    pending = None
    partial_work = False
    before_turn = None
    turn_text = superseded_text = None
    retired = set()

    def forget(task):
        retired.discard(task)
        if not task.cancelled():
            task.exception()  # detached, superseded work must never publish

    async def publish():
        nonlocal pending, active_reply, started, spoken_offer, spoken_text, seq, interrupted, price_evidence
        text, route = pending.result()
        decision_ms = round(1000 * (asyncio.get_running_loop().time() - decision_started))
        pending = None
        action = 'hangup' if rules.hangup_requested else 'continue'
        active_reply, started = uuid4().hex, False
        spoken_text = text
        interrupted = False
        spoken_offer = state.active_offer.model_dump(mode='json') if state.active_offer else None
        price_evidence = rules.price_evidence(text, spoken_offer)
        # No disk I/O between the actor's freshness check and the first send.
        seq += 1
        await ws.send_json({'type': 'event', 'event': {'type': 'reply_generated', 'sequence': seq,
                            'session_id': sid, 'reply_id': active_reply, 'offset_ms': reply_offset,
                            'text': text, 'route': route, 'decision_ms': decision_ms,
                            'reads': list(rules.reads.trace), 'context': {
                                'house_id': state.address.house_id if state.address else None,
                                'monthly_budget': str(state.monthly_budget) if state.monthly_budget is not None else None,
                                'needs': list(state.needs)}, 'lookups': rules.lookup_trace,
                            'operation': ({'type': consultation.receipt.operation_type,
                                           'number': consultation.receipt.spoken_reference}
                                          if consultation.receipt else None)}})
        reply_payload = {'type': 'reply', 'text': text, 'reply_id': active_reply,
                         'input_offset_ms': reply_offset, 'route': route}
        if action == 'hangup':
            reply_payload['action'] = action
        await ws.send_json(reply_payload)
        if not private_turn and _safe_conversation_text(state.final_text) and _safe_conversation_text(text):
            rules.voice_history = (rules.voice_history + [
                {'role': 'user', 'content': state.final_text},
                {'role': 'assistant', 'content': text},
            ])[-8:]
        with CancelScope(shield=True):
            await record('reply_generated', reply_offset, text, route=route, decision_ms=decision_ms)
        if (advisor and not private_turn and rules.read_only and not consultation.proposal
                and not consultation.receipt and not consultation.finished and action == 'continue'
                and not incoming.done() and not payment_request(state.final_text)):
            lookup = rules.lookup_trace.get('address', {})
            missing = []
            if rules.pending_street:
                missing.append('house')
            if rules.pending_house:
                missing.append('street')
            if state.pending_clarification or lookup.get('result', {}).get('status') == 'needs_clarification':
                missing.append('building')
            reason = ('address_ambiguity' if missing and lookup else
                      'unclear_intent' if rules.needs_rephrase or route == 'llm:conversation' else None)
            local_reply = ('Уточнение адреса' if reason == 'address_ambiguity' else
                           'Ответ основной модели на общий вопрос' if route == 'llm:conversation' else
                           text if reason else None)
            advisor.observe(revision=state.revisions['transcript'], address_revision=state.revisions.get('address', 0),
                            offset=reply_offset, text=state.final_text, reason=reason, missing=missing,
                            local_reply=local_reply, protect=bool(lookup or missing),
                            is_current=lambda: not incoming.done())

    try:
        await ws.send_json({'type': 'ready', 'session_id': sid, 'config': config.model_dump(),
                            'greeting': 'Здравствуйте! С радостью помогу подобрать домашний интернет. Что вас интересует?',
                            **review_recording.ready_fields(ws, sid, review)})
        while True:
            if pending is not None:
                await asyncio.wait((incoming, pending), return_when=asyncio.FIRST_COMPLETED)
                # Input wins ties against read-only work. A CRM transaction, on
                # the other hand, owns its whole turn through receipt publication.
                if not incoming.done() or not rules.read_only or (partial_work and pending.done()):
                    await asyncio.shield(pending)
                    if partial_work:
                        pending = None
                    else:
                        await publish()
                    continue
            raw = await incoming
            incoming = asyncio.create_task(ws.receive_text())
            try:
                if len(raw) > 8192:
                    raise ValueError('message too long')
                inp = INPUT.validate_python(json.loads(raw))
                if isinstance(inp, Playback):
                    if inp.reply_id != active_reply or (inp.type == 'playback_started' and started):
                        continue  # late callbacks from a cancelled utterance
                    if inp.type == 'playback_ended' and not started:
                        continue
                    if inp.type == 'text_displayed' and config.tts != 'text':
                        continue
                    if inp.type == 'playback_interrupted':
                        interrupted = True
                        if advisor:
                            advisor.invalidate('interruption')
                    if inp.type in ('playback_ended', 'text_displayed'):
                        consultation.delivered(spoken_text)
                        kind, snapshot = price_evidence
                        await record(kind, inp.offset_ms, json.dumps(snapshot, ensure_ascii=False))
                    started = inp.type == 'playback_started'
                    if not started:
                        active_reply = None
                    await record(inp.type, inp.offset_ms, spoken_text if inp.type in ('playback_ended', 'text_displayed') else None)
                    if inp.type == 'playback_started' and inp.latency_ms is not None:
                        await record('turn_latency', inp.offset_ms, str(inp.latency_ms))
                    seq += 1
                    await ws.send_json({'type': 'event', 'event': {**inp.model_dump(exclude_none=True), 'session_id': sid, 'sequence': seq}})
                    continue
                result = handle_input(state, inp)
            except (ValidationError, ValueError):
                await ws.send_json({'type': 'error', 'message': 'Некорректное событие или время реплики.'})
                continue
            if advisor:
                advisor.invalidate('new_input')
            if active_reply and started:
                interrupted = True  # The transcript can beat the player's interrupt callback.
            active_reply, started = None, False  # reject callbacks immediately on barge-in
            if pending is not None:
                # Keep parsed address/base/budgets, not unpublished products of
                # the obsolete turn. Detach all mutable turn state before cancel.
                result.state = result.state.model_copy(deep=True)
                old_rules = rules
                rules = copy(old_rules)
                old_rules.obsolete = True
                rules.prepared = None
                if comparing and not partial_work:
                    # The external explanation touched no address, quote or CRM data.
                    # Reattach the pre-turn proposal while the old coroutine unwinds.
                    consultation = before_turn
                    consultation.consultation = rules
                    if consultation.proposal and consultation.proposal.collecting_phone:
                        # A yes after a different question cannot verify the contact.
                        consultation.proposal.delivered = False
                else:
                    rules.reads.invalidate()
                    if partial_work:
                        consultation.consultation = rules  # partials never alter consent
                    else:
                        result.state.active_offer = None
                        rules.coverage_status = rules.proposed_action = None
                        receipt = consultation.receipt
                        consultation = ConfirmedDialogue(rules, store)
                        consultation.receipt = receipt
                if not partial_work:
                    superseded_text = turn_text
                    spoken_text = None
                    if not comparing:
                        spoken_offer = None
                comparing = False
                retired.add(pending)
                pending.add_done_callback(forget)
                pending.cancel()
                pending = None
            await record(inp.type, inp.offset_ms, inp.text)
            state = result.state
            seq += 1
            await ws.send_json({'type': 'event', 'event': {**result.event.model_dump(), 'sequence': seq}})
            if isinstance(inp, PartialInput) and not consultation.finished and not consultation.receipt:
                partial_work = rules.read_only = True
                pending = asyncio.create_task(rules.partial(state, inp.text))
            if isinstance(inp, FinalInput):
                partial_work = False
                comparing = False
                before_turn = copy(consultation)
                before_turn.proposal = copy(consultation.proposal)
                reply_offset = inp.offset_ms
                private_turn = bool(consultation.proposal and consultation.proposal.collecting_phone)
                rules.read_only = False
                rules.lookup_trace = {}
                turn_text = superseded_text if superseded_text and _repeat_request(inp.text, interrupted) else inp.text
                superseded_text = None
                decision_started = asyncio.get_running_loop().time()
                pending = asyncio.create_task(_routed_turn(
                    consultation, rules, state, turn_text, previous=spoken_text, interrupted=interrupted,
                ))
    except WebSocketDisconnect:
        return
    finally:
        if advisor:
            advisor.invalidate('disconnect')
        review_recording.revoke(ws, sid)
        # The ASGI host may cancel the socket scope immediately on disconnect.
        # Persist the terminal state before draining cancellable speculative reads.
        with CancelScope(shield=True):
            incoming.cancel()
            await asyncio.gather(incoming, return_exceptions=True)
            if pending is not None:
                if rules.read_only:
                    rules.obsolete = True
                    rules.reads.invalidate()
                    pending.cancel()
                    retired.add(pending)
                else:
                    await asyncio.gather(pending, return_exceptions=True)
            receipt = asdict(consultation.receipt) if consultation.receipt else None
            outcome = receipt['operation_type'] if receipt else (
                'no_action' if consultation.no_action or rules.hangup_requested else 'disconnected'
            )
            await asyncio.to_thread(review.finish_session, sid, outcome, receipt=receipt,
                                    offer=spoken_offer, coverage_status=rules.coverage_status,
                                    phone=consultation.masked_phone,
                                    address=(rules.describe(state.address) if state.address
                                             else rules.unresolved_address),
                                    advisor_events=advisor.events if advisor else ())
            await rules.reads.close()
            if retired:
                await asyncio.gather(*retired, return_exceptions=True)
