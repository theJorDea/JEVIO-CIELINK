import { test } from 'node:test';
import assert from 'node:assert/strict';
import { parseStatistics, percent, seconds } from '../src/statisticsModel.ts';

const calls = { total: 5, finished: 3, active: 1, unknown_status: 1 };

test('partial statistics keep known counts without turning missing evidence into zero', () => {
  const result = parseStatistics({
    calls,
    latency: { measured_turns: 2, measured_calls: 1, p50_ms: 0 },
    applications: { eligible_calls: '3' },
    prices: { match: 2, mismatch: 0, unverified: 0, measured_calls: -1 },
  });
  assert.equal(result.calls.finished, 3);
  assert.equal(result.unknownStatus, 1);
  assert.equal(result.outcomes, null);
  assert.equal(result.prices, null);
  assert.equal(result.applications, null);
  assert.equal(result.latency.p50_ms, 0);
  assert.equal(result.latency.p95_ms, null);
  assert.equal(seconds(result.latency.p95_ms), '—');
  assert.equal(seconds(result.latency.p50_ms), '0 с');
  assert.equal(seconds(3640), '3,64 с');
  assert.throws(() => parseStatistics({ calls: { ...calls, total: '5' } }));
});

test('comparisons keep unverified facts and unreviewed applications outside the percentage', () => {
  const summary = parseStatistics({
    calls,
    prices: { match: 2, mismatch: 1, unverified: 5, measured_calls: 3 },
    applications: { eligible_calls: 3, reviewed_calls: 2, checked_calls: 1, needs_review_calls: 1, missing_calls: 1,
      fields: { match: 3, mismatch: 1, unverified: 0, missing: 2 } },
  });
  const { prices, applications, fields } = summary;
  assert.equal(percent(prices.match, prices.match + prices.mismatch), '66,7%');
  assert.equal(percent(applications.checked_calls, applications.reviewed_calls), '50%');
  assert.equal(fields.missing, 2);
  assert.equal(percent(0, 0), '—');
  assert.equal(percent(0, 3), '0%');
});

test('journal example keeps stable id with legacy metadata and requires a supported outcome', () => {
  const example = { id: 'учебный/пример', outcome: 'coverage_request' };
  assert.deepEqual(parseStatistics({ calls, example }).example, { ...example, number: null, started_at: null });
  assert.equal(parseStatistics({ calls, example: { ...example, outcome: 'handoff' } }).example.outcome, 'handoff');
  assert.equal(parseStatistics({ calls, example: { ...example, outcome: 'unverified' } }).example, null);
  assert.equal(parseStatistics({ calls, example: { ...example, id: '' } }).example, null);
  assert.equal(parseStatistics({ calls, example: null }).example, null);
});
