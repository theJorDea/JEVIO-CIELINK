export const outcomeLabels = {
  order: 'Заявка на подключение',
  coverage_request: 'Запрос на проверку адреса',
  handoff: 'Передача специалисту',
  no_action: 'Без заявки',
  disconnected: 'Связь прервана',
  engine_failure: 'Ошибка связи',
  unverified: 'Нет подтверждения операции',
  other: 'Другой или неизвестный итог',
} as const;
export type Outcome = keyof typeof outcomeLabels;
export const outcomeKeys = Object.keys(outcomeLabels) as Outcome[];

function object(value: unknown): Record<string, unknown> | null {
  return value && typeof value === 'object' && !Array.isArray(value) ? value as Record<string, unknown> : null;
}
function counts<K extends string>(value: unknown, keys: readonly K[]): Record<K, number> | null {
  const row = object(value);
  if (!row || !keys.every(k => typeof row[k] === 'number' && Number.isSafeInteger(row[k]) && Number(row[k]) >= 0)) return null;
  return row as Record<K, number>;
}
function milliseconds(value: unknown) {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
}

export function parseStatistics(value: unknown) {
  const root = object(value);
  const calls = counts(root?.calls, ['total', 'finished', 'active'] as const);
  if (!root || !calls) throw new Error('В ответе журнала нет счётчиков звонков.');
  const unknownStatus = counts(root.calls, ['unknown_status'] as const)?.unknown_status;
  const outcomes = counts(root.outcomes, outcomeKeys);
  const times = object(root.latency);
  const measured = counts(times, ['measured_turns', 'measured_calls'] as const);
  const latency = measured && times ? {
    ...measured, p50_ms: milliseconds(times.p50_ms), p95_ms: milliseconds(times.p95_ms),
  } : null;
  const prices = counts(root.prices, ['match', 'mismatch', 'unverified', 'measured_calls'] as const);
  const applications = counts(root.applications, ['eligible_calls', 'reviewed_calls', 'checked_calls', 'needs_review_calls', 'missing_calls'] as const);
  const fields = counts(object(root.applications)?.fields, ['match', 'mismatch', 'unverified', 'missing'] as const);
  const sample = object(root.example);
  const example = sample && typeof sample.id === 'string' && sample.id &&
    (sample.outcome === 'order' || sample.outcome === 'coverage_request' || sample.outcome === 'handoff') ? {
    id: sample.id, outcome: sample.outcome as 'order' | 'coverage_request' | 'handoff',
    number: typeof sample.number === 'number' && Number.isSafeInteger(sample.number) && sample.number >= 0 ? sample.number : null,
    started_at: typeof sample.started_at === 'string' ? sample.started_at : null,
  } : null;
  return { calls, unknownStatus, outcomes, latency, prices, applications, fields, example };
}
export type StatisticsSummary = ReturnType<typeof parseStatistics>;
const ru = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 });
const durationNumber = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 });
export function percent(numerator: number, denominator: number) {
  return denominator > 0 ? ru.format(numerator / denominator * 100) + '%' : '—';
}
export function seconds(ms: number | null) {
  return ms === null ? '—' : durationNumber.format(ms / 1000) + ' с';
}
