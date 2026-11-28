import { useCallback, useMemo, useRef, useState } from 'react';
import { Activity, ArrowDownUp, ArrowUpRight, AudioLines, ChevronDown, Clock3, Headphones, Layers, ListMusic, MicOff, Phone, RefreshCw, Search } from 'lucide-react';
import { Waveform } from './Waveform';
import { CallTimeline } from './CallTimeline';
import { responseLatency } from './callTimelineModel';
import { WorkflowPanel } from './WorkflowPanel';
import { offerFacts } from './offerFacts';
import { sessionDetail, sessionList, useResource } from './sessions';
import type { Summary, SessionDetail } from './sessions';
import { callTitle, dateParts, duration, localize, outcome, selectCalls, type Sort } from './journal';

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

function Facts({ s }: { s: SessionDetail }) {
  const receipt =
    s.receipt && typeof s.receipt === 'object' && !Array.isArray(s.receipt)
      ? (s.receipt as Record<string, unknown>)
      : null;
  const ref = receipt?.spoken_reference;
  const prices = offerFacts(s.offer);
  const facts = [
    ['Адрес', s.address],
    ['Телефон', s.phone],
    ['Тип подключения', s.connection_type],
    ['Покрытие', localize(s.coverage_status)],
    [
      'Квитанция CRM',
      typeof ref === 'number' ? `№ ${ref}` : receipt?.receipt_id || receipt?.id ? 'Получена' : null,
    ],
  ];
  return (
    <section>
      <h3>Данные консультации</h3>
      <dl className="facts">
        {facts.map(([label, value]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd className={value ? '' : 'muted'}>{value || 'Нет данных'}</dd>
          </div>
        ))}
      </dl>
      {prices.length > 0 && (
        <section className="offer-pricing">
          <h3>Условия предложения</h3>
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

function RecordView({ summary, refresh }: { summary: Summary; refresh: number }) {
  const jumpRef = useRef<((offset: number) => void) | null>(null);
  const registerJump = useCallback((jump: (offset: number) => void) => {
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
  const latency = useMemo(() => responseLatency(data?.events ?? []), [data]);
  return (
    <section className="record" id={'detail-' + summary.id} aria-label={'Подробности: ' + callTitle(summary)}>
      {error && <Problem text={error} stale={!!data} />}
      {!data && !error && <p role="status">Загружаем материалы звонка…</p>}
      {data && (
        <>
          <CallTimeline session={data} analysis={data.analysis ?? undefined} onJumpReady={registerJump} />
          <div className="record-meta">
            <span>{localize(data.status)}</span>
            {data.tts_engine && <span>Голос: {data.tts_engine === 'eleven-v4-turbo' ? 'ElevenLabs v4 Turbo' : data.tts_engine === 'silero' ? 'Silero' : data.tts_engine}</span>}
            {latency && <span title="От последнего речевого кадра до начала воспроизведения">Ответ: медиана {latency.median} мс, p95 {latency.p95} мс ({latency.count} замеров)</span>}
            {data.analysis_status && <small>Проверка по правилам: {localize(data.analysis_status)}</small>}
          </div>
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
          <Facts s={data} />
          <WorkflowPanel session={data} onJump={(offset) => jumpRef.current?.(offset)} />
          <section className="analysis-summary">
            <div>
              <h3>ИИ-анализ разговора</h3>
              <span className="analysis-state">{localize(data.analysis?.status)}</span>
            </div>
            {data.analysis?.summary ? (
              <p>{data.analysis.summary}</p>
            ) : (
              <p className="muted">Резюме пока нет.</p>
            )}
          </section>
        </>
      )}
    </section>
  );
}

export default function App() {
  const [refresh, setRefresh] = useState(0),
    [choice, setChoice] = useState<string | null>(null);
  const [query, setQuery] = useState(''),
    [sort, setSort] = useState<Sort>('newest');
  const { data, error, updated } = useResource('/api/sessions', sessionList, refresh);
  const [audioOnly, setAudioOnly] = useState(false);
  const recorded = useMemo(() => selectCalls((data ?? []).filter(s => s.has_audio), '', 'newest'), [data]);
  const latest = recorded[0];
  const rows = useMemo(() => selectCalls(audioOnly ? recorded : data ?? [], query, sort), [audioOnly, recorded, data, query, sort]);
  function openLatest() {
    if (!latest) return;
    setQuery('');
    setChoice(latest.id);
    requestAnimationFrame(() => {
      const row = document.getElementById('row-' + latest.id);
      row?.focus({ preventScroll: true });
      row?.scrollIntoView({ block: 'start', behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth' });
    });
  }
  const measured = data?.filter((s) => s.duration_ms != null) ?? [];
  const avg = measured.length
    ? measured.reduce((total, s) => total + s.duration_ms!, 0) / measured.length
    : null;
  return (
    <>
      <a className="skip" href="#journal">
        К списку звонков
      </a>
      <header className="masthead">
        <div className="mast-inner">
          <strong className="brand"><span className="brand-symbol"><AudioLines /></span>CIELINK</strong>
          <span className="workspace-name">Голосовая аналитика</span>
          <span className="workspace-role"><Headphones size={16}/> Рабочее место оператора</span>
        </div>
      </header>
      <main>
        <div className="page-head">
          <div>
            <h1>Журнал звонков</h1>
            <p>Записи, расшифровки и результаты разговоров.</p>
          </div>
          <div className="sync">
            <button className="refresh" onClick={() => setRefresh((n) => n + 1)}>
              <RefreshCw size={16} />
              Обновить
            </button>
            {updated && <small>Обновлено в {updated.toLocaleTimeString('ru-RU')}</small>}
          </div>
        </div>
        <section className="overview" aria-label="Сводка журнала">
          <div className="spotlight">
            <div className="spot-content">
              <span className="spot-label"><Headphones size={16}/>Последняя аудиозапись</span>
              <h2>{latest ? callTitle(latest) : 'Пока нет записей'}</h2>
              {latest && <button className="open-audio" onClick={openLatest}>Открыть запись <ArrowUpRight size={14}/></button>}
            </div>
            {latest?.peaks?.length ? <div className="cover-wave"><Waveform peaks={latest.peaks}/></div> : null}
            {latest && <span className="cover-time">{duration(latest.duration_ms)}</span>}
          </div>
          <dl className="stat"><dt><span className="stat-icon"><Phone size={17}/></span>Всего звонков</dt><dd>{data?.length ?? '—'}</dd></dl>
          <dl className="stat"><dt><span className="stat-icon"><Clock3 size={17}/></span>Средняя длительность</dt><dd>{avg == null ? '—' : duration(avg)}</dd></dl>
        </section>
        <section className="journal" id="journal" aria-labelledby="list-heading">
          <div className="tools">
            <h2 id="list-heading"><ListMusic size={22}/> Список звонков</h2>
            <div className="filters">
              <label className="search">
                <Search />
                <input
                  type="search"
                  aria-label="Поиск звонков"
                  placeholder="Номер, дата или итог"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                />
              </label>
              <label className="sort">
                <ArrowDownUp />
                <select
                  aria-label="Сортировка звонков"
                  value={sort}
                  onChange={(e) => setSort(e.target.value as Sort)}
                >
                  <option value="newest">Сначала новые</option>
                  <option value="oldest">Сначала старые</option>
                  <option value="longest">Сначала длинные</option>
                </select>
                <ChevronDown />
              </label>
            </div>
          </div>
          <div className="list-tabs" role="group" aria-label="Фильтр по записи">
            <button aria-pressed={!audioOnly} onClick={() => setAudioOnly(false)}>Все звонки <span>{data?.length ?? '—'}</span></button>
            <button aria-pressed={audioOnly} onClick={() => setAudioOnly(true)}>С записью <span>{data ? recorded.length : '—'}</span></button>
          </div>
          {error && <Problem text={error} stale={!!data} />}
          {rows.length > 0 ? (
            <>
              <div className="column-head row-grid" aria-hidden="true">
                <span>Звонок</span>
                <span>Дата и время</span>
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
                        aria-expanded={expanded}
                        aria-controls={expanded ? 'detail-' + s.id : undefined}
                        onClick={() => setChoice(expanded ? null : s.id)}
                      >
                        <span className="call-id"><span className={'call-icon' + (s.has_audio ? ' recorded' : '')}>{s.has_audio ? <AudioLines/> : <Phone/>}</span>
                          <span><strong>{callTitle(s)}</strong>
                            <span className="row-audio">{s.has_audio ? <>{s.peaks?.length ? <Waveform peaks={s.peaks}/> : <Activity size={14}/>} {s.recording_status === 'partial' ? 'Частичная запись' : s.id === 'demo-review-audio-v1' ? 'Демозапись' : 'Аудиозапись'}</> : <><MicOff size={12}/>{s.has_audio === false ? 'Без записи' : 'Запись не указана'}</>}</span>
                          </span>
                        </span>
                        <span className="date">
                          {date}
                          <small>{time}</small>
                        </span>
                        <span className="outcome" data-kind={s.outcome ?? s.status}>
                          {outcome(s)}
                        </span>
                        <span className="duration">
                          <span className="sr">Длительность: </span>
                          {duration(s.duration_ms)}
                        </span>

                        <ChevronDown className="chevron" />
                      </button>
                      {expanded && <RecordView summary={s} refresh={refresh} />}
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
    </>
  );
}
