import { useEffect, useMemo, useRef, useState } from 'react';
import type { SessionDetail, Analysis } from './sessions';
import { segmentAt, timestamp, transcript, validTime } from './callTimelineModel';
import { AudioLines, Flag, ListMusic, MessageSquareText, Pause, Play, RotateCcw, RotateCw } from 'lucide-react';
import { Waveform } from './Waveform';
import { duration as clock } from './journal';
import './CallTimeline.css';

type Props = { session: SessionDetail; analysis?: Analysis; onJumpReady?: (jump: (ms: number) => void) => void };
type Clip = { role: string; url: string; start: number };
type Loaded = Clip & { buffer: AudioBuffer };
const roleName = (role: string) => ['caller', 'customer', 'user'].includes(role) ? 'Клиент' : ['assistant','agent'].includes(role) ? 'Ассистент' : role;

const eventNames = new Map(Object.entries({
  final: 'Реплика клиента', partial: 'Промежуточное распознавание речи',
  reply_generated: 'Ответ ассистента подготовлен', playback_started: 'Начало воспроизведения ответа',
  playback_ended: 'Ответ воспроизведён', playback_interrupted: 'Воспроизведение ответа прервано',
  text_displayed: 'Ответ показан текстом', offer_verified: 'Предложение проверено',
  demo_application_confirmed: 'Учебная заявка подтверждена',
  barge_in: 'Клиент перебил ассистента',
}));

export function CallTimeline(props: Props) {
  const tracks = props.session.tracks ?? [];
  const clips = tracks.flatMap(t => validTime(t.start_ms) && t.visible !== false && t.url?.trim() && t.status !== 'failed' && t.status !== 'pending'
    ? [{ role: t.role, start: t.start_ms, url: t.url.trim() }] : []);
  // A polling refresh must not restart unchanged audio, but switching calls must release it.
  return <Review key={JSON.stringify([props.session.id, clips])} {...props} clips={clips} missing={tracks.length - clips.length} />;
}

