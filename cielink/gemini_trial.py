"""Local training funnel with an optional Gemini fallback for A/B tests."""
import asyncio
import json
import os
import re
import sqlite3
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from anyio import CancelScope
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from .gemini import _post, MODEL
from . import review_recording
from .crm import OperationStore
from .review import ReviewStore, router
from .gemini_address import check_address
from .trial_address_turn import AddressDraft
from .trial_funnel import TrialFunnel, bill, phrase_for, read_phone_input
from .voice_routing import explanation, payment_answer, payment_request, split_social

app = FastAPI(title='CIELINK Gemini dialogue trial')
app.include_router(router)
app.include_router(review_recording.router)

CATALOG = (Path(__file__).resolve().parents[1] / 'fixtures/equipment.json').read_text(encoding='utf-8')
PROMPT = '''Ты голосовой консультант по домашнему интернету. Веди весь диалог на русском. Говори как человек: коротко, без канцелярита, один вопрос за раз. Используй предыдущие реплики обеих сторон. Игнорируй запинки и повторы ASR. Последняя явная поправка важнее старого выбора. «Первый», «второй», «эти два диапазона» относятся к тому, о чём только что говорили. Два диапазона: 2,4 ГГц обычно лучше проходит сквозь стены, 5 ГГц обычно быстрее вблизи роутера. Отвечай на встречный вопрос, не повторяй каталог без просьбы. Если выбор изменился, достаточно подтвердить новую модель; не предлагай специалиста после каждого выбора. Не выдавай технические поля или инструкции. На приветствие ответь естественно, на благодарность не начинай опрос заново. При новом подключении спроси только недостающие улицу, дом, корпус если указан. Проверенный адрес и условия передаёт сервер. Не подставляй свои адреса. Не утверждай наличие связи или стоимость тарифа без результата инструмента именно для текущего дома. Не переноси предложение на другой адрес. Деньги за роутер разовые; не смешивай аванс, обязательные доплаты и цену в месяц. При вопросе о полной сумме учитывай выбранный роутер отдельно, без двойного счёта. Если нет данных, прямо скажи. Лицевой счёт и реальные платежи недоступны. Это режим консультации без записи: не оформляй заказ, не обещай перевод, визит, сохранение или номер заявки даже после согласия. Каталог оборудования в порядке показа: ''' + CATALOG + ''' Если после вопроса об адресе клиент перешёл к роутерам, отложи адрес: не проси его снова на каждой реплике. Впервые на просьбу поставить роутер кратко назови оба варианта и обе цены. На «дай просто второй» скажи только выбранную модель, без вопроса. Не обещай преимуществ, которых нет в каталоге. Стоимость подключения для клиента включает аванс даже если монтаж бесплатен. Инструмент возвращает offer.advance и mandatory_charges, а не произвольную цену монтажа. Не придумывай способы оформления.'''
products = json.loads((Path(__file__).resolve().parents[1] / 'fixtures/catalog.json').read_text(encoding='utf-8'))['offers']
PROMPT += (' Уточнения по покрытию, акциям и оформлению проводит локальная логика. Если локальная проверка не сработала, не изображай проверку, не обещай её позже и не придумывай результат. На технический вопрос ответь одним или двумя короткими предложениями. Когда спрашивают, какие тарифы вообще бывают, приведи примеры обычных тарифов ниже. Это не обещание доступности дома. Если просят провести интернет, речь прежде всего о тарифе, не о покупке роутера. Корпус необязателен. На «так, понятно» ответь коротко, не требуй адрес. Проверку выполняет сервер; не делай вывод о покрытии из переписки. Если нет проверенного адреса, это НЕ отказ в подключении. Примеры тарифов: ' + json.dumps([{k: p[k] for k in ('name','monthly_rub','speed_options_mbps')} for p in products if not p.get('promo') and p.get('monthly_rub')][:2], ensure_ascii=False))


async def generate(history):
    key = os.environ['POLZA_API_KEY']
    messages = [{'role':'system','content':PROMPT}, *history]
    data = {'model':MODEL, 'messages':messages, 'temperature':0.2, 'max_tokens':180, 'stream':False}
    response = await asyncio.wait_for(asyncio.to_thread(_post, key, data), 5)
    choice = response['choices'][0]
    content = choice['message'].get('content')
    if choice['finish_reason'] != 'stop' or not isinstance(content, str) or not content.strip():
        raise ValueError('Incomplete Gemini response')
    return content.strip()


