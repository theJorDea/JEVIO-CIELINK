"""Local training review store and API. Run `python -m cielink.review` after calls."""
import argparse
import asyncio
from contextlib import asynccontextmanager, closing, contextmanager
from decimal import Decimal, InvalidOperation
from ipaddress import ip_address
import math
import time
import json
import os
from pathlib import Path
import re
import sqlite3
from stat import S_ISREG
import struct
import wave
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse

from .application_review import detail_phone, verify_application
from .journal_statistics import LINKED_RECEIPT_SQL, journal_statistics, scoped_code
from . import call_analysis, workflow


_SCHEMA = '''
CREATE TABLE IF NOT EXISTS sessions (
 id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'active', outcome TEXT,
 analysis_status TEXT NOT NULL DEFAULT 'pending', receipt TEXT, offer TEXT,
 coverage_status TEXT, findings TEXT NOT NULL DEFAULT '[]', address TEXT);
CREATE TABLE IF NOT EXISTS events (
 id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id),
 type TEXT NOT NULL, offset_ms INTEGER NOT NULL CHECK(offset_ms >= 0), text TEXT);
CREATE INDEX IF NOT EXISTS events_session ON events(session_id,offset_ms);
CREATE TABLE IF NOT EXISTS tracks (
 id INTEGER PRIMARY KEY, session_id TEXT NOT NULL REFERENCES sessions(id), role TEXT NOT NULL,
 path TEXT NOT NULL, start_ms INTEGER NOT NULL CHECK(start_ms >= 0));
'''
_SUMMARY = 'id,status,outcome,analysis_status,number,started_at,phone,connection_type,recording_status,tts_engine'
_PEAK_BINS = 48


