"""Independently inspect the saved duplex PCM and CRM snapshots of acoustic runs."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import statistics

from demo_audio_cases import EXPECTED
from demo_audio import BASE, SOURCE, cached_asr_model, run_tag

RATE = 16000
FRAME = 320
NAMES = {'family': 'Семейный тариф и цена после акции', 'move': 'Переезд и проверка нового корпуса',
         'correction': 'Исправление адреса и вопрос о пинге'}
NUM = 'ноль один два три четыре пять шесть семь восемь девять десять одиннадцать двенадцать тринадцать четырнадцать пятнадцать шестнадцать семнадцать восемнадцать девятнадцать двадцать'.split()
decoder = None


def read_receipt(samples):
    global decoder
    import numpy as np
    import torch
    torch.set_num_threads(3)
    if decoder is None:
        decoder = cached_asr_model('v4_rnnt', device='cpu')
    with torch.inference_mode():
        signal = np.pad(samples, (int(.15*RATE), int(.25*RATE)))
        encoded, lens = decoder(torch.from_numpy(signal[None]), torch.tensor([len(signal)]))
        return decoder.decode(encoded, lens)['e2e'][0]


def frame_level(x):
    import numpy as np
    frames = x[:len(x)//FRAME*FRAME].reshape(-1, FRAME)
    return np.sqrt(np.mean(frames**2, axis=1))


def grade(root, trace, receipt_asr):
    import numpy as np
    import soundfile as sf
    data = json.loads(trace.read_text(encoding='utf-8'))
    name, sid = data['scenario'], data['sid']
    errors = []
    def check(condition, error):
        if not condition:
            errors.append(error)
    with sqlite3.connect(f'file:{root / "crm.db"}?mode=ro', uri=True) as db:
        rows = db.execute('SELECT operation_type,spoken_reference,confirmed_terms FROM crm_operations WHERE session_id=?',(sid,)).fetchall()
    with sqlite3.connect(f'file:{root / "review.db"}?mode=ro', uri=True) as db:
        db.row_factory=sqlite3.Row
        card = dict(db.execute('SELECT * FROM sessions WHERE id=?',(sid,)).fetchone())
        trackinfo = {x['role']: dict(x) for x in db.execute('SELECT * FROM tracks WHERE session_id=?',(sid,))}
    actual_kind, ref, terms = rows[0] if rows else ('none',None,'{}')
    terms = json.loads(terms)
    kind, address, offer = EXPECTED[name]
    check(not data['fault'], 'Акустический клиент не завершил сценарий')
    check(len(rows) == 1 and actual_kind == kind,'В CRM должно быть ровно одно согласованное действие нужного типа')
    check((terms.get('address') or {}).get('house_id') == address,'В CRM не тот адрес')
    check((terms.get('offer') or {}).get('offer_id') == offer,'В CRM не тот тариф')
    if kind == 'order':
        check((terms.get('phone') or '').lstrip('+') in ('89001234567','79001234567'), 'В CRM не тот телефон')
    check(card['status']=='finished' and card['outcome']==kind, 'Карточка звонка не соответствует ожиданиям')
    check(card['tts_engine'] in ('eleven-' + ('v4-turbo' if data['operator']=='turbo' else 'flash-v2.5'),),
          'Неверная метка модели в журнале')
    check(set(trackinfo)=={'user','assistant'},'Нет обеих дорожек')
    paths={k:root/'recordings'/v['path'] for k,v in trackinfo.items()}
    user, user_rate=sf.read(paths['user'],dtype='float32')
    agent, agent_rate=sf.read(paths['assistant'],dtype='float32')
    check(user_rate == agent_rate == RATE and len(user) == len(agent),'Дорожки разных форматов')
    check(user.ndim==agent.ndim==1 and np.max(abs(user))>.02 and np.max(abs(agent))>.02,'Дорожки пусты')
    notes=data['notes']
    turns=data['turns']
    check(len(notes)==len(turns),'Расхождение количества реплик')
    rms_user=frame_level(user)
    rms_agent=frame_level(agent)
    latency, stop, overlap, cue_timing = [], None, None, None
    for i, note in enumerate(notes):
        # This span ends where the next independently generated caller clip starts.
        lo = note['frame']//FRAME
        hi = notes[i+1]['frame']//FRAME if i+1<len(notes) else len(rms_agent)
        voiced=np.flatnonzero(rms_user[lo:hi] >= .012)
        if not len(voiced):
            continue
        last=lo+voiced[-1]
        sounded=np.flatnonzero(rms_agent[last+1:hi] >= .001)
        if len(sounded):
            latency.append(int(sounded[0])*20)
            if i < len(turns) and ('пинг' in turns[i]['asr'].casefold() or 'пинг' in turns[i]['reply'].casefold()):
                tr=turns[i]
                marker=next((e for e in data['events'] if e['type']=='playback_started' and e.get('reply_id')==tr['reply_id']),None)
                if marker:
                    # Delivery event is observed on the next 20ms callback. Use the local
                    # waveform at the event to find the first above-threshold substantive sample block.
                    anchor=max(last+1,marker['frame']//FRAME-2)
                    after_marker=np.flatnonzero(rms_agent[anchor:hi] >= .001)
                    if len(after_marker):
                        utter_end_ms=(int(last)+1)*20
                        cue_timing=dict(customer_end_ms=utter_end_ms,first_output_ms=(int(last)+1+int(sounded[0]))*20,
                            answer_start_ms=(int(anchor)+int(after_marker[0]))*20)
                        cue_timing['to_first_output_ms']=cue_timing['first_output_ms']-utter_end_ms
                        cue_timing['to_substantive_answer_ms']=cue_timing['answer_start_ms']-utter_end_ms
                        used_cue = '[Ожидание]' in trace.with_name('console.log').read_text(encoding='utf-8')
                        model = 'eleven_v4_turbo' if data['operator']=='turbo' else 'eleven_flash_v2_5'
                        cue_file = SOURCE/'voice-client/src/cielink_asr/audio'/f'{model}-sarah-wait.wav'
                        if used_cue and not cue_file.is_file():
                            check(False, 'В записи есть подсказка, для её проверки требуется локальный исходный WAV')
                        if used_cue and cue_file.is_file():
                            from scipy.signal import correlate
                            from cielink_asr.echo import _resample
                            templ,rate=sf.read(cue_file,dtype='float32')
                            templ=_resample(templ,rate,RATE)
                            window=agent[(last+1)*FRAME:hi*FRAME]
                            lag=int(np.argmax(correlate(window,templ,mode='valid',method='fft')))
                            heard=window[lag:lag+len(templ)]
                            gain=float(np.dot(heard,templ)/np.dot(templ,templ))
                            likeness=float(np.dot(heard,templ)/(np.linalg.norm(heard)*np.linalg.norm(templ)))
                            cue_timing['cue_waveform_similarity']=round(likeness,5)
                            check(likeness>.9,'Записанная подсказка не совпала с локальной озвучкой')
                            if likeness>.9:
                                actual=window.copy()
                                actual[lag:lag+len(templ)]-=gain*templ
                                relative=max(0,anchor-last-1)
                                remaining=np.flatnonzero(frame_level(actual)[relative:]>=.001)
                                if len(remaining):
                                    cue_timing['to_substantive_answer_ms']=int(relative+remaining[0])*20
                                    cue_timing['answer_start_ms']=utter_end_ms+cue_timing['to_substantive_answer_ms']
        if note['interrupt_requested']:
            interrupt_ev=next((e for e in data['events'] if e['type']=='playback_interrupted' and e['frame']>=note['frame']),None)
            active=rms_user[lo:hi]>=.012
            four=np.flatnonzero(np.convolve(active.astype('int32'),np.ones(4,dtype='int32'),mode='valid')==4)
            if interrupt_ev and len(four):
                onset=lo+int(four[0]); bound=min(len(rms_agent),interrupt_ev['frame']//FRAME+3)
                sounds=np.flatnonzero(rms_agent[onset:bound] >= .001)
                stop=0 if not len(sounds) else (1+int(sounds[-1]))*20
                overlap=int(np.count_nonzero((rms_user[onset:bound]>=.012)&(rms_agent[onset:bound]>=.001)))*20
                check(bool(np.any(rms_agent[max(0,onset-15):onset] >= .001)),
                      'Агент не говорил перед перебиванием')
                check(not np.any(rms_agent[bound:bound+10] >= .001),'После перебивания продолжал звучать старый ответ')
    if name=='move':
        check(stop is not None and len([e for e in data['events'] if e['type']=='playback_interrupted'])==1,
              'Реальная остановка PCM при перебивании не подтверждена')
        rep=turns[2]['reply'].casefold() if len(turns)>2 else ''
        check('корпус 2' in rep and 'провер' in rep, 'Клиенту не повторили новый адрес перед проверкой')
    if name=='family':
        rep=turns[1]['reply'] if len(turns)>1 else ''
        check('1450' in rep and '1700' in rep,'Ответ про плату после акции неполный')
        opening=turns[0]['reply'] if turns else ''
        check('950' in opening and '1450' in opening,'Начальная цена и условия акции не представлены')
    if name=='correction':
        rep=next((t['reply'].casefold() for t in turns if re.search(r'пинг|ping',t['asr'],re.I)),'')
        check('задерж' in rep or 'отклик' in rep or 'миллисекунд' in rep or ('врем' in rep and 'обратно' in rep),
              'Вопрос про пинг остался без ответа')
        check('скорост' in rep or 'данн' in rep,'Скорость осталась без объяснения')

    receipt_audio=''
    receipt_text=next((t for t in turns if ref is not None and re.search(
        rf'номер (?:заявки|обращения)\s+{ref}\b',t['reply'],re.I)),None)
    starts=ends=[]
    if receipt_text:
        index=turns.index(receipt_text)
        consent=receipt_text['asr'].casefold()
        last_turn=turns[index-1] if index else {}
        last_reply=last_turn.get('reply','').casefold()
        last_played=any(e.get('reply_id')==last_turn.get('reply_id') and e['type']=='playback_ended' for e in data['events'])
        if kind=='coverage_request':
            check(('да' in consent or 'соглас' in consent) and 'проверк' in consent and
                  'проверк' in last_reply and last_played,'В журнале нет озвученного предложения и согласия на проверку')
        else:
            check(re.search(r'4\D+5\D+6\D+7',last_reply) and
                  ('верн' in consent or 'правил' in consent or 'да' in consent) and last_played,
                  'Сохранённая заявка не имеет озвученной сверки телефона и ответа клиента')
        if all('crm_rows' in t for t in turns):
            check(all(t['crm_rows']==(i>=index) for i,t in enumerate(turns)),'Запись CRM появилась до согласия или задублировалась')
        marks=[e for e in data['events'] if e.get('reply_id')==receipt_text['reply_id']]
        starts=[e['frame'] for e in marks if e['type']=='playback_started']
        ends=[e['frame'] for e in marks if e['type']=='playback_ended']
    check(bool(starts and ends and ends[-1]>starts[0]),'Номер обращения не был полностью озвучен')
    if receipt_asr and starts and ends:
        cut=agent[max(0,starts[0]-3*FRAME):min(len(agent),ends[-1]+2*FRAME)]
        receipt_audio=read_receipt(cut)
        options=[str(ref)]
        if isinstance(ref,int) and 0<=ref<len(NUM):
            options.append(NUM[ref])
        found=re.search(r'(?:номер|номера)\s+(?:ваш\w*\s+)?(?:заявки|обращения)\s*[:№\-–—,]?\s*('+'|'.join(options)+r')\b',receipt_audio,re.I)
        check(found is not None,'Номер на аудиодорожке не совпал с CRM при повторном распознавании')
    content_audio=''
    key_index={'family':1,'move':2,'correction':3}[name]
    if receipt_asr and not errors and key_index<len(turns):
        key_turn=turns[key_index]
        marks=[e for e in data['events'] if e.get('reply_id')==key_turn['reply_id']]
        a=next((e['frame'] for e in marks if e['type']=='playback_started'),0)
        b=next((e['frame'] for e in marks if e['type']=='playback_ended'),0)
        if a and b>a:
            content_audio=read_receipt(agent[max(0,a-2*FRAME):min(len(agent),b+FRAME)])
        heard=content_audio.casefold().replace('ё','е')
        compact=re.sub(r'\s+(?=\d)','',heard)
        if name=='family':
            ok=('1450' in compact or 'четыреста пятьдесят' in heard) and ('1700' in compact or 'семьсот' in heard)
        elif name=='move':
            ok=('18' in heard or 'восемнадцать' in heard) and bool(re.search(r'корпус\w*\W+(?:2|два|втор)',heard))
        else:
            ok=('обратно' in heard or 'задерж' in heard) and ('данн' in heard or 'скорость' in heard)
        check(ok,'Повторное распознавание важной реплики на звуковой дорожке требует проверки')
    logfile=trace.with_name('console.log').read_text(encoding='utf-8')
    failure_type=None
    if errors:
        if 'quota_exceeded' in logfile or '401 Unauthorized' in logfile:
            failure_type='ElevenLabs остановил синтез'
        elif 'handshake operation timed out' in logfile:
            failure_type='Истекло время TLS-соединения с ElevenLabs'
        elif '429 Too Many Requests' in logfile:
            failure_type='ElevenLabs ограничил одновременные запросы'
        else:
            failure_type='Диалог не прошёл проверку'
    return dict(scenario=name,title=NAMES[name],tag=root.name,operator=data['operator'],caller=data['caller'],sid=sid,
                silence_ms=data.get('silence_ms',1200),rebufferings=logfile.count('Буфер опустел'),
                errors=errors,failure_type=failure_type,transport=data.get('transport','live'),content_audio=content_audio,
                seconds=round(len(user)/RATE,2),operation=actual_kind,ref=ref,phone=terms.get('phone'),
                house=(terms.get('address') or {}).get('house_id'),offer=(terms.get('offer') or {}).get('offer_id'),
                receipt_audio=receipt_audio,pcm_latency_ms=latency,interruption_ms=stop,overlap_ms=overlap,
                cue_timing=cue_timing,notes=notes,
                pcm_sha256={k:hashlib.sha256(a.astype('<f4').tobytes()).hexdigest() for k,a in [('user',user),('assistant',agent)]},
                tracks={k:str(v) for k,v in paths.items()},turns=turns)


def export(results, dest):
    import numpy as np
    import soundfile as sf
    dest.mkdir(parents=True,exist_ok=True)
    report=['# Разговоры с голосовым помощником SkyNet','',
            'Клиент George звучит слегка левее, оператор Sarah — слегка правее. Оба голоса слышны в каждом наушнике и при монофоническом воспроизведении. Речь клиента прошла через потоковый GigaAM, консультационный WebSocket и учебную CRM. Каждый WAV содержит реально проигранный поток с паузами между собеседниками.','',
            '| Разговор | Озвучка оператора | Озвучка клиента | Порог паузы | Успешных прогонов | До первого звука, медиана |',
            '|---|---|---|---:|---:|---:|']
    latest={}
    live=[d for d in results if d['transport']=='live']
    offline=[d for d in results if d['transport']=='cached']
    for d in live:
        latest[d['scenario'],d['operator'],d['silence_ms']]=d
    show=lambda m: 'v4 Turbo' if m=='turbo' else 'Flash v2.5'
    for d in latest.values():
        group=[r for r in live if r['scenario']==d['scenario'] and r['operator']==d['operator'] and r['silence_ms']==d['silence_ms']]
        timings=[t for r in group for t in r['pcm_latency_ms']]
        ms=round(statistics.median(timings)) if timings else None
        verdict=f"{sum(not r['errors'] and bool(r['receipt_audio']) for r in group)} из {len(group)}"
        report.append(f"| {d['title']} | {show(d['operator'])} | {show(d['caller'])} | {d['silence_ms']} мс | {verdict} | {ms if ms is not None else '—'} мс |")
    report += ['', 'Время отсчитано по сохранённым PCM-дорожкам от последнего голосового кадра клиента до первого слышимого кадра оператора. Шаг измерения — 20 мс. Использован виртуальный аудиокабель на одном компьютере. В каждой серии звонков учебная CRM заново выдаёт номера с единицы.']
    if any(r['errors'] for r in live):
        report+=['','Прерванные прогоны:']
        for r in live:
            if r['errors']:
                report.append(f"- {r['title']}, {show(r['operator'])}, порог {r['silence_ms']} мс. {r['failure_type']}.")
    if offline:
        report+=['','Дополнительная проверка использовала полностью проигранные ранее фразы ElevenLabs с совпадающими голосом, моделью и текстом. GigaAM, отсечение пауз, WebSocket и учебная CRM отработали заново. Время сетевого синтеза в этой проверке не измерялось.']
        for r in offline:
            status='прошла' if not r['errors'] else 'не прошла'
            report.append(f"- {r['title']}, {show(r['operator'])}, порог {r['silence_ms']} мс. Проверка {status}.")
    for i, name in enumerate(NAMES,1):
        matches=[d for d in live if d['scenario']==name and not d['errors'] and d['receipt_audio']]
        if not matches:
            continue
        preferred=[d for d in matches if d['operator']=='turbo'] or matches
        if name=='correction':
            preferred=[d for d in preferred if (d['cue_timing'] or {}).get('cue_waveform_similarity',0)>.9] or preferred
        if name=='move':
            selected=min(matches,key=lambda d:(d['interruption_ms'],d['rebufferings'],statistics.median(d['pcm_latency_ms'])))
        else:
            selected=min(preferred,key=lambda d:(d['rebufferings'],statistics.median(d['pcm_latency_ms'])))
        parts=[sf.read(selected['tracks'][key],dtype='float32')[0] for key in ('user','assistant')]
        filename=f'{i:02}-{name}.wav'
        balanced=[]
        for a in parts:
            energy=frame_level(a)
            typical=np.median(energy[energy>=.012])
            balanced.append(a*np.clip(.14/max(typical,.001),.6,3))
        caller,operator=balanced
        master=np.column_stack((.65*caller+.35*operator,.35*caller+.65*operator))
        master*=min(.94/max(.001,float(np.max(np.abs(master)))),2.)
        sf.write(dest / filename, master, RATE, subtype='PCM_16')
        selected['exported']=True
        op='Запрос на техническую проверку' if selected['operation']=='coverage_request' else 'Учебная заявка на подключение'
        report.extend(['',f"## {i}. {NAMES[name]}",'',f"[Прослушать запись]({filename})",'',
                       f"{op} № {selected['ref']}. Длительность {selected['seconds']:.1f} с. Роли — {show(selected['caller'])} у клиента и {show(selected['operator'])} у оператора. Независимое повторное распознавание финальной реплики подтвердило номер в CRM."])
        if selected['interruption_ms'] is not None:
            report.append(f"При поправке клиента голос оператора остановился через {selected['interruption_ms']} мс.")
        if selected['cue_timing']:
            c=selected['cue_timing']
            report.append(f"После вопроса про пинг первый слышимый звук начался через {c['to_first_output_ms']} мс, содержательный ответ — через {c['to_substantive_answer_ms']} мс.")
        report.extend(['','Независимая расшифровка ключевой фразы оператора из звуковой дорожки.', '',
                       f"> {selected['content_audio']}"])
        report+=['','| Время | Клиент в распознавании GigaAM | Ответ консультации |',
                 '|---|---|---|']
        for note,turn in zip(selected['notes'],selected['turns']):
            sec=note['frame']/RATE
            t=f'{int(sec//60):02}:{int(sec%60):02}'
            reply=turn['reply'].replace('|','/')
            if name=='move' and note['turn']==0:
                reply+=' *(озвучивание этой реплики прервал клиент)*'
            spoken=turn['asr'].replace('|','/')
            report.append(f'| {t} | {spoken} | {reply} |')
    (dest/'Диалоги и замеры.md').write_text('\n'.join(report)+'\n',encoding='utf-8')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('tags',nargs='+',type=run_tag,help='run names in local-data/voice-demo')
    parser.add_argument('--receipt-asr',action='store_true',help='decode receipt and key replies with local GigaAM')
    parser.add_argument('--export',type=run_tag,metavar='DIRECTORY',help='local audio montage and report under local-data/voice-demo (requires --receipt-asr)')
    args=parser.parse_args()
    if args.export and not args.receipt_asr:
        parser.error('--export requires --receipt-asr')
    rows=[]
    for tag in args.tags:
        incomplete=[log.parent.name for log in (BASE/tag).glob('*/console.log') if not log.with_name('trace.json').is_file()]
        if incomplete:
            parser.error(f'{tag}: missing traces for {", ".join(sorted(incomplete))}')
        traces=sorted((BASE/tag).glob('*/trace.json'))
        if not traces:
            parser.error(f'No recorded traces under {BASE/tag}')
        for path in traces:
            g=grade(BASE/tag,path,args.receipt_asr)
            rows.append(g)
            print(g['scenario'],g['operator'],g['operation'],g['ref'],g['interruption_ms'],g['receipt_audio'],g['errors'],flush=True)
    if args.export:
        export(rows,BASE/args.export)
    (BASE/'grades.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
    raise SystemExit(1 if any(row['errors'] for row in rows) else 0)
