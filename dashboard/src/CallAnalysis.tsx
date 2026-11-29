import { useEffect, useState } from 'react';
import type { Analysis, SessionDetail } from './sessions';
import { parseAnalysis } from './sessions';
import { auditMoments } from './callDetailModel';
import { timestamp } from './callTimelineModel';
import { receiptLinkNotice } from './journal';

const pending = (status?: string) => status === 'queued' || status === 'running';

export function CallAnalysis({ session, refresh, onJump }: {
  session: SessionDetail; refresh: () => void; onJump: (ms: number) => void;
}) {
  const [sending, setSending] = useState(false);
  const [error, setError] = useState('');
  const [live, setLive] = useState<Analysis | null>(null);
  const waiting = pending(session.analysis?.status);
  const endpoint = '/api/sessions/' + encodeURIComponent(session.id) + '/analysis';

  useEffect(() => {
    setLive(null);
    if (!waiting || typeof EventSource === 'undefined') return;
    const stream = new EventSource(endpoint + '/stream');
    let previousStatus = session.analysis?.status;
    stream.addEventListener('snapshot', (event: MessageEvent<string>) => {
      try {
        const next = parseAnalysis(JSON.parse(event.data));
        setLive(next);
        if (!pending(next.status)) {
          stream.close();
          refresh();
        } else if (previousStatus === 'queued' && next.status === 'running') refresh();
        previousStatus = next.status;
      } catch {
        stream.close(); // The detail poll can still recover the validated final result.
      }
    });
    return () => stream.close();
  }, [waiting, endpoint, refresh]);

  if (session.status !== 'finished') return null;
  const analysis = waiting && live ? live : session.analysis;
  const status = analysis?.status;
  const processing = pending(status);
  const requestableState = !status || status === 'not_requested' || status === 'error';
  const canStart = requestableState && session.can_analyze !== false;
  const checks = auditMoments(session.findings ?? [], receiptLinkNotice(session.receipt, session.id, session.outcome ?? null));
  async function analyze() {
    setError('');
    setSending(true);
    try {
      const response = await fetch(endpoint, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
      });
      if (!response.ok) {
        const body = await response.json().catch(() => null);
        throw new Error(typeof body?.detail === 'string' ? body.detail : 'Не удалось запустить разбор.');
      }
      refresh();
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : 'Не удалось запустить разбор.');
    } finally {
      setSending(false);
    }
  }
  const jump = (ms: number, label: string) => <button className="detail-time" type="button"
    aria-label={label + ', перейти к ' + timestamp(ms)} onClick={() => onJump(ms)}>{timestamp(ms)}</button>;
  return <section className="call-analysis" aria-label="ИИ-разбор разговора">
    <header className="analysis-heading">
      <h3>ИИ-разбор разговора</h3>
      {canStart && <button className="analysis-run" type="button" disabled={sending}
        title="Модель получит расшифровку после удаления распознанных персональных данных"
        onClick={() => void analyze()}>{sending ? 'Отправляем…' : status === 'error' ? 'Повторить разбор' : 'Разобрать звонок'}</button>}
    </header>
    {processing && <div className="analysis-progress">
      <span role="status">{status === 'queued' ? 'В очереди на ИИ-разбор' : 'Модель разбирает разговор…'}</span>
      {!analysis?.summary && <div className="analysis-skeleton" aria-hidden="true"><i/><i/></div>}
    </div>}
    {(processing || status === 'complete') && analysis?.summary &&
      <p className="analysis-summary" data-streaming={processing}>{analysis.summary}</p>}
    {status === 'complete' && !!analysis?.findings?.length &&
      <ol className="analysis-moments" aria-label="Выводы модели с таймкодами">
        {analysis.findings.map(f => <li key={f.offset_ms}>
          {jump(f.offset_ms, f.label)}
          <div><strong>{f.label}</strong><p>{f.detail}</p></div>
        </li>)}
      </ol>}
    {status === 'complete' && !analysis?.findings?.length && <p className="analysis-note">Модель не отметила отдельных реплик.</p>}
    {status === 'missing' && <p className="analysis-note">Для ИИ-разбора недостаточно текста.</p>}
    {canStart && !error && <p className="analysis-note">{status === 'error' ? 'Модель не завершила разбор.' : 'ИИ-разбор ещё не запущен.'}</p>}
    {requestableState && !canStart && <p className="analysis-note">Для этого звонка ИИ-разбор недоступен.</p>}
    {error && <p className="analysis-note" role="status">{error}</p>}
    {checks.length > 0 && <details className="analysis-audit" open={status !== 'complete'}>
      <summary>Проверки по журналу</summary>
      <ol className="analysis-moments">
        {checks.map(check => <li key={check.ms + check.label}>
          {jump(check.ms, check.label)}
          <div><strong>{check.label}</strong>{check.messages.map(message => <p key={message}>{message}</p>)}</div>
        </li>)}
      </ol>
    </details>}
  </section>;
}
