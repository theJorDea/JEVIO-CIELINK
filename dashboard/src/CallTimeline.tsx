import { useEffect, useMemo, useRef, useState } from 'react';
import type { CSSProperties, KeyboardEvent, PointerEvent, ReactNode } from 'react';
import type { SessionDetail, Analysis } from './sessions';
import { markerLanes, playbackPosition, segmentAt, timestamp, trackPeaks, transcript, validTime } from './callTimelineModel';
import { AudioLines, Headphones, MessageSquareText, Pause, Play, RotateCcw, RotateCw } from 'lucide-react';
import { Waveform } from './Waveform';
import { duration as clock } from './journal';
import './CallTimeline.css';

export type TimelineJump = (ms: number, reveal?: boolean) => void;
type Props = { session: SessionDetail; analysis?: Analysis; analysisPanel?: ReactNode; callDetails?: ReactNode; onJumpReady?: (jump: TimelineJump) => void };
type Clip = { role: string; url: string; start: number };
type Loaded = Clip & { buffer: AudioBuffer };
const roleName = (role: string) => ['caller', 'customer', 'user'].includes(role) ? 'Клиент' : ['assistant','agent'].includes(role) ? 'Ассистент' : role;

export function CallTimeline(props: Props) {
  const tracks = props.session.tracks ?? [];
  const clips = tracks.flatMap(t => validTime(t.start_ms) && t.visible !== false && t.url?.trim() && t.status !== 'failed' && t.status !== 'pending'
    ? [{ role: t.role, start: t.start_ms, url: t.url.trim() }] : []);
  // A polling refresh must not restart unchanged audio, but switching calls must release it.
  return <Review key={JSON.stringify([props.session.id, clips])} {...props} clips={clips} missing={tracks.length - clips.length} />;
}