def _wave_metadata(path, *, peaks):
    """Bounded PCM preview: inspect up to 1 KiB of complete frames per time bin."""
    try:
        with wave.open(str(path), 'rb') as wav:
            frames, rate = wav.getnframes(), wav.getframerate()
            width, channels = wav.getsampwidth(), wav.getnchannels()
            frame_size = width * channels
            if not frames or not rate or width not in (1, 2, 3, 4) or frame_size > 1024:
                return None, []
            wav.setpos(frames - 1)
            if len(wav.readframes(1)) != frame_size:
                return None, []
            duration = (1000 * frames + rate - 1) // rate
            envelope = []
            if peaks:
                bins = min(_PEAK_BINS, frames)
                scale = 1 << (8 * width - 1)
                for i in range(bins):
                    lo, hi = i * frames // bins, (i + 1) * frames // bins
                    count = min(hi - lo, 1024 // frame_size)
                    wav.setpos(lo + (hi - lo - count) // 2)
                    data = wav.readframes(count)
                    if len(data) != count * frame_size:
                        return None, []
                    if width == 1:
                        peak = max(abs(v - 128) for v in data)
                    else:
                        peak = max(abs(int.from_bytes(data[j:j+width], 'little', signed=True))
                                   for j in range(0, len(data), width))
                    envelope.append(peak / scale)
            return duration, envelope
    except (wave.Error, EOFError, OSError, struct.error, ValueError):
        return None, []


def _recording_root():
    return Path(os.getenv('CIELINK_RECORDINGS_DIR', 'local-data/recordings')).resolve()


def _wav(root, path):
    full = (root / path).resolve()
    if not full.is_relative_to(root) or full.suffix.lower() != '.wav':
        raise ValueError('Expected WAV under the recordings directory')
    return full


def _raw_enabled():
    return os.getenv('CIELINK_ALLOW_RAW_RECORDINGS') == '1'


def _review_path(db=None):
    return Path(db or os.getenv('CIELINK_REVIEW_DB', 'local-data/review.sqlite3'))


class ReviewStore:
    def __init__(self, db=None, *, recover_jobs=True):
        self.db = _review_path(db)
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA + call_analysis.SCHEMA)
            columns = {'sessions': {'address': 'TEXT', 'number': 'INTEGER', 'started_at': 'TEXT',
                                    'phone': 'TEXT', 'connection_type': 'TEXT', 'recording_status': 'TEXT',
                                    'tts_engine': 'TEXT', 'application_review': 'TEXT'},
                       'tracks': {'duration_ms': 'INTEGER', 'preview_key': 'TEXT', 'preview': 'TEXT'},
                       'events': {'route': 'TEXT', 'decision_ms': 'INTEGER'}}
            def existing(table):
                return {r['name'] for r in conn.execute(f'PRAGMA table_info({table})')}
            if any(fields.keys() - existing(table) for table, fields in columns.items()):
                conn.execute('BEGIN IMMEDIATE')
                for table, fields in columns.items():
                    present = existing(table)
                    for name, sql_type in fields.items():
                        if name not in present:
                            conn.execute(f'ALTER TABLE {table} ADD COLUMN {name} {sql_type}')
                conn.execute('UPDATE sessions SET number=rowid WHERE number IS NULL')
                conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS sessions_number ON sessions(number)')
                conn.execute('CREATE INDEX IF NOT EXISTS tracks_session ON tracks(session_id)')
                if conn.execute("SELECT 1 FROM sqlite_master WHERE name='recording_imports'").fetchone():
                    conn.execute('''UPDATE tracks SET duration_ms=(SELECT duration_ms FROM recording_imports
                                    WHERE track_id=tracks.id) WHERE duration_ms IS NULL''')

        if recover_jobs:
            call_analysis.recover(self)

    @contextmanager
    def _connect(self):
        with closing(sqlite3.connect(self.db, timeout=10)) as conn, conn:
            conn.row_factory = sqlite3.Row
            conn.execute('PRAGMA foreign_keys=ON')
            yield conn

    def start_session(self, session_id=None, *, phone=None, connection_type=None):
        sid = uuid4().hex if session_id is None else session_id
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', sid):
            raise ValueError('Invalid session id')
        with self._connect() as c:
            c.execute('''INSERT INTO sessions(id, number, started_at, phone, connection_type)
                         SELECT ?, COALESCE(MAX(number),0)+1, strftime('%Y-%m-%dT%H:%M:%fZ','now'), ?, ?
                         FROM sessions''', (sid, phone, connection_type))
            call_analysis.enroll(c, sid)
        return sid

    @contextmanager
    def _active(self, session_id):
        with self._connect() as c:
            c.execute('BEGIN IMMEDIATE')
            if not c.execute("SELECT 1 FROM sessions WHERE id=? AND status='active'", (session_id,)).fetchone():
                raise ValueError('Session is absent or finished')
            yield c

    def append_event(self, session_id, type, offset_ms, text=None, *, route=None, decision_ms=None):
        with self._active(session_id) as c:
            c.execute('INSERT INTO events(session_id,type,offset_ms,text,route,decision_ms) VALUES (?,?,?,?,?,?)',
                      (session_id, type, offset_ms, text, route, decision_ms))

    def add_track(self, session_id, role, path, start_ms=0):
        root = _recording_root()
        full = _wav(root, path)
        duration, _ = _wave_metadata(full, peaks=False) if full.is_file() else (None, [])
        with self._active(session_id) as c:
            c.execute('INSERT INTO tracks(session_id,role,path,start_ms,duration_ms) VALUES (?,?,?,?,?)',
                      (session_id, role, str(full.relative_to(root)), start_ms, duration))

    def set_voice_profile(self, session_id, engine):
        with self._active(session_id) as c:
            c.execute('UPDATE sessions SET tts_engine=? WHERE id=?', (engine, session_id))

    def add_recording(self, session_id, tracks, status):
        root = _recording_root()
        entries = []
        for role, path, offset in tracks:
            full = _wav(root, path)
            duration, _ = _wave_metadata(full, peaks=False)
            if duration is None:
                raise ValueError('Invalid recording')
            entries.append((session_id, role, str(full.relative_to(root)), offset, duration))
        with self._active(session_id) as c:
            c.executemany('INSERT INTO tracks(session_id,role,path,start_ms,duration_ms) VALUES (?,?,?,?,?)', entries)
            c.execute('UPDATE sessions SET recording_status=? WHERE id=?', (status, session_id))

    def finish_session(self, session_id, outcome, *, receipt=None, offer=None, coverage_status=None,
                       address=None, phone=None, demo_equipment=None, advisor_events=()):
        with self._active(session_id) as c:
            c.execute("UPDATE sessions SET status='finished',outcome=?,receipt=?,offer=?,coverage_status=?,address=?,phone=COALESCE(?,phone) WHERE id=?",
                      (outcome, json.dumps(receipt), json.dumps(offer), coverage_status, address, phone, session_id))
            if outcome in {'order', 'demo_application'}:
                snapshot = dict(c.execute('SELECT outcome,address,phone,connection_type FROM sessions WHERE id=?',
                                          (session_id,)).fetchone(), receipt=receipt, offer=offer)
                check = verify_application(snapshot, [dict(event) for event in self._events(c, session_id)],
                                           demo_equipment=demo_equipment)
                c.execute('UPDATE sessions SET application_review=? WHERE id=?',
                          (json.dumps(check, ensure_ascii=False), session_id))
            if advisor_events:
                c.executemany("INSERT INTO events(session_id,type,offset_ms,text) VALUES (?,'advisor',?,?)",
                              [(session_id, offset, text) for offset, text in advisor_events])
            queued = call_analysis.enqueue(c, session_id)
        if queued:
            call_analysis.recover(self)

    def _journal(self, c, rows, *, detail=False):
        """Enrich a single snapshot. No per-session queries and no PCM reads on cache hits."""
        sessions = {row['id']: row for row in rows}
        if not rows:
            return
        # Rows need the same timed markers as the player, without loading transcript text.
        query = f"""SELECT s.id, a.status AS ai, a.deadline, {LINKED_RECEIPT_SQL} AS linked,
            (SELECT json_group_array(json_extract(value,'$.code'))
                FROM json_each(CASE WHEN s.analysis_status='complete' AND json_valid(s.findings)
                               THEN s.findings END) WHERE type='object') AS rules,
            (SELECT json_group_array(json_object('severity',coalesce(json_extract(value,'$.severity'),'neutral'),
                    'offset_ms',CASE WHEN json_type(value,'$.offset_ms')='integer' THEN json_extract(value,'$.offset_ms') END))
                FROM json_each(CASE WHEN a.status='complete' AND json_valid(a.findings)
                               THEN a.findings END) WHERE type='object') AS coaching,
            (SELECT json_group_array(json_extract(value,'$.status'))
                FROM json_each(CASE WHEN json_valid(s.application_review) THEN s.application_review END, '$.fields')
                WHERE type='object') AS fields
            FROM sessions s LEFT JOIN call_analysis a ON a.session_id=s.id"""
        for item in c.execute(query + (' WHERE s.id=?' if detail else ''), (rows[0]['id'],) if detail else ()):
            row = sessions[item['id']]
            row['receipt_linked'] = bool(item['linked'])
            row['ai_status'] = call_analysis.effective_status(item['ai'], item['deadline'], row['status'])
            coaching = json.loads(item['coaching'])
            row['timeline_markers'] = [m for m in coaching if isinstance(m['offset_ms'], int) and m['offset_ms'] >= 0
                                       and m['severity'] in call_analysis.SEVERITIES]
            counts = dict(positive=0, warning=0, critical=0)
            for source in ('rules', 'coaching', 'fields'):
                codes = (m['severity'] for m in coaching) if source == 'coaching' else json.loads(item[source])
                for code in codes:
                    code = scoped_code(code, item['linked'])
                    if code in ('price_match', 'receipt_match', 'operation_match', 'match') or (
                            source == 'coaching' and code == 'positive'):
                        counts['positive'] += 1
                    elif code in ('price_unverified', 'operation_unverified', 'receipt_unverified', 'unverified', 'warning'):
                        counts['warning'] += 1
                    elif code in ('price_mismatch', 'receipt_mismatch', 'operation_mismatch', 'mismatch', 'critical'):
                        counts['critical'] += 1
            row['quality_counts'] = counts
        for row in rows:
            row.update(has_audio=False, peaks=[])
        tracks = c.execute('SELECT * FROM tracks ' + ('WHERE session_id=? ' if detail else '') +
                           'ORDER BY session_id,start_ms,id', (rows[0]['id'],) if detail else ())
        root = _recording_root() if _raw_enabled() else None
        envelopes, updates = {}, []
        for t in tracks:
            sid, start = t['session_id'], t['start_ms']
            row = sessions[sid]
            duration, envelope, visible = t['duration_ms'], [], False
            if root is not None:
                try:
                    path = _wav(root, t['path'])
                    stat = path.stat()
                    if S_ISREG(stat.st_mode):
                        visible = True
                        key = json.dumps([str(path), stat.st_mtime_ns, stat.st_size])
                        if key == t['preview_key']:
                            envelope = json.loads(t['preview'])
                        else:
                            duration, envelope = _wave_metadata(path, peaks=True)
                            updates.append((duration, key, json.dumps(envelope), t['id']))
                except (ValueError, OSError, RuntimeError):
                    pass  # A moved file or an escaping symlink is not accessible.
            if duration is not None:
                row['duration_ms'] = max(row['duration_ms'] or 0, start + duration)
            if envelope:
                row['has_audio'] = True
                envelopes.setdefault(sid, []).append((start, duration, envelope))
            if detail:
                row['tracks'].append(dict(role=t['role'], start_ms=start, duration_ms=duration,
                                          visible=visible, url=f"/api/sessions/{sid}/tracks/{t['id']}" if visible else None))
        for sid, pieces in envelopes.items():
            row = sessions[sid]
            length = row['duration_ms']
            peaks = [0.] * _PEAK_BINS
            for start, duration, envelope in pieces:
                n = len(envelope)
                for i, peak in enumerate(envelope):
                    lo = (start*n + i*duration) * _PEAK_BINS // (length*n)
                    hi = ((start*n + (i+1)*duration) * _PEAK_BINS - 1) // (length*n)
                    for j in range(lo, hi + 1):
                        peaks[j] = max(peaks[j], peak)
            row['peaks'] = peaks
        if updates:
            # Drop the read snapshot before acquiring a write lock; concurrent polls can refresh safely.
            c.commit()
            c.executemany('UPDATE tracks SET duration_ms=?,preview_key=?,preview=? WHERE id=?', updates)

    def list_sessions(self):
        with self._connect() as c:
            c.execute('BEGIN')
            rows = [dict(r) for r in c.execute(f'''SELECT {_SUMMARY},
                    (SELECT MAX(offset_ms) FROM events WHERE session_id=sessions.id) AS duration_ms
                    FROM sessions ORDER BY number DESC''')]
            self._journal(c, rows)
            return rows

    def detail(self, session_id):
        with self._connect() as c:
            c.execute('BEGIN')
            row = c.execute('SELECT * FROM sessions WHERE id=?', (session_id,)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result['analysis'] = call_analysis.detail(c, session_id, row['status'])
            result['can_analyze'] = row['status'] == 'finished' and call_analysis.can_request(session_id)
            for key in ('receipt', 'offer', 'findings'):
                result[key] = json.loads(result[key]) if result[key] is not None else None
            result['events'] = [
                {k: v for k, v in dict(e).items() if v is not None or k not in ('route', 'decision_ms')}
                for e in self._events(c, session_id, timing=True)
            ]
            snapshot = result['application_review']
            result['application_review'] = (json.loads(snapshot) if snapshot else
                                            verify_application(result, result['events']) if row['status'] == 'finished' else None)
            result['duration_ms'] = result['events'][-1]['offset_ms'] if result['events'] else None
            result['tracks'] = []
            self._journal(c, [result], detail=True)
            result['display_phone'] = detail_phone(result, result['events'], receipt_linked=result['receipt_linked'])
            if not result['receipt_linked']:
                for finding in result['findings'] or []:
                    code = finding.get('code')
                    if (scoped := scoped_code(code, False)) != code:
                        finding['code'] = scoped
                        finding['message'] = 'Для проверки этого утверждения нужна квитанция CRM, связанная с этим звонком и операцией.'
                application = result['application_review']
                if application:
                    application.update(status='review', equipment=None, phone_scope=None)
                    for field in application['fields']:
                        field.update(status=scoped_code(field['status'], False), heard=None)
            result['workflow'] = workflow.build_workflow(
                result, result['events'], result['findings'], result['analysis'])
            return result

    @staticmethod
    def _events(c, sid, *, timing=False):
        fields = 'type,offset_ms,text,route,decision_ms' if timing else 'type,offset_ms,text'
        return c.execute(f'SELECT {fields} FROM events WHERE session_id=? ORDER BY offset_ms,id', (sid,))

    def analyze_next(self):
        # Finished event streams are immutable. Snapshot then release the database
        # before analysis so a slow review cannot delay an active call's writes.
        with self._connect() as c:
            row = c.execute("SELECT id,receipt FROM sessions WHERE status='finished' AND analysis_status='pending' ORDER BY rowid LIMIT 1").fetchone()
            if row is None:
                return None
            sid = row['id']
            events = list(self._events(c, sid))
        try:
            findings = _review(events, json.loads(row['receipt'] or 'null'))
            status = 'complete' if findings else 'missing'
        except (TypeError, ValueError):
            findings, status = [], 'error'
        with self._connect() as c:
            c.execute("UPDATE sessions SET findings=?,analysis_status=? WHERE id=? AND analysis_status='pending'", (json.dumps(findings), status, sid))
            return status

    def track_path(self, sid, track_id):
        with self._connect() as c:
            row = c.execute('SELECT path FROM tracks WHERE session_id=? AND id=?', (sid, track_id)).fetchone()
        if row:
            return _wav(_recording_root(), row['path'])
        return None


_AMOUNT = r'(\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?:[.,]\d{1,2})?|\d+(?:[.,]\d{1,2})?)'
_RUB = r'(?:рублей|рубля|рубль|руб\.?|₽)'
_MONTHLY = rf'(?:ежемесячно\s+{_AMOUNT}\s*{_RUB}|{_AMOUNT}\s*{_RUB}\s+в месяц)'
_TODAY = rf'(?:сегодня внести|при подключении нужно внести)\s+{_AMOUNT}\s*{_RUB}(?: на счёт)?'
_ADVANCE = rf'аванс\s+{_AMOUNT}(?:\s*{_RUB})?'
_FEES = rf'обязательные доплаты\s+(?:—\s+)?{_AMOUNT}(?:\s*{_RUB})?'
_DURATION = r' в течение (\d+) (?:мес\.?|месяц(?:а|ев)?)'


def _number(value):
    try:
        number = Decimal(str(value).replace(',', '.'))
    except InvalidOperation:
        return None
    return number if number.is_finite() and number >= 0 else None


def _comparison(field, spoken, expected, unit='руб.'):
    observed = _number(''.join(spoken.split()))
    message = f'{field}: озвучено {observed} {unit}; '
    if expected is None:
        return 'price_unverified', message + 'проверенное значение не установлено.'
    code = 'price_match' if observed == expected else 'price_mismatch'
    return code, message + f'в предложении {expected} {unit}'


def _audit_prices(clause, offer):
    clause = clause.rstrip('…').rstrip()
    offer = offer if isinstance(offer, dict) else {}
    upfront = re.fullmatch(rf'{_TODAY}(?::\s*{_ADVANCE},\s*{_FEES}|,\s*{_MONTHLY})?', clause)
    advance = _number(offer.get('advance'))
    charges = offer.get('mandatory_charges')
    amounts = [_number(v) for v in charges.values()] if isinstance(charges, dict) else None
    fees = sum(amounts) if amounts is not None and None not in amounts else None
    if upfront:
        total = advance + fees if advance is not None and fees is not None else None
        yield _comparison('Сегодня внести', upfront[1], total)
        if upfront[2]:
            yield _comparison('Аванс', upfront[2], advance)
            yield _comparison('Обязательные доплаты', upfront[3], fees)
        if not (upfront[4] or upfront[5]):
            return
        clause = re.sub(rf'^{_TODAY},\s*', '', clause)
    for pattern, label, expected in ((_ADVANCE, 'Аванс', advance), (_FEES, 'Обязательные доплаты', fees)):
        if match := re.fullmatch(pattern, clause):
            yield _comparison(label, match[1], expected)
            return
    if match := re.fullmatch(rf'из них {_AMOUNT}\s*{_RUB} пойдут на счёт', clause):
        yield _comparison('Аванс', match[1], advance)
        return
    if clause == 'обязательных доплат нет':
        yield _comparison('Обязательные доплаты', '0', fees)
        return

    periods = offer.get('periods')
    periods = periods if isinstance(periods, list) and all(isinstance(p, dict) for p in periods) else []
    clause = clause.removeprefix('далее ')
    promo = re.fullmatch(rf'{_MONTHLY}{_DURATION}(?:;\s*затем {_MONTHLY})?', clause)
    first = periods[0] if periods else {}
    months = _number(first.get('months'))
    has_promo = months is not None and months > 0 and months == months.to_integral_value()
    after_rate = _number(periods[1].get('monthly_price')) if has_promo and len(periods) >= 2 else None
    if promo:
        promo_rate = _number(first.get('monthly_price')) if has_promo else None
        yield _comparison('Цена по акции', promo[1] or promo[2], promo_rate, 'руб./мес.')
        yield _comparison('Срок акции', promo[3], months if has_promo else None, 'мес.')
        if promo[4] or promo[5]:
            yield _comparison('Цена после акции', promo[4] or promo[5], after_rate, 'руб./мес.')
    elif after := re.fullmatch(rf'(?:затем|после акции(?: цена)?) {_MONTHLY}', clause):
        yield _comparison('Цена после акции', after[1] or after[2], after_rate, 'руб./мес.')
    elif regular := re.fullmatch(rf'у этого тарифа нет акции: ежемесячная цена {_AMOUNT}\s*{_RUB}', clause):
        if has_promo:
            yield 'price_mismatch', f'Акция: озвучено «нет акции»; в предложении срок акции {months} мес.'
        rate = _number(first.get('monthly_price')) if len(periods) == 1 and first.get('months') is None else None
        yield _comparison('Ежемесячная цена', regular[1], rate, 'руб./мес.')
    elif monthly := re.fullmatch(_MONTHLY, clause):
        spoken = monthly[1] or monthly[2]
        rates = {_number(p.get('monthly_price')) for p in periods}
        observed = _number(''.join(spoken.split()))
        if len(rates) > 1 and None not in rates and observed not in rates:
            options = ', '.join(map(str, sorted(rates)))
            yield 'price_mismatch', f'Ежемесячная цена: озвучено {observed} руб./мес.; в предложении по периодам: {options} руб./мес.'
        else:
            expected = rates.pop() if len(rates) == 1 else None
            yield _comparison('Ежемесячная цена', spoken, expected, 'руб./мес.')


_OPS = {
    'заявка на подключение оформлена': 'order', 'оформлю заявку на подключение': 'order',
    'запрос на проверку дома отправлен': 'coverage_request', 'отправлю запрос на проверку дома': 'coverage_request',
    'вопрос передан специалисту': 'handoff', 'передам вопрос специалисту': 'handoff',
    'запрос на проверку дома сохранён': 'coverage_request', 'вопрос для специалиста записан': 'handoff',
}


_NUMBERED_PRICE = re.compile(
    r'(?P<option>первый|второй) — (?:(?P<name>[^,!?]+), '
    r'(?:до \d+ мегабит в секунду|\d+ или \d+ мегабит в секунду в зависимости от технологии дома'
    r'|скорость уточнит специалист), )?(?P<prices>\d.+)'
)


def _audit_numbered_price(match, compared):
    option, name, prices = match.group('option', 'name', 'prices')
    quote = None
    if isinstance(compared, list) and len(compared) == 2 and all(isinstance(o, dict) for o in compared):
        first, second = compared
        selected = first if option == 'первый' else second
        if (first.get('offer_id') and second.get('offer_id') and first['offer_id'] != second['offer_id']
                and first.get('house_id') and first['house_id'] == second.get('house_id')
                and first.get('catalog_version') and first['catalog_version'] == second.get('catalog_version')
                and (name is None or name == str(selected.get('name', '')).casefold())):
            quote = selected
    if prices.endswith(' после акции'):
        prices = 'после акции ' + prices.removesuffix(' после акции')
    elif prices.endswith(' без акции'):
        rate = re.fullmatch(_MONTHLY, prices.removesuffix(' без акции'))
        if not rate:
            return
        prices = 'у этого тарифа нет акции: ежемесячная цена ' + (rate[1] or rate[2]) + ' рублей'
    for code, message in _audit_prices(prices.replace(', затем ', '; затем '), quote):
        reason = ' Нет привязанного снимка этого варианта.' if quote is None else ''
        yield code, f'{option.capitalize()} тариф. {message}{reason}'


def _audit_delivery(text, offer, receipt, *, compared=None):
    # Match complete affirmative clauses only: budgets, questions, negations and
    # generated-but-interrupted replies cannot establish a promise.
    clauses = re.split(r'(?<=[.!?])\s+', text.strip().casefold())
    for clause in clauses:
        clause = clause.rstrip('.!')
        if numbered := _NUMBERED_PRICE.fullmatch(clause):
            yield from _audit_numbered_price(numbered, compared)
        else:
            yield from _audit_prices(clause, offer)
        operation = _OPS.get(clause)
        if operation:
            actual = receipt.get('operation_type') if isinstance(receipt, dict) else None
            if actual not in _OPS.values() or not receipt.get('receipt_id'):
                yield 'operation_unverified', f'Озвучена операция {operation}; нет проверяемой квитанции.'
            elif actual != operation:
                yield 'operation_mismatch', f'Озвучена операция {operation}; в квитанции: {actual}.'
            else:
                yield 'operation_match', f'Квитанция подтверждает озвученную операцию {actual}.'
    saved = re.fullmatch(r'(?:сохранено|операция уже сохранена)\. номер ([\w-]+)\.?', text.strip(), flags=re.I)
    if not saved and clauses and clauses[0].rstrip('.!') in _OPS:
        saved = re.fullmatch(r'номер (?:заявки|обращения) ([\w-]+)\.', clauses[1]) if len(clauses) > 1 else None
    if saved:
        # Historical snapshots actually used the UUID as the spoken number.
        actual_id = receipt.get('spoken_reference', receipt.get('receipt_id')) if isinstance(receipt, dict) else None
        if not actual_id or not receipt.get('receipt_id'):
            yield 'operation_unverified', 'Сообщено о сохранении, но подтверждающая квитанция отсутствует.'
        elif saved[1] != str(actual_id):
            yield 'receipt_mismatch', f'Озвучен номер {saved[1]}; номер квитанции: {actual_id}.'
        else:
            yield 'receipt_match', 'Озвученный номер совпадает с номером квитанции.'


def _review(events, receipt):
    findings = []
    bound = None
    playback_start = None
    for event in events:
        kind, offset, text = event
        if kind == 'playback_started':
            playback_start = offset
        elif kind in ('final', 'reply_generated', 'playback_interrupted', 'text_displayed'):
            playback_start = None
        if kind in ('offer_verified', 'tariffs_compared'):
            bound = (offset, kind, json.loads(text))
            continue
        if kind in ('playback_ended', 'text_displayed') and text:
            offer = bound[2] if bound and bound[:2] == (offset, 'offer_verified') else None
            compared = bound[2] if bound and bound[:2] == (offset, 'tariffs_compared') else None
            for code, message in _audit_delivery(text, offer, receipt, compared=compared):
                start = playback_start if code.startswith('price_') and playback_start is not None else offset
                findings.append(dict(start_ms=start, end_ms=offset, code=code, message=message))
        if kind == 'playback_ended':
            playback_start = None
        bound = None
        if kind == 'playback_interrupted':
            message = 'Воспроизведение ответа прервано; полная доставка не подтверждена.'
        elif kind == 'final' and text:
            if not isinstance(text, str):
                raise ValueError('Invalid final transcript')
            if not text.strip():
                continue
            message = 'Зафиксирована финальная реплика абонента: ' + text[:180]
        else:
            continue
        findings.append({'start_ms': offset, 'end_ms': offset, 'message': message})
    return findings


def _loopback(host):
    if host == 'localhost':
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def _local(request: Request, response: Response):
    if (os.getenv('CIELINK_MODE', 'training') != 'training' or not request.client
            or not _loopback(request.client.host) or not _loopback(request.url.hostname)):
        raise HTTPException(403, 'Local training access only')
    response.headers['Cache-Control'] = 'no-store'


@asynccontextmanager
async def _recover_analysis(_app):
    if os.getenv('CIELINK_CALL_ANALYSIS') == '1':
        ReviewStore()  # Resume only explicitly enrolled outbox entries on server startup.
    yield


router = APIRouter(prefix='/api/sessions', dependencies=[Depends(_local)], lifespan=_recover_analysis)


@router.get('')
def sessions():
    return ReviewStore().list_sessions()


@router.get('/statistics/summary')
def statistics_summary():
    return journal_statistics(_review_path())


@router.get('/{session_id}')
def session_detail(session_id: str):
    result = ReviewStore().detail(session_id)
    if result is None:
        raise HTTPException(404, 'Session not found')
    receipt = result['receipt']
    if isinstance(receipt, dict) and not result['receipt_linked']:
        terms = receipt.get('confirmed_terms')
        if isinstance(terms, dict):
            terms.pop('phone', None)
    return result


@router.get('/{session_id}/analysis/stream')
def analysis_stream(session_id: str):
    store = ReviewStore(recover_jobs=False)

    def read():
        with store._connect() as c:
            row = c.execute('SELECT status FROM sessions WHERE id=?', (session_id,)).fetchone()
            return call_analysis.detail(c, session_id, row['status']) if row else None

    initial = read()
    if initial is None:
        raise HTTPException(404, 'Звонок не найден.')

    async def snapshots():
        previous = None
        current = initial
        heartbeat = time.monotonic()
        while current is not None:
            if current != previous:
                yield 'event: snapshot\ndata: ' + json.dumps(current, ensure_ascii=False) + '\n\n'
                previous = current
                heartbeat = time.monotonic()
            elif time.monotonic() - heartbeat >= 12:
                yield ': keep-alive\n\n'
                heartbeat = time.monotonic()
            if current['status'] not in ('queued', 'running'):
                return
            await asyncio.sleep(.18)
            current = await asyncio.to_thread(read)

    return StreamingResponse(snapshots(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-store', 'X-Accel-Buffering': 'no'})


@router.post('/{session_id}/analysis', status_code=202)
def analyze_session(session_id: str, request: Request):
    origin = request.headers.get('origin')
    if origin:
        # Vite and the API can listen on different local ports.
        try:
            url = urlsplit(origin)
            allowed = (url.scheme in {'http', 'https'} and _loopback(url.hostname or '')
                       and url.username is None and not (url.path or url.query or url.fragment))
        except ValueError:
            allowed = False
        if not allowed:
            raise HTTPException(403, 'Запрос разрешён только из локального журнала.')
    if request.headers.get('content-type', '').partition(';')[0].strip() != 'application/json':
        raise HTTPException(415, 'Для запуска анализа нужен запрос JSON.')
    store = ReviewStore()
    with store._connect() as connection:
        status = call_analysis.request(connection, session_id)
    if status == 'unavailable':
        raise HTTPException(503, 'Для ИИ-разбора включите CIELINK_CALL_ANALYSIS и подключите ключ Polza AI.')
    if status == 'not_found':
        raise HTTPException(404, 'Звонок не найден.')
    if status == 'active':
        raise HTTPException(409, 'Разбор доступен после завершения звонка.')
    if status == 'queued':
        call_analysis.recover(store)
    return {'status': status}


@router.get('/{session_id}/tracks/{track_id}')
def recording(session_id: str, track_id: int):
    if not _raw_enabled():
        raise HTTPException(403, 'Raw recording access disabled')
    try:
        path = ReviewStore().track_path(session_id, track_id)
    except (OSError, ValueError, RuntimeError):
        path = None
    if path is None or not path.is_file():
        raise HTTPException(404, 'Recording missing')
    return FileResponse(path, media_type='audio/wav', headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


def main(argv=None):
    parser = argparse.ArgumentParser(description='Drain pending finished calls using only local event evidence.')
    parser.add_argument('--db', help='SQLite review database (default: CIELINK_REVIEW_DB)')
    parser.add_argument('--watch', action='store_true', help='Keep polling for newly finished calls')
    parser.add_argument('--interval', type=float, default=2, help='Idle polling interval in seconds (default: 2)')
    args = parser.parse_args(argv)
    if not math.isfinite(args.interval) or args.interval <= 0:
        parser.error('--interval must be finite and positive')
    store = ReviewStore(args.db)
    failed = False
    try:
        while True:
            while (status := store.analyze_next()) is not None:
                failed |= status == 'error'
            if not args.watch:
                break
            time.sleep(args.interval)
    except KeyboardInterrupt:
        pass
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
