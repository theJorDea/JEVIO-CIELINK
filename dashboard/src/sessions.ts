import { useEffect, useState } from 'react';
import type { EvidenceEvent, Finding, Track } from './Evidence';

export type Summary = {
  id: string;
  number?: number | null;
  started_at?: string | null;
  duration_ms?: number | null;
  has_audio?: boolean;
  peaks?: number[] | null;
  status?: string | null;
  outcome?: string | null;
  analysis_status?: string | null;
  recording_status?: 'complete' | 'partial' | null;
  tts_engine?: string | null;
};
export type Analysis = {
  status: string;
  summary?: string;
  findings?: { offset_ms: number; label: string; detail: string }[];
};
export type WorkflowTask = {
  id: string;
  kind: string;
  priority: string;
  status: string;
  title: string;
  detail: string;
  action: string;
  source_event?: { type: string; offset_ms?: number; text?: string };
};
export type Workflow = {
  status: string;
  open: number;
  priority?: string | null;
  tasks: WorkflowTask[];
};
export type SessionDetail = Summary & {
  events?: EvidenceEvent[] | null;
  tracks?: Track[] | null;
  findings?: Finding[] | null;
  receipt?: unknown;
  offer?: unknown;
  address?: string | null;
  phone?: string | null;
  connection_type?: string | null;
  coverage_status?: string | null;
  error?: unknown;
  analysis_error?: unknown;
  analysis?: Analysis | null;
  workflow?: Workflow | null;
};
const record = (x: unknown): x is Record<string, unknown> =>
  x !== null && typeof x === 'object' && !Array.isArray(x);
const nonnegative = (x: unknown): x is number => typeof x === 'number' && Number.isFinite(x) && x >= 0;
const summary = (x: unknown): x is Summary =>
  record(x) &&
  typeof x.id === 'string' &&
  x.id.length > 0 &&
  ['status', 'outcome', 'analysis_status', 'started_at', 'tts_engine'].every(
    (k) => x[k] == null || typeof x[k] === 'string',
  ) &&
  (x.recording_status == null || x.recording_status === 'complete' || x.recording_status === 'partial') &&
  (x.number == null || (nonnegative(x.number) && Number.isSafeInteger(x.number))) &&
  (x.duration_ms == null || nonnegative(x.duration_ms)) &&
  (x.has_audio == null || typeof x.has_audio === 'boolean') &&
  (x.peaks == null || (Array.isArray(x.peaks) && x.peaks.every(nonnegative)));
const invalid = () => new Error('Формат ответа не соответствует API.');
export function sessionList(x: unknown): Summary[] {
  if (!Array.isArray(x) || !x.every(summary)) throw invalid();
  return x;
}
export function sessionDetail(x: unknown): SessionDetail {
  if (!summary(x) || !record(x)) throw invalid();
  const fields: Record<string, unknown> = x;
  if (
    !['address', 'phone', 'connection_type', 'coverage_status'].every(
      (k) => fields[k] == null || typeof fields[k] === 'string',
    )
  )
    throw invalid();
  const a = fields.analysis;
  if (
    a != null &&
    (!record(a) ||
      typeof a.status !== 'string' ||
      (a.summary != null && typeof a.summary !== 'string') ||
      (a.findings != null &&
        (!Array.isArray(a.findings) ||
          !a.findings.every(
            (f) =>
              record(f) &&
              nonnegative(f.offset_ms) &&
              typeof f.label === 'string' &&
              typeof f.detail === 'string',
          ))))
  )
    throw invalid();
  const w = fields.workflow;
  if (
    w != null &&
    (!record(w) ||
      typeof w.status !== 'string' ||
      typeof w.open !== 'number' ||
      !Number.isSafeInteger(w.open) ||
      w.open < 0 ||
      (w.priority != null && typeof w.priority !== 'string') ||
      !Array.isArray(w.tasks) ||
      !w.tasks.every(
        (task) =>
          record(task) &&
          ['id', 'kind', 'priority', 'status', 'title', 'detail', 'action'].every((k) => typeof task[k] === 'string') &&
          (task.source_event == null ||
            (record(task.source_event) &&
              typeof task.source_event.type === 'string' &&
              (task.source_event.offset_ms == null || nonnegative(task.source_event.offset_ms)) &&
              (task.source_event.text == null || typeof task.source_event.text === 'string'))),
      ))
  )
    throw invalid();
  for (const [list, field] of [
    ['events', 'type'],
    ['tracks', 'role'],
    ['findings', 'message'],
  ]) {
    const items = (x as Record<string, unknown>)[list];
    if (
      items != null &&
      (!Array.isArray(items) || !items.every((i) => record(i) && typeof i[field] === 'string'))
    )
      throw invalid();
  }
  return x;
}

// Schedule from completion, not from request start. Hidden tabs do not poll.
export function useResource<T>(url: string, parse: (x: unknown) => T, refresh: number) {
  const [data, setData] = useState<T>();
  const [error, setError] = useState('');
  const [updated, setUpdated] = useState<Date>();
  useEffect(() => {
    let stopped = false,
      busy = false,
      delay = 5000;
    let timer: number | undefined;
    const controller = new AbortController();
    async function load() {
      window.clearTimeout(timer);
      if (stopped || busy || document.hidden) return;
      busy = true;
      try {
        const res = await fetch(url, {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(15000)]),
          cache: 'no-store',
          headers: { Accept: 'application/json' },
        });
        if (!res.ok) {
          const body = await res.json().catch(() => null);
          throw new Error(`HTTP ${res.status}${typeof body?.detail === 'string' ? ': ' + body.detail : ''}`);
        }
        const value = parse(await res.json());
        if (!stopped) {
          setData(value);
          setUpdated(new Date());
          setError('');
        }
        delay = 5000;
      } catch (e) {
        if (!stopped) setError(e instanceof Error ? e.message : String(e));
        delay = Math.min(delay * 2, 60000);
      } finally {
        busy = false;
        if (!stopped && !document.hidden) timer = window.setTimeout(load, delay);
      }
    }
    void load();
    document.addEventListener('visibilitychange', load);
    return () => {
      stopped = true;
      controller.abort();
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', load);
    };
  }, [url, parse, refresh]);
  return { data, error, updated };
}
