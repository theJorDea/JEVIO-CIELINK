export type TimelineEvent = { type: string; offset_ms?: number | null; text?: string | null };
export const validTime = (ms: unknown): ms is number => typeof ms === 'number' && Number.isFinite(ms) && ms >= 0;
export function responseLatency(events: readonly TimelineEvent[]) {
  const values = events.flatMap(({ type, text }) =>
    type === 'turn_latency' && text && /^\d{1,6}$/.test(text) && Number(text) <= 120_000 ? [Number(text)] : []
  ).sort((a, b) => a - b);
  const count = values.length;
  if (!count) return null;
  const middle = Math.floor(count / 2);
  return {
    count,
    median: Math.round(count % 2 ? values[middle] : (values[middle - 1] + values[middle]) / 2),
    p95: values[Math.ceil(count * .95) - 1],
  };
}
export function timestamp(ms: number) {
  const tenths = Math.floor(ms / 100);
  return `${Math.floor(tenths / 600)}:${String(Math.floor(tenths / 10) % 60).padStart(2, '0')}.${tenths % 10}`;
}
export type Turn = { role: 'caller' | 'agent'; ms: number | null; text: string; note?: string };
export function transcript(events: readonly TimelineEvent[]): Turn[] {
  const turns: Turn[] = [];
  let pending: Turn | undefined;
  let start: number | null = null;
  for (const event of events) {
    const ms = validTime(event.offset_ms) ? event.offset_ms : null;
    const text = event.text?.trim();
    if (event.type === 'final' && text) turns.push({ role: 'caller', ms, text });
    if (event.type === 'reply_generated') {
      pending = text ? { role: 'agent', ms, text, note: 'Воспроизведение не подтверждено' } : undefined;
      if (pending) turns.push(pending);
      start = null;
    }
    if (event.type === 'playback_started') start = ms;
    if (['playback_ended', 'playback_interrupted', 'text_displayed'].includes(event.type)) {
      const turn = pending ?? { role: 'agent', ms, text: text || 'Текст реплики не сохранён' };
      turn.ms = start ?? pending?.ms ?? ms;
      if (text) turn.text = text;
      turn.note = event.type === 'playback_interrupted' ? 'Прервано · полный текст мог не прозвучать' : event.type === 'text_displayed' ? 'Показано текстом' : undefined;
      if (!pending) turns.push(turn);
      pending = undefined;
      start = null;
    }
  }
  return turns.sort((a, b) => (a.ms ?? Infinity) - (b.ms ?? Infinity));
}

// Web Audio uses one clock for both roles, including overlapping segments and silent gaps.
export function segmentAt(startMs: number, durationSec: number, positionMs: number) {
  const delta = (positionMs - startMs) / 1000;
  if (delta >= durationSec) return null;
  return { delay: Math.max(0, -delta), offset: Math.max(0, delta) };
}