function Review({ session, analysis, analysisPanel, callDetails, onJumpReady, clips: initialClips, missing }: Props & { clips: Clip[]; missing: number }) {
  const [clips] = useState(initialClips);
  const [loaded, setLoaded] = useState<Loaded[]>([]);
  const [loading, setLoading] = useState(clips.length > 0);
  const [notice, setNotice] = useState('');
  const [playing, setPlaying] = useState(false);
  const [rate, setRate] = useState(1);
  const [position, setPosition] = useState(0);
  const [selectedMarker, setSelectedMarker] = useState<number | null>(null);
  const [solo, setSolo] = useState<string | null>(null);
  const player = useRef<HTMLDivElement>(null);
  const [playerWidth, setPlayerWidth] = useState(900);
  const [selection, setSelection] = useState<{ start: number; end: number } | null>(null);
  const gesture = useRef<{ x: number; start: number; wasPlaying: boolean; dragged: boolean } | null>(null);
  useEffect(() => {
    if (!player.current) return;
    const resize = new ResizeObserver(([entry]) => setPlayerWidth(entry.contentRect.width));
    resize.observe(player.current);
    return () => resize.disconnect();
  }, []);
  const ctx = useRef<AudioContext | null>(null);
  const sources = useRef<AudioBufferSourceNode[]>([]);
  const origin = useRef({ time: 0, ms: 0, rate: 1 });
  const generation = useRef(0);
  const frame = useRef(0);
  const rows = useRef<HTMLOListElement>(null);
  const turns = useMemo(() => transcript(session.events ?? []), [session.events]);
  const eventEnd = useMemo(() => (session.events ?? []).reduce(
    (end, event) => validTime(event.offset_ms) ? Math.max(end, event.offset_ms) : end, 0), [session.events]);
  const audioEnd = loaded.reduce((end,c) => Math.max(end,c.start + c.buffer.duration * 1000), 0);
  const duration = Math.max(audioEnd, session.duration_ms ?? 0, eventEnd);
  const bins = Math.max(48, Math.min(320, Math.floor(playerWidth / 3.8)));
  const signals = useMemo(() => trackPeaks(loaded, duration, bins), [loaded, duration, bins]);
  const peaks = solo ? signals.channels.get(solo) ?? signals.mix : signals.mix;
  const pins = useMemo(() => markerLanes(analysis?.status === 'complete' ? analysis.findings ?? [] : [],
    duration, Math.max(0, playerWidth - 32)), [analysis, duration, playerWidth]);
  const selected = pins.find(({ finding }) => finding.offset_ms === selectedMarker)?.finding;
  const pinRows = pins.reduce((count, pin) => Math.max(count, pin.lane + 1), 0);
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

  function nowPosition(end = selection?.end ?? audioEnd) {
    const start = origin.current;
    return ctx.current && playing ? playbackPosition(start.ms, ctx.current.currentTime - start.time, start.rate, end) : position;
  }

  async function move(ms: number, play: boolean, role = solo, stopAt = audioEnd, speed = rate) {
    halt();
    setPosition(ms);
    setPlaying(false);
    const audio = ctx.current;
    const end = Math.min(stopAt, audioEnd);
    if (!play || !audio || ms >= end) return;
    const token = generation.current;
    try {
      await audio.resume();
      if (token !== generation.current) return;
      const now = audio.currentTime;
      for (const c of loaded) {
        if (role && role !== c.role) continue;
        const when = segmentAt(c.start, c.buffer.duration, ms, speed);
        if (!when) continue;
        const playFor = Math.min(c.buffer.duration - when.offset, (end - Math.max(ms, c.start)) / 1000);
        if (playFor <= 0) continue;
        const node = audio.createBufferSource();
        node.buffer = c.buffer;
        node.playbackRate.value = speed;
        node.connect(audio.destination);
        node.start(now + when.delay, when.offset, playFor);
        sources.current.push(node);
      }
      origin.current = { time: now, ms, rate: speed };
      setPlaying(true);
      setNotice('');
      const tick = () => {
        const p = playbackPosition(ms, audio.currentTime - now, speed, end);
        setPosition(p);
        if (p >= end) { halt(); setPlaying(false); }
        else frame.current = requestAnimationFrame(tick);
      };
      tick();
    } catch { if (token === generation.current) { halt(); setPlaying(false); setNotice('Не удалось начать воспроизведение.'); } }
  }
  function jump(ms: number, reveal = false) {
    seek(ms);
    if (reveal) {
      const exactCaller = turns.findIndex(turn => turn.role === 'caller' && turn.ms === ms);
      const item = rows.current?.children[exactCaller >= 0 ? exactCaller : currentTurn(ms)];
      item?.querySelector('button')?.focus({preventScroll: true});
      item?.scrollIntoView({
        block: 'nearest',
        behavior: matchMedia('(prefers-reduced-motion: reduce)').matches ? 'instant' : 'smooth',
      });
    }
  }
  useEffect(() => {
    onJumpReady?.(jump);
  });
  const percent = (ms: number) => `${duration ? 100 * ms / duration : 0}%`;
  function seek(ms: number, play = playing) {
    const target = Math.max(0, Math.min(duration, ms));
    const withinSelection = selection && target >= selection.start && target < selection.end;
    if (!withinSelection) setSelection(null);
    void move(target, play, solo, withinSelection ? selection.end : audioEnd);
  }

  function togglePlayback() {
    if (playing && ctx.current) {
      void move(nowPosition(), false);
      return;
    }
    const start = selection
      ? position < selection.start || position >= selection.end ? selection.start : position
      : position >= audioEnd ? 0 : position;
    void move(start, true, solo, selection?.end ?? audioEnd);
  }

  function onPlayerKey(event: KeyboardEvent<HTMLDivElement>) {
    const element = event.target as HTMLElement;
    if (event.altKey || event.ctrlKey || event.metaKey || element.isContentEditable) return;
    if (element.closest('textarea,select,input:not([type=range])')) return;
    const action = element.closest('button:not(.ct-play),summary');
    if (event.key === ' ' && !action && loaded.length) {
      event.preventDefault();
      if (!event.repeat) togglePlayback();
    }
    if (event.key === 'ArrowLeft' || event.key === 'ArrowRight') {
      event.preventDefault();
      seek(position + (event.key === 'ArrowRight' ? 5000 : -5000));
    }
  }

  function pointerTime(event: PointerEvent<HTMLInputElement>) {
    const bounds = event.currentTarget.getBoundingClientRect();
    return Math.round(duration * Math.max(0, Math.min(1, (event.clientX - bounds.left) / bounds.width)));
  }

  function waveInput(label: string) {
    return <input type="range" aria-label={label} aria-valuetext={timestamp(position)}
      min={0} max={Math.ceil(duration)} step={1} value={Math.round(position)}
      onChange={event => seek(Number(event.target.value))}
      onPointerDown={event => {
        if (event.button !== 0 || !event.isPrimary) return;
        event.preventDefault();
        event.currentTarget.focus({ preventScroll: true });
        event.currentTarget.setPointerCapture(event.pointerId);
        gesture.current = { x: event.clientX, start: pointerTime(event), wasPlaying: playing, dragged: false };
      }}
      onPointerMove={event => {
        const drag = gesture.current;
        if (!drag || !event.currentTarget.hasPointerCapture(event.pointerId)) return;
        if (!drag.dragged) {
          if (Math.abs(event.clientX - drag.x) < 5) return;
          drag.dragged = true;
          halt();
          setPlaying(false);
        }
        const time = pointerTime(event);
        setSelection({ start: Math.min(drag.start, time), end: Math.max(drag.start, time) });
        setPosition(time);
      }}
      onPointerUp={event => {
        const drag = gesture.current;
        if (!drag || !event.currentTarget.hasPointerCapture(event.pointerId)) return;
        gesture.current = null;
        const time = pointerTime(event);
        if (!drag.dragged || time === drag.start) {
          seek(time, drag.wasPlaying);
          return;
        }
        const range = { start: Math.min(drag.start, time), end: Math.max(drag.start, time) };
        setSelection(range);
        void move(range.start, false);
      }}
      onPointerCancel={() => { gesture.current = null; }}
      onLostPointerCapture={() => { gesture.current = null; }}/>;
  }

  function waveOverlay(label: string) {
    return <>
      {selection && <span className="ct-selection" aria-hidden="true"
        style={{ left: percent(selection.start), width: percent(selection.end - selection.start) }}/>}
      {waveInput(label)}
      <i className="ct-cursor" style={{ left: percent(position) }}/>
    </>;
  }

  return <section className="ct" aria-label="Запись и расшифровка звонка">
    <div className="ct-player" ref={player} onKeyDown={onPlayerKey}>
      <div className="ct-title"><h3><AudioLines size={18}/> Запись разговора</h3></div>
      {duration > 0 && <div className="ct-axis">
        {pinRows > 0 && <div className="ct-pins" role="group" aria-label="Ключевые моменты разговора" style={{height: pinRows * 34}}>
          {pins.map(({ finding, lane }) => {
            const { offset_ms: ms, label, detail, severity = 'neutral' } = finding;
            const id = 'finding-' + session.id + '-' + ms + '-' + lane;
            const style = { '--pin-x': percent(ms), top: lane * 34 } as CSSProperties;
            return <div className="ct-pin" key={id} style={style} data-severity={severity}>
              <button type="button" aria-label={timestamp(ms) + ' · ' + label} aria-describedby={id}
                aria-pressed={selectedMarker === ms}
                onClick={() => {
                  setSelectedMarker(selectedMarker === ms ? null : ms);
                  seek(ms);
                }}><span aria-hidden="true" /></button>
              <div className="ct-tooltip" id={id} role="tooltip">
                <strong>{label}</strong><p>{detail}</p>
              </div>
            </div>;
          })}
        </div>}
        <div className="ct-wavebox">
          {!!loaded.length && <Waveform peaks={peaks}/>}
          <div className="ct-elapsed" style={{clipPath: `inset(0 ${100 - 100 * position / duration}% 0 0)`}}>{!!loaded.length && <Waveform peaks={peaks}/>}</div>
          {waveOverlay('Позиция на шкале звонка')}
        </div>
        <div className="ct-ruler" aria-hidden="true">{[0,.25,.5,.75,1].map(f => <span key={f}>{clock(duration*f)}</span>)}</div>
      </div>}
      {selected && <div className="ct-marker-note" data-severity={selected.severity ?? 'neutral'}>
        <strong>{selected.label}</strong>
        <p>{selected.detail}</p>
      </div>}
      <div className="ct-controls" role="group" aria-label="Управление записью">
        <button className="skip-time" title="Назад на 5 секунд" aria-label="Назад на 5 секунд" disabled={!duration} onClick={() => seek(position - 5000)}><RotateCcw/>5</button>
        <button className="ct-play" type="button" aria-label={playing ? 'Пауза' : 'Воспроизвести'} title={playing ? 'Пауза' : 'Воспроизвести'} disabled={!loaded.length} onClick={togglePlayback}>{playing ? <Pause size={16}/> : <Play size={16}/>}</button>
        <button className="skip-time" title="Вперёд на 5 секунд" aria-label="Вперёд на 5 секунд" disabled={!duration} onClick={() => seek(position + 5000)}><RotateCw/>5</button>
        <div className="ct-speeds" role="group" aria-label="Скорость воспроизведения">
          {[0.5, 1, 1.5, 2, 3].map(speed => <button key={speed} type="button" aria-pressed={rate === speed}
            disabled={!loaded.length} onClick={() => {
              if (speed === rate) return;
              setRate(speed);
              if (playing) void move(nowPosition(), true, solo, selection?.end ?? audioEnd, speed);
            }}>{speed}×</button>)}
        </div>
        {selection && <div className="ct-range">
          <span>{timestamp(selection.start)} — {timestamp(selection.end)}</span>
          <button type="button" disabled={!loaded.length || selection.start >= audioEnd}
            onClick={() => void move(selection.start, true, solo, selection.end)}>Прослушать отрезок</button>
          <button type="button" onClick={() => { halt(); setPlaying(false); setSelection(null); }}>Снять выделение</button>
        </div>}
        <span className="ct-clock"><b>{clock(position)}</b> / {clock(duration)}</span>
      </div>
      {(loading || !loaded.length || loaded.length < clips.length + missing || notice) && <p className="ct-status" role="status">{loading ? 'Загружаем звук…' : !loaded.length ? (clips.length || missing ? 'Не удалось загрузить звук.' : 'Аудио не сохранялось.') : loaded.length < clips.length + missing ? 'Часть аудиодорожек недоступна.' : ''} {notice}</p>}
      {signals.channels.size > 0 && <details className="ct-channels"><summary>Дорожки участников</summary>
        {[...signals.channels].map(([role, signal]) => <div className="ct-lane" key={role}
          data-side={roleName(role) === 'Клиент' ? 'caller' : 'agent'} data-muted={solo !== null && solo !== role}>
          <button type="button" className="ct-solo" aria-label={'Прослушать отдельно: ' + roleName(role)}
            aria-pressed={solo === role} onClick={() => {
              const next = solo === role ? null : role;
              setSolo(next);
              void move(nowPosition(), playing, next, selection?.end ?? audioEnd);
            }}><Headphones size={14}/>{roleName(role)}</button>
          <div className="ct-lane-wave"><Waveform peaks={signal}/>{waveOverlay('Позиция на дорожке: ' + roleName(role))}</div>
        </div>)}
      </details>}
    </div>
    {callDetails}
    <h3 className="ct-subhead"><MessageSquareText size={18}/> Расшифровка <small>{turns.length}</small></h3>
    {!turns.length ? <p className="ct-status">Текст разговора не сохранён.</p> : <ol className="ct-transcript" ref={rows}>{turns.map((t,i) => <li key={i} aria-current={i === active ? 'true' : undefined}>
      <button className="ct-turn" type="button" disabled={t.ms === null} onClick={() => t.ms !== null && jump(t.ms)}>
        <span className="ct-time">{t.ms === null ? '—' : timestamp(t.ms)}</span>
        <span className="ct-speech"><strong>{roleName(t.role)}</strong>{t.note && <small> · {t.note}</small>}<span className="ct-utterance">{t.text}</span></span>
      </button>
    </li>)}</ol>}
    {analysisPanel}
  </section>;
}
