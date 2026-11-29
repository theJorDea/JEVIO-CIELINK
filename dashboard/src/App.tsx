import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { AudioLines, Check, ChevronDown, Layers, RefreshCw, Search } from 'lucide-react';
import ThemeToggle from './ThemeToggle';
import './journal-row.css';
import { Waveform } from './Waveform';
import { CallTimeline, type TimelineJump } from './CallTimeline';
import { timestamp } from './callTimelineModel';
import { displayedPhone } from './callDetailModel';
import { CallAnalysis } from './CallAnalysis';
import { WorkflowPanel } from './WorkflowPanel';
import { StatisticsView } from './StatisticsView';
import { offerFacts } from './offerFacts';
import { sessionDetail, sessionList, useResource } from './sessions';
import type { Summary, SessionDetail } from './sessions';
import { callTitle, dateParts, duration, localize, outcome, receiptLinkNotice, selectCalls, shortOutcome, type Sort } from './journal';

function Problem({ text, stale }: { text: string; stale: boolean }) {
  return (
    <div className="problem" role="status">
      <strong>Не удалось обновить данные</strong>
      <p>{text}</p>
      {stale && <small>Показаны последние полученные данные.</small>}
    </div>
  );
}

function rawValue(value: unknown) {
  return typeof value === 'string' ? value : JSON.stringify(value, null, 2);
}