function Review({ session, analysis, onJumpReady, clips: initialClips, missing }: Props & { clips: Clip[]; missing: number }) {
  const [clips] = useState(initialClips);
  const [loaded, setLoaded] = useState<Loaded[]>([]);
  const [loading, setLoading] = useState(clips.length > 0);
  const [notice, setNotice] = useState('');
  const [playing, setPlaying] = useState(false);
  const [position, setPosition] = useState(0);
  const player = useRef<HTMLDivElement>(null);
  const [playerWidth, setPlayerWidth] = useState(900);
  const scrubbing = useRef(false);
  const resumeAfterScrub = useRef(false);
  useEffect(() => {
    if (!player.current) return;
    const resize = new ResizeObserver(([entry]) => setPlayerWidth(entry.contentRect.width));
    resize.observe(player.current);
    return () => resize.disconnect();
  }, []);
  const ctx = useRef<AudioContext | null>(null);
  const sources = useRef<AudioBufferSourceNode[]>([]);
  const origin = useRef(0);
  const generation = useRef(0);
  const frame = useRef(0);
  const rows = useRef<HTMLOListElement>(null);
  const turns = useMemo(() => transcript(session.events ?? []), [session.events]);
  const markers = useMemo(() => [
    ...(session.events ?? []).map(e => ({ ms: e.offset_ms, label: eventNames.get(e.type) ?? 'Другое событие звонка', detail: '', kind: 'Событие' })),
    ...(session.findings ?? []).map(f => ({ ms: f.start_ms, label: 'Проверка', detail: f.message, kind: 'Проверка' })),
    ...(analysis?.findings ?? []).map(f => ({ ms: f.offset_ms, label: f.label, detail: f.detail, kind: 'ИИ' })),
  ].sort((a,b) => (a.ms ?? Infinity) - (b.ms ?? Infinity)), [session.events, session.findings, analysis?.findings]);
  const audioEnd = loaded.reduce((end,c) => Math.max(end,c.start + c.buffer.duration * 1000), 0);
  const duration = markers.reduce((end,m) => validTime(m.ms) ? Math.max(end,m.ms) : end, Math.max(audioEnd, session.duration_ms ?? 0));
  const peaks = useMemo(() => {
    if (!loaded.length || duration <= 0) return [];
    const bins = Array<number>(Math.max(48, Math.min(320, Math.floor(playerWidth / 3.8)))).fill(0);
    for (const { start, buffer } of loaded) {
      const samplesPerBin = duration * buffer.sampleRate / (1000 * bins.length);
      const firstSample = start * buffer.sampleRate / 1000;
      for (let ch = 0; ch < buffer.numberOfChannels; ch++) {
        const samples = buffer.getChannelData(ch);
        const stride = Math.max(1, Math.floor(samplesPerBin / 192));
        for (let i = 0; i < samples.length; i += stride) {
          const bin = Math.min(bins.length - 1, Math.floor((firstSample + i) / samplesPerBin));
          bins[bin] = Math.max(bins[bin], Math.abs(samples[i]));
        }
      }
    }
    return bins;
  }, [loaded, duration, playerWidth]);
  // Put adjacent events behind one pin. The complete list retains every offset.
  const pins = useMemo(() => {
    const groups: { ms: number; label: string; count: number; weight: number }[] = [];
    let groupStart = -Infinity;
    for (const m of markers) {
      if (!validTime(m.ms)) continue;
      const previous = groups.at(-1);
      const weight = m.kind !== 'Событие' ? 3 : m.label === 'Реплика клиента' || m.label === 'Начало воспроизведения ответа' ? 2 : 1;
      if (previous && m.ms - groupStart < duration / Math.max(3, Math.min(12, Math.floor(playerWidth / 54)))) {
        previous.count++;
        if (weight > previous.weight) Object.assign(previous, { ms: m.ms, label: m.label, weight });
      } else {
        groups.push({ ms: m.ms, label: m.label, count: 1, weight });
        groupStart = m.ms;
      }
    }
    return groups;
  }, [markers, duration, playerWidth]);
  const currentTurn = (ms: number) => turns.reduce((last, t, i) => t.ms !== null && t.ms <= ms ? i : last, -1);
  const active = currentTurn(position);

  function halt() {
    generation.current++;
    cancelAnimationFrame(frame.current);
    for (const source of sources.current) { source.stop(); source.disconnect(); }
    sources.current = [];
  }
  useEffect(() => {
    if (!clips.length) return;
    const controller = new AbortController();
    async function load() {
      try {
        const audio = new AudioContext();
        ctx.current = audio;
        const results = await Promise.allSettled(clips.map(async clip => {
          const res = await fetch(clip.url, { signal: AbortSignal.any([controller.signal, AbortSignal.timeout(60000)]) });
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const buffer = await audio.decodeAudioData(await res.arrayBuffer());
          return { ...clip, buffer };
        }));
        if (!controller.signal.aborted) setLoaded(results.flatMap(r => r.status === 'fulfilled' ? [r.value] : []));
      } catch { if (!controller.signal.aborted) setNotice('Браузер не может открыть аудиозапись.'); }
      finally { if (!controller.signal.aborted) setLoading(false); }
    }
    void load();
    return () => { controller.abort(); halt(); void ctx.current?.close(); ctx.current = null; };
  }, [clips]);

  async function move(ms: number, play: boolean) {
    halt();
    setPosition(ms);
    setPlaying(false);
    const audio = ctx.current;
    if (!play || !audio || ms >= audioEnd) return;
    const token = generation.current;
    try {
      await audio.resume();
      if (token !== generation.current) return;
      const now = audio.currentTime;
      for (const c of loaded) {
        const when = segmentAt(c.start, c.buffer.duration, ms);
        if (!when) continue;
        const node = audio.createBufferSource();
        node.buffer = c.buffer;
        node.connect(audio.destination);
        node.start(now + when.delay, when.offset);
        sources.current.push(node);
      }
      origin.current = now - ms / 1000;
      setPlaying(true);
      setNotice('');
      const tick = () => {
        const p = Math.min(audioEnd, (audio.currentTime - origin.current) * 1000);
        setPosition(p);
        if (p >= audioEnd) { halt(); setPlaying(false); }
        else frame.current = requestAnimationFrame(tick);
      };
      tick();
    } catch { if (token === generation.current) { halt(); setPlaying(false); setNotice('Не удалось начать воспроизведение.'); } }
  }
  function jump(ms: number, reveal = false) {
    void move(ms, loaded.length > 0);
    if (reveal) {
      const list = rows.current;
      const item = list?.children[Math.max(0,currentTurn(ms))] as HTMLElement | undefined;
      if (list && item) list.scrollTop += item.getBoundingClientRect().top - list.getBoundingClientRect().top;
    }
  }
  useEffect(() => {
    onJumpReady?.(jump);
  });
  const percent = (ms: number) => `${duration ? 100 * ms / duration : 0}%`;
  return <section className="ct" aria-label="Запись и расшифровка звонка">
    <div className="ct-player" ref={player}>
      <div className="ct-title"><h3><AudioLines size={18}/> Запись разговора</h3>
        {loaded.length > 0 && <span className="ct-audio-label"><i/> Аудиозапись</span>}
      </div>
      {(peaks.length > 0 || duration > 0) && <div className="ct-axis">
        <div className="ct-pins" aria-label="Метки на шкале">{pins.map((pin,i) => {
          const title = `${clock(pin.ms)} · ${pin.label}${pin.count > 1 ? ' (событий: ' + pin.count + ')' : ''}`;
          return <button key={i} type="button" aria-label={title} title={title} data-edge={pin.ms > duration*.91 ? "end" : undefined} style={{left:percent(pin.ms)}} onClick={() => jump(pin.ms,true)}><Flag size={12}/><span>{clock(pin.ms)}</span></button>;
        })}</div>
        <div className="ct-wavebox">
          {peaks.length > 0 && <Waveform peaks={peaks}/>}
          <div className="ct-elapsed" style={{clipPath: `inset(0 ${100 - (duration ? 100 * position / duration : 0)}% 0 0)`}}>{peaks.length > 0 && <Waveform peaks={peaks}/>}</div>
          <i className="ct-cursor" style={{left:percent(position)}} />
          <input type="range" aria-label="Позиция на шкале звонка" aria-valuetext={timestamp(position)} min={0} max={duration} step="1" value={position}
            onKeyDown={e => {if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') {e.preventDefault(); void move(Math.max(0,Math.min(duration,position+(e.key === 'ArrowRight' ? 1000 : -1000))),playing);}}}
            onPointerDown={e => {
              scrubbing.current = true;
              resumeAfterScrub.current = playing;
              e.currentTarget.setPointerCapture(e.pointerId);
              halt();
              setPlaying(false);
            }}
            onPointerUp={e => {
              if (!scrubbing.current) return;
              scrubbing.current = false;
              void move(Number(e.currentTarget.value),resumeAfterScrub.current);
            }}
            onPointerCancel={() => {scrubbing.current = false;}}
            onChange={e => {
              const ms = Number(e.target.value);
              if (scrubbing.current) setPosition(ms);
              else void move(ms,playing);
            }}/>
        </div>
        <div className="ct-ruler" aria-hidden="true">{[0,.25,.5,.75,1].map(f => <span key={f}>{clock(duration*f)}</span>)}</div>
      </div>}
      <div className="ct-controls">
        <button className="ct-play" type="button" disabled={!loaded.length} onClick={() => void move(playing && ctx.current ? Math.min(audioEnd,(ctx.current.currentTime-origin.current)*1000) : position >= audioEnd ? 0 : position, !playing)}>{playing ? <Pause size={16}/> : <Play size={16}/>} {playing ? 'Пауза' : 'Воспроизвести'}</button>
        <button className="skip-time" title="Назад на 5 секунд" aria-label="Назад на 5 секунд" disabled={!duration} onClick={() => void move(Math.max(0,position-5000),playing)}><RotateCcw/>5</button>
        <button className="skip-time" title="Вперёд на 5 секунд" aria-label="Вперёд на 5 секунд" disabled={!duration} onClick={() => void move(Math.min(duration,position+5000),playing)}><RotateCw/>5</button>
        <span className="ct-clock"><b>{clock(position)}</b> / {clock(duration)}</span>
      </div>
      {(loading || !loaded.length || loaded.length < clips.length + missing || notice) && <p className="ct-status" role="status">{loading ? 'Загружаем звук…' : !loaded.length ? (clips.length || missing ? 'Не удалось загрузить звук.' : 'Аудио не сохранялось.') : loaded.length < clips.length + missing ? 'Часть аудиодорожек недоступна.' : ''} {notice}</p>}
    </div>
    <h3 className="ct-subhead"><MessageSquareText size={18}/> Расшифровка <small>{turns.length}</small></h3>
    {!turns.length ? <p className="ct-status">Текст разговора не сохранён.</p> : <ol className="ct-transcript" ref={rows}>{turns.map((t,i) => <li key={i} aria-current={i === active ? 'true' : undefined}>
      <button className="ct-turn" type="button" disabled={t.ms === null} onClick={() => t.ms !== null && jump(t.ms)}>
        <span className="ct-time">{t.ms === null ? '—' : timestamp(t.ms)}</span>
        <span><strong>{roleName(t.role)}</strong>{t.note && <small> · {t.note}</small>}<span className="ct-utterance">{t.text}</span></span>
      </button>
    </li>)}</ol>}
    {loaded.length > 0 && <details className="ct-channels"><summary>Дорожки участников</summary>
      {Array.from(new Set(loaded.map(c => c.role))).map(role => <div className="ct-lane" key={role}>
        <span>{roleName(role)}</span><div className="ct-segments">{loaded.filter(c => c.role === role).map((c,i) =>
          <button key={i} style={{left:percent(c.start),width:percent(c.buffer.duration * 1000)}}
            title={roleName(role) + ' · ' + timestamp(c.start)} aria-label={roleName(role) + ' · ' + timestamp(c.start)} onClick={() => jump(c.start,true)} />)}</div>
      </div>)}
    </details>}
    <details className="ct-markers"><summary><ListMusic size={16}/> Метки событий и анализа <small>{markers.length}</small></summary>
      {!markers.length && <p>Меток нет.</p>}
      <ul>{markers.map((m,i) => <li key={i}><button type="button" disabled={!validTime(m.ms)} onClick={() => validTime(m.ms) && jump(m.ms,true)}>{validTime(m.ms) ? timestamp(m.ms) : '—'}</button><div><small>{m.kind}</small> <strong>{m.label}</strong>{m.detail && <p>{m.detail}</p>}</div></li>)}</ul>
    </details>
  </section>;
}
