"""Summarize stored training-call evidence without starting review jobs or opening CRM."""
from contextlib import closing
import json
from math import ceil
import re
import sqlite3
from statistics import median


_EXAMPLE_PRIORITY = {'order': 3, 'coverage_request': 2, 'handoff': 1}


LINKED_RECEIPT_SQL = """CASE WHEN json_valid(receipt) THEN
    json_type(receipt, '$.receipt_id')='text' AND length(trim(json_extract(receipt, '$.receipt_id'))) > 0
    AND json_extract(receipt, '$.session_id')=id
    AND json_extract(receipt, '$.operation_type')=CASE outcome WHEN 'demo_application' THEN 'order' ELSE outcome END
    AND outcome IN ('order','demo_application','coverage_request','handoff') END"""


def scoped_code(code, linked):
    """Receipt comparisons only establish a verdict for the operation of this call."""
    if not linked:
        if code in ('match', 'mismatch'):
            return 'unverified'
        if code in ('receipt_match', 'receipt_mismatch'):
            return 'receipt_unverified'
        if code in ('operation_match', 'operation_mismatch'):
            return 'operation_unverified'
    return code


def _empty():
    return {
        'calls': dict(total=0, finished=0, active=0, unknown_status=0),
        'outcomes': dict.fromkeys(('order', 'coverage_request', 'handoff', 'no_action', 'disconnected',
                                  'engine_failure', 'unverified', 'other'), 0),
        'latency': dict(p50_ms=None, p95_ms=None, measured_turns=0, measured_calls=0),
        'prices': dict(match=0, mismatch=0, unverified=0, measured_calls=0),
        'applications': dict(eligible_calls=0, reviewed_calls=0, checked_calls=0, needs_review_calls=0,
                             missing_calls=0, fields=dict(match=0, mismatch=0, unverified=0, missing=0)),
        'example': None,
    }


def _application(totals, raw, linked):
    totals['eligible_calls'] += 1
    try:
        snapshot = json.loads(raw) if raw else None
    except (ValueError, TypeError):
        snapshot = None
    fields = snapshot.get('fields') if isinstance(snapshot, dict) else None
    if not isinstance(fields, list) or not fields or snapshot.get('status') not in ('checked', 'review'):
        totals['missing_calls'] += 1
        totals['fields']['missing'] += 2
        return
    totals['reviewed_calls'] += 1
    all_match = snapshot['status'] == 'checked'
    for name in ('address', 'phone'):
        entries = [f.get('status') for f in fields if isinstance(f, dict) and f.get('field') == name]
        status = entries[0] if len(entries) == 1 and entries[0] in ('match', 'mismatch', 'unverified') else 'missing'
        status = scoped_code(status, linked)
        totals['fields'][status] += 1
        all_match = all_match and status == 'match'
    totals['checked_calls' if all_match else 'needs_review_calls'] += 1


def _latency(conn):
    values, measured = [], set()
    for sid, raw in conn.execute("""
        SELECT e.session_id, e.text FROM events e JOIN sessions s ON s.id=e.session_id
        WHERE s.status='finished' AND e.type='turn_latency'
    """):
        # Match the on-wire measurement and the per-call timeline's bounds.
        if isinstance(raw, str) and re.fullmatch(r'[0-9]{1,6}', raw) and int(raw) <= 120_000:
            values.append(int(raw))
            measured.add(sid)
    values.sort()
    return dict(p50_ms=ceil(median(values)) if values else None,
                p95_ms=values[ceil(.95 * len(values)) - 1] if values else None,
                measured_turns=len(values), measured_calls=len(measured))


def _prices(conn, totals):
    # Keep transcript-bearing finding messages in SQLite. Only explicit result codes count.
    seen = set()
    for sid, code in conn.execute("""
        SELECT s.id, CASE WHEN f.type='object' THEN json_extract(f.value, '$.code') END AS result_code
        FROM sessions s, json_each(CASE WHEN json_valid(s.findings) THEN
            CASE WHEN json_type(s.findings)='array' THEN s.findings END END) f
        WHERE s.status='finished' AND s.analysis_status='complete'
          AND result_code IN ('price_match', 'price_mismatch', 'price_unverified')
    """):
        totals[code.removeprefix('price_')] += 1
        seen.add(sid)
    totals['measured_calls'] = len(seen)


def journal_statistics(path):
    totals = _empty()
    if not path.is_file():
        return totals
    # Read a single snapshot, including on older journals that have never been migrated.
    with closing(sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=10)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        columns = {row['name'] for row in conn.execute('PRAGMA table_info(sessions)')}
        if not columns:
            return totals
        number = 'number' if 'number' in columns else 'NULL'
        started = 'started_at' if 'started_at' in columns else 'NULL'
        application = 'application_review' if 'application_review' in columns else 'NULL'
        rows = conn.execute(f"""
            SELECT id, status, outcome, {number} AS number, {started} AS started_at, {application} AS application,
                   {LINKED_RECEIPT_SQL} AS receipted
            FROM sessions ORDER BY number DESC, rowid DESC
        """)
        for row in rows:
            calls = totals['calls']
            calls['total'] += 1
            status = row['status']
            if status != 'finished':
                calls['active' if status == 'active' else 'unknown_status'] += 1
                continue
            calls['finished'] += 1
            kind = 'order' if row['outcome'] == 'demo_application' else row['outcome']
            if kind == 'order':
                _application(totals['applications'], row['application'], row['receipted'])
            if kind in ('order', 'coverage_request', 'handoff'):
                if not row['receipted']:
                    kind = 'unverified'
            elif kind not in ('no_action', 'disconnected', 'engine_failure'):
                kind = 'other'
            totals['outcomes'][kind] += 1
            example = totals['example']
            if kind in _EXAMPLE_PRIORITY and (
                    example is None or _EXAMPLE_PRIORITY[kind] > _EXAMPLE_PRIORITY[example['outcome']]):
                totals['example'] = dict(id=row['id'], number=row['number'],
                                         started_at=row['started_at'], outcome=kind)
        if 'findings' in columns and 'analysis_status' in columns:
            _prices(conn, totals['prices'])
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone():
            totals['latency'] = _latency(conn)
    return totals
