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
export function segmentAt(startMs: number, durationSec: number, positionMs: number, rate = 1) {
  const delta = (positionMs - startMs) / 1000;
  if (delta >= durationSec) return null;
  return { delay: Math.max(0, -delta) / rate, offset: Math.max(0, delta) };
}

export function playbackPosition(startMs: number, elapsedSeconds: number, rate: number, endMs: number) {
  return Math.min(endMs, startMs + Math.max(0, elapsedSeconds) * 1000 * rate);
}

export function trackPeaks(clips: readonly {role: string; start: number; buffer: AudioBuffer}[], duration: number, count: number) {
  const mix = Array<number>(count).fill(0);
  const channels = new Map<string, number[]>();
  if (duration <= 0) return { mix, channels };
  for (const { role, start, buffer } of clips) {
    const peaks = channels.get(role) ?? Array<number>(count).fill(0);
    channels.set(role, peaks);
    const samplesPerBin = duration * buffer.sampleRate / (1000 * count);
    const firstSample = start * buffer.sampleRate / 1000;
    const stride = Math.max(1, Math.floor(samplesPerBin / 192));
    for (let channel = 0; channel < buffer.numberOfChannels; channel++) {
      const samples = buffer.getChannelData(channel);
      for (let i = 0; i < samples.length; i += stride) {
        const bin = Math.floor((firstSample + i) / samplesPerBin);
        if (bin >= count) break;
        const value = Math.abs(samples[i]);
        peaks[bin] = Math.max(peaks[bin], value);
        mix[bin] = Math.max(mix[bin], value);
      }
    }
  }
  return { mix, channels };
}

export function visibleTimelineMarkers<T extends { offset_ms: number }>(findings: readonly T[], duration: number) {
  if (duration <= 0) return [];
  return findings.filter(f => validTime(f.offset_ms) && f.offset_ms <= duration)
    .sort((a, b) => a.offset_ms - b.offset_ms).slice(0, 5);
}

export function markerLanes<T extends { offset_ms: number }>(findings: readonly T[], duration: number, width: number) {
  const lastByLane: number[] = [];
  return visibleTimelineMarkers(findings, duration).map(finding => {
      const x = (finding.offset_ms / Math.max(1, duration)) * width;
      const free = lastByLane.findIndex(last => x - last >= 36);
      const lane = free < 0 ? lastByLane.length : free;
      lastByLane[lane] = x;
      return { finding, lane };
    });
}