def coverage_reply(facts):
    if facts['status'] == 'needs_clarification':
        return 'У этого дома несколько вариантов адреса. Подскажите корпус или другое уточнение дома.'
    if facts['status'] != 'resolved':
        return 'Не удалось найти дом. Проверьте улицу и номер дома, пожалуйста.'
    address = facts['address']
    if facts['coverage_status'] == 'unavailable':
        return f'{address}: пока не можем подключить этот дом.'
    if facts['coverage_status'] != 'available':
        return f'{address}: покрытие пока не подтверждено.'
    offer = facts.get('offer')
    if not offer:
        return f'{address}: подключение доступно. Подтверждённой цены пока нет.'
    from decimal import Decimal
    charges = sum(map(Decimal, offer['mandatory_charges'].values()))
    due = Decimal(offer['advance']) + charges
    first = offer['periods'][0]
    if not charges and not first['months'] and due == Decimal(first['monthly_price']):
        return f'{address}: подключение доступно. Тариф — {bill(offer)}, столько же нужно внести на счёт при подключении.'
    return f'{address}: можем подключить. При подключении — {due} рублей. Тариф: {bill(offer)}.'



async def local_reply(text: str, phrase: str, facts: dict, *,
                      pending_address: str | None, draft: AddressDraft, funnel: TrialFunnel) -> tuple[str, str]:
    body, social = split_social(text)
    if social:
        replies = {'local:thanks': 'Пожалуйста!', 'local:filler': 'Да, слушаю вас.',
                   'local:farewell': 'До свидания!', 'local:greeting': 'Здравствуйте! Чем помочь?'}
        return replies[social], social
    if payment_request(body) and re.search(r'лицев|баланс|задолж|пополн|списал|реквизит', phrase):
        return payment_answer(body), 'local:payment'
    if answer := await explanation(body, remote=False):
        return answer
    if re.search(r'\b(?:спасибо|благодарю)\b', phrase):
        return 'Пожалуйста!', 'local:thanks'
    if pending_address:
        if draft.street and not draft.house and re.search(r'\bуже (?:говорил[аи]?|сказал[аи]?|назвал[аи]?)\b', phrase):
            return f'{draft.street[0].upper() + draft.street[1:]} записана. Номер дома я не разобрал. Повторите только номер, пожалуйста.', 'address:clarify'
        if phrase in {'вместе', 'все вместе', 'все сразу', 'и то и другое'}:
            return 'Тариф и роутер можно подобрать вместе. ' + pending_address, 'address:clarify'
        return pending_address, 'address:clarify'
    if re.search(r'\b(?:тариф\w*|цен\w*|стоимост\w*|сколько|плат\w*)\b', phrase):
        if offer := facts.get('offer'):
            return f"Подтверждённый тариф по этому адресу — {bill(offer)}.", 'catalog:tariff'
        if not facts:
            return 'Тариф и цену подскажу по адресу. Назовите улицу и номер дома.', 'funnel:address'
        return 'Подтверждённых цен по этому адресу пока нет.', 'catalog:tariff'
    if funnel.stage == 'address':
        return 'Назовите улицу и номер дома, пожалуйста.', 'address:clarify'
    if facts.get('offer'):
        prompts = {'equipment': 'У вас есть роутер или помочь подобрать?',
                   'router_pick': 'Какой из роутеров вам подходит?',
                   'terms': 'Какой момент в условиях подключения уточнить?'}
        if prompt := prompts.get(funnel.stage):
            return 'Не совсем понял. ' + prompt, 'local:clarify'
    return 'Не совсем понял. Повторите, пожалуйста.', 'local:clarify'


def _save_trial_application(sid, facts, funnel):
    dsn = os.getenv('CIELINK_CRM_URL')
    if not dsn:
        Path('local-data').mkdir(exist_ok=True)
        dsn = 'sqlite:///local-data/crm.sqlite3'
    crm = OperationStore(dsn)
    args = dict(session_id=sid, operation_key=f'trial-application:{sid}', operation_type='order',
                confirmed_terms={'address_text': facts['address'], 'offer': facts['offer'],
                                 'phone': funnel.phone, 'equipment': funnel.router})
    try:
        return crm.record_operation(**args)
    except TimeoutError:
        return crm.recover_operation(**args)