function Facts({ s, onJump }: { s: SessionDetail; onJump: (offset: number) => void }) {
  const linkage = receiptLinkNotice(s.receipt, s.id, s.outcome ?? null);
  const receipt = !linkage && s.receipt && typeof s.receipt === 'object' && !Array.isArray(s.receipt)
      ? (s.receipt as Record<string, unknown>)
      : null;
  const ref = receipt?.spoken_reference;
  const receiptLabel = receipt?.operation_type === 'order' ? 'Номер заявки' : 'Квитанция CRM';
  const terms = receipt?.confirmed_terms as { offer?: unknown; equipment?: { name?: string; price_rub?: number } } | undefined;
  const prices = offerFacts(terms?.offer ?? s.offer);
  const phone = displayedPhone(s.display_phone ?? s.phone);
  const check = s.application_review;
  const equipment = terms?.equipment ?? (!linkage ? check?.equipment : null);
  const fields = (Array.isArray(check?.fields) ? check.fields : []).map(field =>
    linkage ? { ...field, status: 'unverified' as const, heard: null } : field);
  const router = equipment?.name && (equipment.price_rub == null
    ? equipment.name
    : `${equipment.name} · ${equipment.price_rub.toLocaleString('ru-RU')} ₽ разово`);
  const facts = [
    ['Адрес', s.address],
    ['Телефон', phone],
    ['Тип подключения', s.connection_type ?? (!linkage ? check?.connection_type : null)],
    ...(router ? [['Роутер', router]] : []),
    ['Покрытие', localize(s.coverage_status)],
    [
      receiptLabel,
      typeof ref === 'number' ? `№ ${ref}` : receipt?.receipt_id ? 'Получена' : null,
    ],
  ];
  return (
    <section className="call-facts">
      <h3>Данные заявки и звонка</h3>
      <dl className="facts">
        {facts.map(([label, value]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd className={value ? '' : 'muted'}>{value || 'Нет данных'}
              {label === 'Телефон' && phone && /[•*]/.test(phone) && <small className="fact-note">Доступны только последние цифры.</small>}
              {label === receiptLabel && linkage && <small className="receipt-link-notice">{linkage}</small>}
            </dd>
          </div>
        ))}
      </dl>
      {check && fields.length > 0 && <section className="field-verification">
        <h4>Сверка по расшифровке</h4>
        <ul>
          {fields.map(field => <li key={field.field} data-status={field.status}>
            <div><strong>{field.label}</strong>
              <span className="field-result">
                {field.status === 'match' ? 'Совпадает' : field.status === 'mismatch' ? 'Расхождение' : 'Нет подтверждения'}
                {field.field === 'phone' && field.status !== 'unverified' &&
                  (check.phone_scope === 'full' ? ' · все цифры' : check.phone_scope === 'last_four' ? ' · последние четыре цифры' : ' · объём сверки неизвестен')}
              </span>
            </div>
            {field.offset_ms != null && <button className="detail-time" type="button"
              aria-label={field.label + ', к реплике ' + timestamp(field.offset_ms)}
              onClick={() => onJump(field.offset_ms!)}>{timestamp(field.offset_ms)}</button>}
            {field.heard && <small className="field-heard">В разговоре — {field.heard}</small>}
          </li>)}
        </ul>
      </section>}
      {prices.length > 0 && (
        <section className="offer-pricing">
          <h3>{linkage ? 'Предложение в журнале звонка' : 'Условия предложения'}</h3>
          <dl className="facts">
            {prices.map(([label, value]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
        </section>
      )}
      <details className="source">
        <summary>Технические данные</summary>
        {[
          ['ID звонка', s.id],
          ['Предложение', s.offer],
          ['Квитанция CRM', s.receipt],
        ].map(
          ([label, v]) =>
            v != null && (
              <div key={String(label)}>
                <strong>{String(label)}</strong>
                <pre>{rawValue(v)}</pre>
              </div>
            ),
        )}
      </details>
    </section>
  );
}

function RecordView({ summary, refresh, refreshJournal, onReady }: {
  summary: Summary;
  refresh: number;
  onReady: (id: string) => void;
  refreshJournal: () => void;
}) {
  const jumpRef = useRef<TimelineJump | null>(null);
  const registerJump = useCallback((jump: TimelineJump) => {
    jumpRef.current = jump;
  }, []);
  const parse = useCallback(
    (x: unknown) => {
      const detail = sessionDetail(x);
      if (detail.id !== summary.id) throw new Error('API вернул другой звонок.');
      return detail;
    },
    [summary.id],
  );
  const { data, error } = useResource('/api/sessions/' + encodeURIComponent(summary.id), parse, refresh);
  const ready = Boolean(data || error);
  useEffect(() => {
    if (ready) onReady(summary.id);
  }, [ready, onReady, summary.id]);
  return (
    <section className="record" id={'detail-' + summary.id} aria-label={'Подробности: ' + callTitle(summary)}>
      {error && <Problem text={error} stale={!!data} />}
      {!data && !error && <p role="status">Загружаем материалы звонка…</p>}
      {data && (
        <>
          <CallTimeline session={data} analysis={data.analysis ?? undefined} onJumpReady={registerJump}
            analysisPanel={<CallAnalysis key={data.id} session={data} refresh={refreshJournal}
              onJump={offset => jumpRef.current?.(offset, true)} />}
            callDetails={<>
                {data.recording_status === 'partial' && <p className="muted">Запись сохранилась частично.</p>}
                {(['error', 'analysis_error'] as const).map(
                  (k) =>
                    data[k] != null && (
                      <div className="problem" key={k}>
                        <strong>{k === 'error' ? 'Ошибка звонка' : 'Ошибка анализа'}</strong>
                        <pre>{rawValue(data[k])}</pre>
                      </div>
                    ),
                )}
                <Facts s={data} onJump={offset => jumpRef.current?.(offset, true)} />
          </>} />
          <WorkflowPanel session={data} onJump={(offset) => jumpRef.current?.(offset)} />
        </>
      )}
    </section>
  );
}

const sortOptions = [
  ['newest', 'Сначала новые'],
  ['oldest', 'Сначала старые'],
  ['longest', 'Сначала длинные'],
] as const;

function SortMenu({ value, onChange }: { value: Sort; onChange: (value: Sort) => void }) {
  const menu = useRef<HTMLDetailsElement>(null);
  const trigger = useRef<HTMLElement>(null);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (!open) return;
    function outside(event: PointerEvent) {
      if (!menu.current?.contains(event.target as Node) && menu.current) menu.current.open = false;
    }
    document.addEventListener('pointerdown', outside);
    return () => document.removeEventListener('pointerdown', outside);
  }, [open]);

  function close() {
    if (menu.current) menu.current.open = false;
    trigger.current?.focus();
  }

  return <details className="sort-menu" ref={menu}
    onToggle={event => setOpen(event.currentTarget.open)}
    onKeyDown={event => {
      if (event.key === 'Escape' && open) {
        event.preventDefault();
        close();
      }
    }}
    onBlur={event => {
      if (menu.current && !event.currentTarget.contains(event.relatedTarget)) menu.current.open = false;
    }}>
    <summary ref={trigger} aria-label="Сортировка звонков">{sortOptions.find(([key]) => key === value)?.[1]} <ChevronDown size={14}/></summary>
    <div className="sort-options" role="group" aria-label="Порядок звонков">
      {sortOptions.map(([key, label]) => <button key={key} type="button" aria-pressed={key === value}
        onClick={() => { onChange(key); close(); }}>
        {label}{key === value && <Check size={15} aria-hidden="true"/>}
      </button>)}
    </div>
  </details>;
}

const markerKinds = ['positive', 'warning', 'critical'] as const;
function QualityMarks({ counts }: { counts: Summary['quality_counts'] }) {
  const label = counts
    ? `Положительные отметки — ${counts.positive}, предупреждения — ${counts.warning}, ошибки — ${counts.critical}`
    : 'Нет данных о проверках';
  const kinds = counts ? markerKinds.filter(kind => counts[kind] > 0) : [];
  return <span className="row-marks" title={label}>
    <span className="sr">{label}</span>
    {counts && kinds.length ? kinds.map(kind =>
      <span key={kind} className="mark-group" data-kind={kind} aria-hidden="true">
        {counts[kind] > 4 ? <><i />{counts[kind]}</> :
          Array.from({ length: counts[kind] }, (_, index) => <i key={index} />)}
      </span>) : <span className="marks-empty" aria-hidden="true">—</span>}
  </span>;
}

function Journal() {
  const params = new URLSearchParams(window.location.search);
  const linkedCall = useRef(params.get('call'));
  const [refresh, setRefresh] = useState(0),
    [choice, setChoice] = useState<string | null>(linkedCall.current);
  const refreshJournal = useCallback(() => setRefresh(n => n + 1), []);
  const scrollTarget = useRef<HTMLButtonElement | null>(null);
  const keepRowVisible = useCallback((id: string) => {
    const row = scrollTarget.current;
    if (row?.id !== 'row-' + id) return;
    scrollTarget.current = null;
    const rect = row.getBoundingClientRect();
    if (rect.top < 0 || rect.bottom > window.innerHeight) row.scrollIntoView({ block: 'start', behavior: 'instant' });
  }, []);
  const [query, setQuery] = useState(() => linkedCall.current ? '' : params.get('q') ?? ''),
    [sort, setSort] = useState<Sort>('newest');
  const { data, error } = useResource('/api/sessions', sessionList, refresh);
  const [audioOnly, setAudioOnly] = useState(false);
  const recorded = useMemo(() => (data ?? []).filter(s => s.has_audio), [data]);
  const rows = useMemo(() => selectCalls(audioOnly ? recorded : data ?? [], query, sort), [audioOnly, recorded, data, query, sort]);
  useEffect(() => {
    if (!linkedCall.current || !data) return;
    const row = document.getElementById('row-' + linkedCall.current) as HTMLButtonElement | null;
    if (row) {
      row.focus({ preventScroll: true });
      row.scrollIntoView({ block: 'start' });
      scrollTarget.current = row;
      linkedCall.current = null;
    }
  }, [data]);
  return (
    <main>
        <div className="page-head">
          <div>
            <h1>Журнал звонков</h1>
            <p>Записи, расшифровки и результаты разговоров.</p>
          </div>
          <div className="sync">
            <button type="button" className="refresh-icon" aria-label="Обновить журнал" title="Обновить журнал"
              onClick={refreshJournal}>
              <RefreshCw size={20} key={refresh} className={refresh ? 'spinning' : undefined} aria-hidden="true"/>
            </button>
          </div>
        </div>
        <section className="journal" id="journal" aria-labelledby="list-heading">
          <div className="tools">
            <h2 id="list-heading">Список звонков</h2>
            <div className="filters">
              <label className="search">
                <Search />
                <input
                  type="search"
                  aria-label="Поиск звонков"
                  placeholder="Поиск звонков"
                  title="Поиск по номеру, дате или результату"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </label>
              <SortMenu value={sort} onChange={setSort} />
            </div>
          </div>
          <div className="list-tabs" role="group" aria-label="Фильтр по записи">
            <button aria-pressed={!audioOnly} onClick={() => setAudioOnly(false)}>Все звонки <span>{data?.length ?? '—'}</span></button>
            <button aria-pressed={audioOnly} onClick={() => setAudioOnly(true)}>С записью <span>{data ? recorded.length : '—'}</span></button>
          </div>
          {error && <Problem text={error} stale={!!data} />}
          {linkedCall.current && data && !data.some(s => s.id === linkedCall.current) &&
            <p className="problem" role="status">Выбранный звонок отсутствует в текущем журнале.</p>}
          {rows.length > 0 ? (
            <>
              <div className="column-head row-grid" aria-hidden="true">
                <span>Звонок</span>
                <span>Дата и время</span>
                <span title="Зелёные — положительные отметки, оранжевые — предупреждения, красные — ошибки">Метки</span>
                <span>Результат</span>
                <span>Длительность</span>

              </div>
              <ul className="calls">
                {rows.map((s) => {
                  const expanded = s.id === choice,
                    [date, time] = dateParts(s);
                  return (
                    <li key={s.id} className={expanded ? 'expanded' : ''}>
                      <button
                        type="button" id={'row-' + s.id}
                        className="call-row row-grid"
                        data-ai-running={s.ai_status === 'running' || undefined}
                        aria-expanded={expanded}
                        aria-controls={expanded ? 'detail-' + s.id : undefined}
                        onClick={(event) => {
                          scrollTarget.current = !expanded && choice ? event.currentTarget : null;
                          setChoice(expanded ? null : s.id);
                        }}
                      >
                        <span className="call-id">
                          <span className="call-title"><strong>{callTitle(s)}</strong>
                            {s.ai_status === 'running' && <small className="ai-progress">ИИ разбирает звонок</small>}
                            {s.ai_status === 'queued' && <small className="ai-progress">В очереди на ИИ-разбор</small>}
                          </span>
                          {s.has_audio ? (
                            <>
                              {!!s.peaks?.length && <span className="row-wave"><Waveform peaks={s.peaks}/></span>}
                              <span className="sr">{s.recording_status === 'partial' ? 'Частичная запись' : s.id === 'demo-review-audio-v1' ? 'Демозапись' : 'С записью'}</span>
                            </>
                          ) : (
                            <span className="row-audio">{s.has_audio === false ? 'Без записи' : 'Запись не указана'}</span>
                          )}
                        </span>
                        <span className="date">
                          {date}
                          <small>{time}</small>
                        </span>
                        <QualityMarks counts={s.quality_counts} />
                        <span className="outcome" data-kind={s.outcome ?? s.status} title={outcome(s)}>
                          <span>{shortOutcome(s)}</span>
                        </span>
                        <span className="duration">
                          <span className="sr">Длительность: </span>
                          {duration(s.duration_ms)}
                        </span>

                        <ChevronDown className="chevron" />
                      </button>
                      {expanded && <RecordView summary={s} refresh={refresh} refreshJournal={refreshJournal} onReady={keepRowVisible} />}
                    </li>
                  );
                })}
              </ul>
            </>
          ) : (
            <div className="empty" role="status">
              <Layers />
              <h3>
                {!data
                  ? error
                    ? 'Журнал недоступен'
                    : 'Загружаем звонки…'
                  : data.length
                    ? 'Звонки не найдены'
                    : 'Звонков пока нет'}
              </h3>
              <p>
                {!data
                  ? error
                    ? 'Повторим запрос автоматически.'
                    : 'Запрашиваем список звонков.'
                  : data.length
                    ? 'Измените поиск или фильтр по записи.'
                    : 'Здесь появятся разговоры, когда поступит первый звонок.'}
              </p>
              {(!!query || audioOnly) && (
                <button className="refresh" onClick={() => { setQuery(''); setAudioOnly(false); }}>
                  Сбросить фильтры
                </button>
              )}
            </div>
          )}
          {data && (
            <footer>
              Показано: {rows.length} из {data.length}
            </footer>
          )}
        </section>
    </main>
  );
}

export default function App() {
  const stats = new URLSearchParams(window.location.search).get('view') === 'statistics';
  useEffect(() => {
    document.title = (stats ? 'Статистика' : 'Журнал звонков') + ' · CIELINK';
  }, [stats]);
  return <>
    <a className="skip" href={stats ? '#statistics' : '#journal'}>{stats ? 'К статистике' : 'К списку звонков'}</a>
    <header className="masthead">
      <div className="mast-inner">
        <a className="brand" href={window.location.pathname} aria-label="CIELINK — к журналу звонков">
          <span className="brand-symbol"><AudioLines aria-hidden="true" /></span>CIELINK
        </a>
        <span className="workspace-name">Голосовая аналитика</span>
        <nav className="dashboard-nav" aria-label="Разделы">
          <a href="?" aria-current={stats ? undefined : 'page'}>Журнал</a>
          <a href="?view=statistics" aria-current={stats ? 'page' : undefined}>Статистика</a>
        </nav>
        <ThemeToggle />
      </div>
    </header>
    {stats ? <StatisticsView /> : <Journal />}
  </>;
}
