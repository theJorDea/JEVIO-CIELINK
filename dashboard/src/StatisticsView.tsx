import { useState } from 'react';
import { ArrowUpRight, ChartNoAxesColumn, RefreshCw } from 'lucide-react';
import { callTitle, dateParts } from './journal';
import { useResource } from './sessions';
import { outcomeKeys, outcomeLabels, parseStatistics, percent, seconds } from './statisticsModel';
import type { StatisticsSummary } from './statisticsModel';
import './statistics.css';

const n = (value: number) => value.toLocaleString('ru-RU');

function Outcomes({ data }: { data: StatisticsSummary }) {
  const { calls, outcomes } = data;
  const keys = outcomes ? outcomeKeys.filter(k => outcomes[k] > 0) : [];
  return <section className="stats-panel stats-outcomes" aria-labelledby="outcomes-heading">
    <header><h2 id="outcomes-heading">Итоги звонков</h2><span className="stats-caption">За всё время</span></header>
    <div className="stats-count"><strong>{n(calls.finished)}</strong><span>завершено из {n(calls.total)}</span></div>
    {calls.active > 0 && <p className="stats-note">Сейчас в разговоре — {n(calls.active)}</p>}
    {data.unknownStatus != null && data.unknownStatus > 0 && <p className="stats-note">Статус не указан — {n(data.unknownStatus)}</p>}
    {outcomes && calls.finished > 0 ? <>
      <div className="outcome-strip" aria-hidden="true">{keys.map(key =>
        <span key={key} data-code={key} style={{ flexGrow: outcomes[key] }} />)}</div>
      <table className="stats-table"><thead><tr><th scope="col">Результат</th><th scope="col">Звонки</th><th scope="col">Доля</th></tr></thead>
        <tbody>{keys.map(key => <tr key={key}>
          <th scope="row"><i className="outcome-dot" data-code={key} aria-hidden="true" />{outcomeLabels[key]}</th>
          <td>{n(outcomes[key])}</td><td>{percent(outcomes[key], calls.finished)}</td></tr>)}</tbody>
      </table>
    </> : <p className="stats-note">{calls.finished ? 'Разбивка по результатам недоступна.' : 'Результаты появятся после завершения звонка.'}</p>}
  </section>;
}

function Latency({ data }: { data: StatisticsSummary }) {
  const latency = data.latency;
  return <section className="stats-panel stats-latency" aria-labelledby="latency-heading">
    <h2 id="latency-heading">Время до ответа</h2>
    <p className="stats-note">От конца речи клиента до начала воспроизведения ответа.</p>
    {latency && latency.measured_turns > 0 ? <>
      <dl className="timings">
        <div><dt>Медиана</dt><dd>{seconds(latency.p50_ms)}</dd></div>
        <div><dt>95-й процентиль</dt><dd>{seconds(latency.p95_ms)}</dd></div>
      </dl>
      <p className="measurement-base">Измерено реплик — <b>{n(latency.measured_turns)}</b><br/>
        Звонков с замером — <b>{n(latency.measured_calls)} из {n(data.calls.finished)}</b></p>
    </> : <p className="metric-empty">{latency ? 'В журнале пока нет замеров начала воспроизведения.' : 'Данные о задержке недоступны.'}</p>}
  </section>;
}

