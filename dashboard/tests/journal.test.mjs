import { test } from 'node:test';
import assert from 'node:assert/strict';
import { callTitle, dateParts, duration, receiptLinkNotice, selectCalls, shortOutcome } from '../src/journal.ts';
import { sessionList, sessionDetail } from '../src/sessions.ts';
import { responseLatency } from '../src/callTimelineModel.ts';

test('response latency uses measured playback rather than transcript offsets', () => {
  const items = [500, 600, 700, 3000].map(n => ({ type: 'turn_latency', text: String(n) }));
  items.push({ type: 'turn_latency', text: '120001' }, { type: 'reply_generated', text: '1' });
  assert.deepEqual(responseLatency(items), { count: 4, median: 650, p95: 3000 });
  assert.equal(responseLatency([]), null);
});

const calls = [
  { id: 'old', number: 7, started_at: null },
  { id: 'a', number: 35, outcome: 'no_action', started_at: '2026-06-01T11:00:00Z', duration_ms: 63000 },
  { id: 'b', number: 38, outcome: 'handoff', started_at: '2026-06-02T08:00:00Z', duration_ms: 3000 },
];
test('distinguishes mismatched and unidentifiable receipt links from verified ones', () => {
  assert.equal(receiptLinkNotice({ session_id: 'a' }, 'a'), null);
  assert.equal(receiptLinkNotice(null, 'a'), null);
  assert.equal(receiptLinkNotice({ session_id: 'b' }, 'a'), 'Квитанция относится к другой сессии.');
  assert.equal(receiptLinkNotice({ receipt_id: 'R1' }, 'a'), 'Связь квитанции с этим звонком не подтверждена.');
  assert.ok(receiptLinkNotice({ session_id: 'a', operation_type: 'order' }, 'a', 'order'));
  assert.ok(receiptLinkNotice({ session_id: 'a', receipt_id: 'R1', operation_type: 'handoff' }, 'a', 'order'));
  assert.ok(receiptLinkNotice(null, 'a', 'coverage_request'));
  assert.equal(receiptLinkNotice({ session_id: 'a', receipt_id: 'R1', operation_type: 'order' }, 'a', 'demo_application'), null);
});
test('stable backend numbers survive filtering and all sort orders', () => {
  assert.deepEqual(selectCalls(calls, '', 'newest').map(callTitle), [
    'Звонок № 38',
    'Звонок № 35',
    'Звонок № 7',
  ]);
  assert.deepEqual(
    selectCalls(calls, '', 'oldest').map((s) => s.number),
    [35, 38, 7],
  );
  assert.deepEqual(
    selectCalls(calls, '', 'longest').map((s) => s.number),
    [35, 38, 7],
  );
  for (const q of ['№35', '№ 35', 'БЕЗ ЗАЯВКИ']) assert.equal(selectCalls(calls, q, 'oldest')[0].number, 35);
  assert.deepEqual(
    calls.map((s) => s.number),
    [7, 35, 38],
  );
});
test('import order cannot displace dated calls and zero is a known duration', () => {
  const imported = [
    { id: 'unknown-1', started_at: 'invalid' },
    { id: 'unknown-2', started_at: null },
    { id: 'later', number: 3, started_at: '2026-06-02T00:00:00Z', duration_ms: 0 },
    { id: 'earlier', number: 12, started_at: '2026-06-01T00:00:00Z', duration_ms: null },
  ];
  const ids = (sort) => selectCalls(imported, '', sort).map((call) => call.id);
  assert.deepEqual(ids('oldest'), ['earlier', 'later', 'unknown-1', 'unknown-2']);
  assert.deepEqual(ids('newest'), ['later', 'earlier', 'unknown-1', 'unknown-2']);
  assert.deepEqual(ids('longest'), ['later', 'earlier', 'unknown-1', 'unknown-2']);
});

test('unknown dates, durations and numbers remain unknown', () => {
  assert.deepEqual(dateParts(calls[0]), ['Дата неизвестна', '']);
  assert.equal(duration(null), 'Нет данных');
  assert.equal(duration(0), '0:00');
  assert.equal(duration(63000), '1:03');
  assert.equal(callTitle({ id: 'uuid' }), 'Звонок без номера');
});
test('short result badges preserve search by the original result', () => {
  const order = { id: 'order-1', outcome: 'order' };
  assert.equal(shortOutcome(order), 'Заявка');
  assert.deepEqual(selectCalls([order], 'заявка на подключение', 'newest'), [order]);
  assert.equal(shortOutcome({ id: 'custom', outcome: 'Особый итог' }), 'Особый итог');
});
test('row markers accept saved counts and absent historical checks, and reject invalid counts', () => {
  const current = { id: 'a', ai_status: 'running', quality_counts: { positive: 2, warning: 2, critical: 1 } };
  const legacy = { id: 'b' };
  assert.deepEqual(sessionList([current, legacy]), [current, legacy]);
  for (const value of [-1, 1.5, '1', undefined]) {
    assert.throws(() => sessionList([{ ...current, quality_counts: { ...current.quality_counts, warning: value } }]));
  }
});
test('reject malformed previews and findings; accept legacy and nullable facts', () => {
  assert.deepEqual(sessionList(calls), calls);
  assert.throws(() => sessionList([{ id: 'bad', peaks: ['0.2'] }]));
  assert.throws(() =>
    sessionDetail({ id: 'bad', analysis: { status: 'complete', findings: [{ offset_ms: -1 }] } }),
  );
  const old = { id: 'old', phone: null, connection_type: null, events: [], findings: [] };
  assert.deepEqual(sessionDetail(old), old);
});
test('accepts a structured workflow and rejects malformed tasks', () => {
  const detail = {
    id: 'workflow',
    workflow: {
      status: 'ready',
      open: 1,
      priority: 'high',
      tasks: [{
        id: 'coverage-check', kind: 'coverage_check', priority: 'high', status: 'open',
        title: 'Проверить покрытие', detail: 'Нужна проверка', action: 'Открыть',
        source_event: { type: 'final', offset_ms: 12 },
      }],
    },
  };
  assert.equal(sessionDetail(detail).workflow.tasks[0].kind, 'coverage_check');
  assert.throws(() => sessionDetail({ ...detail, workflow: { ...detail.workflow, open: '1' } }));
});
