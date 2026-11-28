import type { Summary } from './sessions';

const outcomes: Record<string, string> = {
  order: 'Заявка на подключение',
  coverage_request: 'Запрос покрытия',
  handoff: 'Передан оператору',
  demo_application: 'Учебная заявка',
  no_action: 'Без заявки',
  engine_failure: 'Ошибка связи',
  disconnected: 'Связь прервана',
};
export const statuses: Record<string, string> = {
  active: 'Идёт разговор',
  finished: 'Завершён',
  complete: 'Готов',
  completed: 'Готов',
  pending: 'В очереди',
  queued: 'В очереди',
  not_requested: 'Не запрошен',
  running: 'В обработке',
  processing: 'В обработке',
  missing: 'Недостаточно данных',
  error: 'Ошибка',
  failed: 'Ошибка',
  available: 'Доступно',
  unavailable: 'Недоступно',
  unknown: 'Не определено',
};
export const workflowKinds: Record<string, string> = {
  follow_up: 'Связаться с клиентом',
  operator_review: 'Проверка передачи',
  coverage_check: 'Проверка покрытия',
  crm_verification: 'Проверка CRM',
  quality_review: 'Проверка качества',
};
export const localize = (value: string | null | undefined) =>
  value ? (Object.hasOwn(statuses, value) ? statuses[value] : value) : 'Нет данных';
export const callTitle = (s: Summary) => (s.number == null ? 'Звонок без номера' : `Звонок № ${s.number}`);
export const outcome = (s: Summary) =>
  s.outcome
    ? Object.hasOwn(outcomes, s.outcome)
      ? outcomes[s.outcome]
      : s.outcome
    : s.status === 'active'
      ? 'Идёт разговор'
      : 'Итог не указан';
const date = new Intl.DateTimeFormat('ru-RU', { day: '2-digit', month: 'short', year: 'numeric' });
const clock = new Intl.DateTimeFormat('ru-RU', { hour: '2-digit', minute: '2-digit' });
export function dateParts(s: Summary) {
  const ms = Date.parse(s.started_at ?? '');
  return Number.isFinite(ms) ? [date.format(ms), clock.format(ms)] : ['Дата неизвестна', ''];
}
export function duration(ms: number | null | undefined) {
  if (ms == null) return 'Нет данных';
  const seconds = Math.floor(ms / 1000);
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`;
}
export type Sort = 'newest' | 'oldest' | 'longest';
export function selectCalls(list: Summary[], query: string, sort: Sort) {
  const q = query.trim().toLocaleLowerCase('ru').replace(/№\s*/g, '№');
  const rows = list.filter((s) =>
    [callTitle(s), s.id, outcome(s), ...dateParts(s)]
      .join(' ')
      .toLocaleLowerCase('ru')
      .replace(/№\s*/g, '№')
      .includes(q),
  );
  return rows.sort((a, b) => {
    if (sort === 'longest' && a.duration_ms !== b.duration_ms)
      return (b.duration_ms ?? -1) - (a.duration_ms ?? -1);
    const am = Date.parse(a.started_at ?? ''),
      bm = Date.parse(b.started_at ?? '');
    if (Number.isFinite(am) !== Number.isFinite(bm)) return Number.isFinite(am) ? -1 : 1;
    return (am - bm || (a.number ?? 0) - (b.number ?? 0)) * (sort === 'oldest' ? 1 : -1);
  });
}