function Quality({ data }: { data: StatisticsSummary }) {
  const { prices, applications, fields } = data;
  const totalPrices = prices ? prices.match + prices.mismatch + prices.unverified : 0;
  return <section className="stats-panel stats-quality" aria-labelledby="quality-heading">
    <h2 id="quality-heading">Проверка качества</h2>
    <div className="quality-columns">
      <section><h3>Озвученные цены</h3>
        {prices && totalPrices > 0 ? <>
          <p className="quality-value">{n(prices.match)} из {n(totalPrices)} <span>ценовых фактов подтверждено</span></p>
          <dl className="quality-lines">
            <div><dt>Расхождения</dt><dd>{n(prices.mismatch)}</dd></div>
            <div><dt>Не удалось сравнить</dt><dd>{n(prices.unverified)}</dd></div>
            <div><dt>Звонки с проверкой цены</dt><dd>{n(prices.measured_calls)}</dd></div>
          </dl>
        </> : <p className="metric-empty">{prices ? 'Пока нет зафиксированных проверок цен.' : 'Данные проверки цен недоступны.'}</p>}
      </section>
      <section><h3>Адрес и телефон в заявке</h3>
        {applications && applications.eligible_calls > 0 ? <>
          {applications.reviewed_calls > 0 ? <>
            <p className="quality-value">{percent(applications.checked_calls, applications.reviewed_calls)} <span>заявок без замечаний</span></p>
            <p className="stats-note">У {n(applications.checked_calls)} из {n(applications.reviewed_calls)} проверенных заявок поля совпали с расшифровкой и квитанция привязана к звонку.</p>
          </> : <p className="metric-empty">Ни у одной заявки пока нет сохранённой сверки.</p>}
          <dl className="quality-lines">
            <div><dt>Требуют разбора</dt><dd>{n(applications.needs_review_calls)}</dd></div>
            <div><dt>Без сохранённой сверки</dt><dd>{n(applications.missing_calls)} из {n(applications.eligible_calls)}</dd></div>
            {fields && fields.mismatch > 0 && <div><dt>Расхождения в адресе или телефоне</dt><dd>{n(fields.mismatch)}</dd></div>}
            {fields && fields.unverified > 0 && <div><dt>Поля без подтверждения</dt><dd>{n(fields.unverified)}</dd></div>}
          </dl>
          {applications.reviewed_calls > 0 && <p className="stats-note">У маскированного номера сверяются последние четыре цифры.</p>}
        </> : <p className="metric-empty">{applications ? 'Пока нет заявок для сверки адреса и телефона.' : 'Данные сверки заявок недоступны.'}</p>}
      </section>
    </div>
  </section>;
}

export function StatisticsView() {
  const [refresh, setRefresh] = useState(0);
  const { data, error } = useResource('/api/sessions/statistics/summary', parseStatistics, refresh);
  const example = data?.example;
  return <main id="statistics" className="statistics">
    <div className="page-head"><div><h1>Статистика</h1><p>Итоги и качество завершённых звонков.</p></div>
      <div className="sync"><button type="button" className="refresh-icon" aria-label="Обновить статистику" title="Обновить статистику"
        onClick={() => setRefresh(v => v + 1)}><RefreshCw size={20} key={refresh} className={refresh ? 'spinning' : undefined} /></button>
      </div>
    </div>
    {error && <div className="problem" role="status"><strong>Не удалось обновить статистику</strong><p>{error}</p>
      {data && <small>Показаны последние полученные данные.</small>}</div>}
    {!data && !error && <p className="stat-status" role="status">Загружаем статистику…</p>}
    {data && (data.calls.total === 0 ? <section className="empty stats-panel" role="status"><ChartNoAxesColumn aria-hidden="true" />
      <h2>Звонков пока нет</h2><p>После первого звонка здесь появится статистика.</p></section> : <>
      <div className="stats-top"><Outcomes data={data} /><Latency data={data} /></div>
      <Quality data={data} />
      {example && <section className="stats-example" aria-labelledby="example-heading">
        <div><h2 id="example-heading">Пример из журнала</h2><p>{outcomeLabels[example.outcome]} · {dateParts(example).filter(Boolean).join(', ')}</p></div>
        <a href={'?call=' + encodeURIComponent(example.id)} aria-label={'Открыть ' + callTitle(example).toLowerCase()}>
          {callTitle(example)} <ArrowUpRight size={17} aria-hidden="true" /></a>
      </section>}
    </>)}
  </main>;
}