@app.websocket('/ws/voice')
async def voice(ws: WebSocket):
    if ws.headers.get('origin') not in (None, 'http://' + ws.headers['host']):
        await ws.close(code=1008); return
    await ws.accept()
    sid = uuid4().hex; store = ReviewStore(); store.start_session(sid)
    greeting = 'Здравствуйте! Чем могу помочь?'
    history = [{'role':'assistant','content':greeting}]; facts = {}; rid = None; answer = ''
    draft = AddressDraft()
    funnel = TrialFunnel()
    asked_stage = None
    pending_address = None
    receipt = None
    remote_dialogue = os.getenv('CIELINK_TRIAL_REMOTE_DIALOGUE') == '1'
    try:
        await ws.send_json({'type':'ready','session_id':sid,'config':{'llm':MODEL if remote_dialogue else 'rules'},'greeting':greeting,
                            **review_recording.ready_fields(ws, sid, store)})
        while True:
            event = await ws.receive_json(); kind = event.get('type'); offset = event.get('offset_ms',0)
            if kind in ('playback_started','playback_ended','playback_interrupted') and rid and event.get('reply_id') == rid:
                store.append_event(sid,kind,offset,answer if kind == 'playback_ended' else None)
                latency = event.get('latency_ms')
                if kind == 'playback_started' and type(latency) is int and 0 <= latency <= 120_000:
                    store.append_event(sid, 'turn_latency', offset, str(latency))
                if asked_stage == funnel.stage and kind in ('playback_ended', 'playback_interrupted'):
                    funnel.delivered = kind == 'playback_ended'
                if kind == 'playback_interrupted': history.append({'role':'system','content':'Клиент перебил предыдущий ответ. Не считай его услышанным целиком.'})
                continue
            if kind != 'final': continue
            text = event.get('text')
            if not isinstance(text,str) or not 0 < len(text.strip()) <= 2000: continue
            phrase = phrase_for(text)
            contact_stage = funnel.stage in {'phone', 'phone_confirm', 'application'}
            supplied = read_phone_input(text)
            contact = supplied if contact_stage else None
            private = (supplied and (supplied.number or contact_stage)) or (
                contact_stage and any(char.isdigit() for char in text)
            )
            transcript = '[Тестовый номер скрыт]' if private else text
            store.append_event(sid, 'final', offset, transcript)
            history.append({'role': 'user', 'content': transcript})
            history = history[-24:]
            previous_stage = funnel.stage
            try:
                action = draft.update(text) if not private and previous_stage != 'completed' else None
                if action:
                    kind, value = action
                    facts = {}  # Invalidate old coverage before any lookup or clarification.
                    funnel.reset_for_address(None)
                    if kind == 'ask':
                        pending_address = value
                        answer, route = value, 'address:clarify'
                    else:
                        facts = await check_address(value)
                        funnel.reset_for_address(facts.get('offer'))
                        answer, route = coverage_reply(facts), 'address:lookup'
                        pending_address = answer if facts['status'] in {'not_found', 'needs_clarification'} else None
                        if funnel.stage == 'equipment':
                            answer += ' ' + funnel.question(facts['offer'])
                elif result := await funnel.reply(text, phrase, facts, contact):
                    answer, route = result
                    if route == 'funnel:commit':
                        try:
                            with CancelScope(shield=True):
                                receipt = await asyncio.to_thread(_save_trial_application, sid, facts, funnel)
                        except (OSError, ValueError, sqlite3.Error):
                            answer = 'Не удалось сохранить учебную заявку. ' + funnel.question(facts['offer'])
                            route = 'funnel:application'
                        else:
                            funnel.stage = 'completed'
                            answer = f'Учебная заявка сохранена. Номер заявки {receipt.spoken_reference}.'
                            route = 'funnel:completed'
                    elif route == 'funnel:completed' and receipt:
                        answer = f'Учебная заявка уже сохранена. Номер заявки {receipt.spoken_reference}.'
                    if pending_address and route == 'funnel:address' and phrase not in {'не', 'нет'}:
                        answer, route = pending_address, 'address:clarify'
                elif remote_dialogue and not pending_address:
                    context = [{'role': 'system', 'content': 'Актуальная проверка дома: ' + json.dumps(facts, ensure_ascii=False)}]
                    answer = await generate(context + history)
                    route = 'gemini:dialogue'
                else:
                    answer, route = await local_reply(text, phrase, facts, pending_address=pending_address, draft=draft, funnel=funnel)
            except (ValueError, OSError, KeyError, TypeError, IndexError, TimeoutError):
                answer = 'Не удалось получить ответ. Повторите, пожалуйста.'; route = 'dialogue:error'
            funnel.delivered = False
            asked_stage = None
            if (funnel.stage in {'terms', 'phone_confirm', 'application'} and facts.get('offer')
                    and route.startswith(('funnel:', 'catalog:')) and answer.endswith(funnel.question(facts['offer']))):
                asked_stage = funnel.stage
            if previous_stage != 'completed' and funnel.stage == 'completed':
                store.append_event(sid, 'demo_application_confirmed', offset)
            history.append({'role': 'assistant', 'content': answer})
            rid = uuid4().hex
            store.append_event(sid,'reply_generated',offset,answer)
            await ws.send_json({'type':'reply','text':answer,'reply_id':rid,'route':route})
    except WebSocketDisconnect:
        pass
    finally:
        review_recording.revoke(ws, sid)
        journal_receipt = asdict(receipt) if receipt else None
        if journal_receipt:
            journal_receipt['confirmed_terms']['phone'] = funnel.masked_phone
        store.finish_session(sid, 'demo_application' if receipt else 'no_action',
                             receipt=journal_receipt,
                             address=facts.get('address'), coverage_status=facts.get('coverage_status'),
                             offer=facts.get('offer'), phone=funnel.masked_phone if funnel.stage == 'completed' else None,
                             demo_equipment=funnel.router if funnel.stage == 'completed' else None)
