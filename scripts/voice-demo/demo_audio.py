"""Audition three closed-loop calls through the production microphone pipeline on a virtual duplex device."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from demo_audio_cases import CASES, CONFIRM, FIRST_SEVEN, LAST_FOUR, GOODBYE, MODELS, SPEAKERS

SOURCE = Path(__file__).resolve().parents[2]
BASE = SOURCE / 'local-data' / 'voice-demo'
RATE, BLOCK = 16000, 320
sys.path.insert(0, str(SOURCE / 'voice-client' / 'src'))
sys.path.insert(0, str(SOURCE))


def run_tag(value):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]*', value):
        raise argparse.ArgumentTypeError('Use letters, digits, dashes or underscores for run tags.')
    return value


def cached_asr_model(name, **options):
    from gigaam import load_model
    # The pinned GigaAM loader reads local checkpoints and their sibling tokenizers directly.
    # Supplying a model name instead would allow a download if the cache is missing.
    weights = Path.home() / '.cache' / 'gigaam' / (name + '.ckpt')
    if not weights.is_file():
        raise FileNotFoundError(f'GigaAM checkpoint missing: {weights}')
    for head in ('raw', 'e2e'):
        tokenizer = weights.with_name(f'{name}_{head}_tokenizer.model')
        if not tokenizer.is_file():
            raise FileNotFoundError(f'GigaAM tokenizer missing: {tokenizer}')
    return load_model(str(weights), **options)


def cached_path(model, text):
    digest = hashlib.sha256(json.dumps([model, SPEAKERS['caller'], text], ensure_ascii=False).encode()).hexdigest()
    return BASE / 'caller' / (digest + '.wav')


def prep(names):
    from concurrent.futures import ThreadPoolExecutor
    import numpy as np
    from scipy.signal import resample_poly
    import soundfile as sf
    from cielink_asr.tts import ElevenTurboTTS
    def one(model):
        tts = ElevenTurboTTS(model=MODELS[model], speaker=SPEAKERS['caller'])
        try:
            phrases = [s for n in names for s in CASES[n]]
            if any(CONFIRM in CASES[n] for n in names):
                phrases.extend([FIRST_SEVEN,LAST_FOUR])
            for phrase in dict.fromkeys(phrases):
                path = cached_path(model, phrase)
                if path.is_file():
                    continue
                data = np.asarray(tts.synthesize(phrase), dtype='float32')
                clean = resample_poly(data, 2, 3).astype('float32')
                audible = np.flatnonzero(abs(clean) >= .004)
                if len(audible) < 320:
                    raise ValueError('Client voice yielded silent audio')
                # Keep 100 ms of natural breathing room at each edge.
                clean = clean[max(0, audible[0] - RATE//10):audible[-1] + RATE//10 + 1]
                path.parent.mkdir(parents=True, exist_ok=True)
                part = path.with_suffix('.part')
                sf.write(part, clean, RATE, format='WAV', subtype='PCM_16')
                part.replace(path)
                print('CALLER PCM', model, phrase, round(len(clean)/RATE,1), flush=True)
        finally:
            tts.close()
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(one, MODELS))


def run_voice(name, m, host, run_dir, silence_ms, cache_from=None):
    import numpy as np
    import soundfile as sf
    import sounddevice as sd
    import torch
    from cielink_asr import echo
    from cielink_asr.streaming import GigaAMEngine
    from cielink_asr.tts import ElevenTurboTTS
    torch.set_num_threads(3)
    torch.set_num_interop_threads(1)
    device = 'cuda' if torch.cuda.is_available() else 'cpu'
    engine = GigaAMEngine(device=device, model_loader=cached_asr_model if cache_from else None)
    warm = engine.new_session()
    warm.feed(torch.zeros(RATE, dtype=torch.float32))
    warm.finish()
    caller = 'flash' if m == 'turbo' else 'turbo'
    phrases = list(CASES[name])
    options = set(phrases) | ({FIRST_SEVEN,LAST_FOUR} if CONFIRM in phrases else set())
    audio = {s: sf.read(cached_path(caller, s), dtype='float32')[0] for s in options}
    run_dir.mkdir(parents=True, exist_ok=True)
    notes, turns, events = [], [], []
    state = {'turn': 0, 'sid': None, 'playback': None, 'cursor': 0, 'fault': None}

    class Playback(echo._InterruptiblePlayback):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            state['playback'] = self

    class Observed(echo._VoiceBackend):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            state['sid'] = self.capture.sid
            self.inputs = {}
        def receive_reply(self, on_progress=None):
            offset, reply = super().receive_reply(on_progress)
            transcript = self.inputs[offset]
            with sqlite3.connect(f'file:{run_dir.parent / "crm.db"}?mode=ro',uri=True) as crm:
                count=crm.execute('SELECT count(*) FROM crm_operations WHERE session_id=?',(state['sid'],)).fetchone()[0]
            turns.append(dict(asr=transcript, reply_id=reply[0], reply=reply[1], action=reply[2],crm_rows=count))
            state['turn'] = len(turns)
            return offset, reply
        def send(self, typ, **kw):
            if typ == 'final':
                self.inputs[kw['offset_ms']] = kw['text']
            if typ.startswith('playback_'):
                events.append(dict(type=typ, frame=state['cursor'], **kw))
            return super().send(typ, **kw)

    class Duplex:
        def __init__(self, *, callback, **kw):
            self.callback = callback
            self.stop = threading.Event()
        def __enter__(self):
            self.thread = threading.Thread(target=self.pump, daemon=True)
            self.thread.start()
            return self
        def __exit__(self, *exc):
            self.stop.set()
            self.thread.join(3)
        def pump(self):
            try:
                self.frames()
            except BaseException as e:
                state['fault'] = type(e).__name__ + ': ' + str(e)
                import _thread
                _thread.interrupt_main()
                # Wake Queue.get in the device consumer on Windows, then let its finally block
                # close the socket, upload the two tracks, and record the failed trace.
                blank = np.zeros((BLOCK, 1), dtype='float32')
                while not self.stop.wait(.02):
                    now = time.monotonic()
                    clock = SimpleNamespace(currentTime=now,inputBufferAdcTime=now,outputBufferDacTime=now)
                    self.callback(blank,blank.copy(),BLOCK,clock,None)
        def frames(self):
            import _thread
            tick = time.monotonic()
            prev_turn = -1
            active_start = None
            sent_on = -1
            first_output = None
            last_output = None
            candidate_end = None
            frame = 0
            pending = np.empty(0, dtype='float32')
            while not self.stop.is_set():
                wait = tick - time.monotonic()
                if wait > 0:
                    time.sleep(wait)
                now = time.monotonic()
                tick = max(tick + .020, now)
                turn = state['turn']
                if turn != prev_turn:
                    first_output = last_output = candidate_end = None
                    prev_turn = turn
                    active_start = frame
                playback = state['playback']
                playing = playback.speaking.is_set()
                if first_output is not None and not playing and candidate_end is None:
                    candidate_end = frame
                interrupt = name == 'move' and turn == 1
                enter = (first_output is not None and playing and frame-first_output >= RATE*1.5) if interrupt else (
                         candidate_end is not None and frame-candidate_end >= RATE*.26)
                if sent_on != turn and turn < len(phrases) and enter:
                    if phrases[turn] == CONFIRM and turn:
                        answer = turns[-1]['reply'].casefold()
                        if 'первые семь' in answer and FIRST_SEVEN not in phrases:
                            phrases.insert(turn,FIRST_SEVEN)
                        elif 'последние четыре' in answer and LAST_FOUR not in phrases:
                            phrases.insert(turn,LAST_FOUR)
                        elif 'заканчивается на 4, 5, 6, 7' not in answer:
                            # The caller withholds confirmation of an incorrect or missing readback.
                            phrases[turn:] = [GOODBYE]
                    notes.append(dict(turn=turn, phrase=phrases[turn], frame=frame, interrupt_requested=interrupt))
                    pending = audio[phrases[turn]]
                    sent_on = turn
                if frame-active_start > RATE*65:
                    raise RuntimeError('No response or caller progress for 65 seconds on turn ' + str(turn))
                if state.get('cache_miss'):
                    raise RuntimeError('No exact operator recording: '+state['cache_miss'])
                if (turn >= len(phrases) and candidate_end is not None and frame-candidate_end > RATE):
                    if not turns or turns[-1]['action'] != 'hangup':
                        state['fault'] = 'Scenario exhausted and agent did not hang up'
                    _thread.interrupt_main()
                    return
                inp = np.zeros((BLOCK,1), dtype='float32')
                count = min(len(pending), BLOCK)
                inp[:count,0] = pending[:count]
                pending = pending[count:]
                out = np.zeros_like(inp)
                clock = SimpleNamespace(currentTime=now, inputBufferAdcTime=now, outputBufferDacTime=now)
                self.callback(inp, out, BLOCK, clock, None)
                if np.any(np.abs(out[:,0]) >= .001):
                    if first_output is None:
                        first_output = frame
                    last_output = frame
                state['cursor'] = frame + BLOCK
                frame += BLOCK

    if cache_from:
        from recorded_pcm import RecordedPCM
        voice=RecordedPCM(BASE/cache_from,name,m,state)
    else:
        voice = ElevenTurboTTS(model=MODELS[m], speaker=SPEAKERS['agent'])
    try:
        with patch.object(sd, 'Stream', Duplex), patch.object(echo, '_InterruptiblePlayback', Playback), patch.object(echo,'_VoiceBackend',Observed):
            try:
                echo._run_live_conversation(sample_rate=RATE, engine=engine, synthesizer=voice, llm=None,
                    system_prompt='', silence_ms=silence_ms, threshold=.012, voice_url='ws://' + host + '/ws/voice',
                    record_review=True, fallback_tts=None, tts_engine=MODELS[m])
            except KeyboardInterrupt:
                if not state['fault']:
                    raise
    finally:
        voice.close()
        summary = dict(scenario=name, operator=m, caller=caller, silence_ms=silence_ms, notes=notes, turns=turns,
                       sid=state['sid'], fault=state['fault'], events=events,
                       transport='cached' if cache_from else 'live', pcm_sources=getattr(voice,'used',[]))
        (run_dir/'trace.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf8')
    if state['fault']:
        raise RuntimeError(state['fault'])


def invoke(args):
    default_python = SOURCE / 'voice-client' / '.venv' / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
    voice_python = Path(os.environ.get('CIELINK_VOICE_PYTHON') or default_python)
    if not voice_python.is_file():
        raise SystemExit('Install the voice-client environment or set CIELINK_VOICE_PYTHON.')
    env = {name: os.environ[name] for name in os.environ
           if not any(marker in name.upper() for marker in ('KEY', 'TOKEN', 'PASSWORD', 'SECRET', 'COOKIE'))}
    env.update(PYTHONUTF8='1', PYTHONIOENCODING='utf-8', HF_HUB_OFFLINE='1')
    if args.live:
        env['ELEVENLABS_API_KEY'] = os.environ['ELEVENLABS_API_KEY']
    voicecmd = [str(voice_python), '-u', str(Path(__file__).resolve())]
    names = args.names.split(',')
    root = BASE / args.tag
    if args.mode != 'prepare' and root.exists():
        raise SystemExit(f'Run directory already exists. Choose another --tag: {root}')
    if args.mode in ('prepare', 'all'):
        subprocess.run([*voicecmd, 'worker-prepare', '--live', '--names', args.names], env=env, check=True)
    if args.mode == 'prepare':
        return
    from concurrent.futures import ThreadPoolExecutor
    from cielink.replay import server
    if args.cache_from and not (BASE / args.cache_from).is_dir():
        raise SystemExit(f'Local PCM source run missing: {BASE / args.cache_from}')
    root.mkdir(exist_ok=False, parents=True)
    os.environ.update(CIELINK_DEMO_ADDRESS_DB=str(root/'addresses.sqlite3'),
                      CIELINK_RECORDINGS_DIR=str(root/'recordings'), CIELINK_CALL_ANALYSIS='0',
                      CIELINK_LIVE_ADVISOR='0', CIELINK_ALLOW_RAW_RECORDINGS='1',
                      CIELINK_LLM_PROVIDER=args.provider)
    with server('speculative', root) as host:
        def run(pair):
            n, model = pair
            folder = root/(n+'-'+model)
            folder.mkdir()
            with (folder/'console.log').open('w', encoding='utf-8') as log:
                result = subprocess.run([*voicecmd,'worker-call','--names',n,'--model',model,'--host',host,
                                  '--folder',str(folder),'--silence-ms',str(args.silence_ms),
                                  *(['--cache-from',args.cache_from] if args.cache_from else ['--live'])], stdout=log,stderr=subprocess.STDOUT,env=env,timeout=360)
            print('FINISHED', n, model, result.returncode, flush=True)
            return result.returncode
        pairs = [(n,m) for m in args.model.split(',') for n in names]
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            rc = list(pool.map(run,pairs))
    if any(rc):
        raise SystemExit(1)


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('mode', choices=('prepare','calls','all','worker-prepare','worker-call'),
                   metavar='{prepare,calls,all}', help='prepare caller audio, run calls, or do both')
    p.add_argument('--names', default='family,move,correction', help='comma-separated scenarios')
    p.add_argument('--model', default='turbo,flash', help='comma-separated operator voices: turbo,flash')
    p.add_argument('--tag', default='first', type=run_tag, help='new local run directory')
    p.add_argument('--host',help=argparse.SUPPRESS)
    p.add_argument('--folder',type=Path,help=argparse.SUPPRESS)
    p.add_argument('--jobs',type=int,default=2)
    p.add_argument('--silence-ms',type=int,default=1200)
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument('--cache-from', type=run_tag, help='reuse matching completed PCM segments from a previous local run')
    source.add_argument('--live', action='store_true', help='allow ElevenLabs synthesis using ELEVENLABS_API_KEY')
    p.add_argument('--provider', choices=('rules', 'polza'), default='rules', help='conversation backend (default: local rules)')
    if len(sys.argv) == 1:
        p.print_help()
        sys.exit()
    cfg = p.parse_args()
    if any(n not in CASES for n in cfg.names.split(',')) or any(m not in MODELS for m in cfg.model.split(',')):
        p.error('Unknown scenario or operator model')
    if len(set(cfg.names.split(','))) != len(cfg.names.split(',')) or len(set(cfg.model.split(','))) != len(cfg.model.split(',')):
        p.error('Each scenario and operator model may be listed only once')
    if cfg.live and not os.environ.get('ELEVENLABS_API_KEY', '').strip():
        p.error('--live requires ELEVENLABS_API_KEY in the environment')
    if cfg.provider == 'polza' and (not cfg.live or not (os.getenv('POLZA_API_KEY') or os.getenv('CIELINK_ADVISOR_POLZA_API_KEY'))):
        p.error('--provider polza requires --live and an explicit Polza key in the environment')
    if cfg.cache_from and cfg.mode not in ('calls','worker-call'):
        p.error('--cache-from uses existing audio; choose calls')
    if cfg.silence_ms<=0 or cfg.jobs<=0:
        p.error('--silence-ms and --jobs must be positive')
    if cfg.mode == 'worker-prepare':
        prep(cfg.names.split(','))
    elif cfg.mode == 'worker-call':
        if (not cfg.host or not re.fullmatch(r'127\.0\.0\.1:\d+', cfg.host)
                or cfg.folder is None or not cfg.folder.resolve().is_relative_to(BASE)
                or cfg.names not in CASES or cfg.model not in MODELS):
            p.error('Internal worker expects a loopback host, local run folder and one scenario/model')
        run_voice(cfg.names,cfg.model,cfg.host,cfg.folder,cfg.silence_ms,cfg.cache_from)
    else:
        invoke(cfg)
