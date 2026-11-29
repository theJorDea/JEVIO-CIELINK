"""Compare time to playable PCM on the same synthetic Russian replies."""
import argparse
import json
import math
from pathlib import Path
from statistics import median
from threading import Event
from time import perf_counter

from .env import load_project_env
from .tts import ELEVEN_MODELS, ElevenTurboTTS, SileroTTS

TEXTS = (
    'Здравствуйте! Назовите улицу и номер дома, чтобы я проверил подключение.',
    'Понял, второй корпус. Уточню доступность интернета именно по этому адресу.',
    'В первые три месяца интернет стоит семьсот рублей. После акции плата составит девятьсот рублей в месяц.',
)


def measure(tts, text):
    start = perf_counter()
    if hasattr(tts, 'stream'):
        first = None
        frames = 0
        for chunk in tts.stream(text, Event()):
            if len(chunk):
                if first is None:
                    first = (perf_counter() - start) * 1000
                frames += len(chunk)
    else:
        frames = len(tts.synthesize(text))
        first = (perf_counter() - start) * 1000
    if not frames:
        raise RuntimeError('TTS returned no audio')
    return {
        'first_pcm_ms': round(first, 2),
        'total_ms': round((perf_counter() - start) * 1000, 2),
        'audio_ms': round(frames * 1000 / tts.sample_rate, 2),
    }


def benchmark(tts, runs):
    cold = measure(tts, TEXTS[0])
    warm = [dict(phrase=index, **measure(tts, text))
            for _ in range(runs) for index, text in enumerate(TEXTS, 1)]
    values = sorted(row['first_pcm_ms'] for row in warm)
    return {
        'first_request': cold,
        'runs': warm,
        'median_first_pcm_ms': round(median(values), 2),
        'p95_first_pcm_ms': values[math.ceil(len(values) * .95) - 1],
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--engine', action='append', choices=('silero', *ELEVEN_MODELS))
    parser.add_argument('--runs', type=int, default=5, help='iterations over each of the three phrases after warm-up')
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if not 1 <= args.runs <= 50:
        parser.error('--runs must be between 1 and 50')
    load_project_env()
    engines = args.engine or ['silero', 'eleven-v4-turbo']
    results = {}
    for engine in dict.fromkeys(engines):
        start = perf_counter()
        tts = None
        try:
            if engine == 'silero':
                tts = SileroTTS.from_cache(sample_rate=24_000)
                if tts is None:
                    raise RuntimeError('Silero V5 was not found in the local Torch cache')
            else:
                tts = ElevenTurboTTS(model=engine)
            load_ms = round((perf_counter() - start) * 1000, 2)
            results[engine] = {
                'status': 'ok', 'load_ms': load_ms, 'sample_rate': tts.sample_rate, **benchmark(tts, args.runs),
            }
        except Exception as exc:
            # No credentials or request bodies in the report or stdout.
            message = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
            results[engine] = {'status': 'unavailable', 'reason': message}
        finally:
            if isinstance(tts, ElevenTurboTTS):
                tts.close()
    report = json.dumps(results, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(report + '\n', encoding='utf-8')
    print(report)
    return 0 if all(row['status'] == 'ok' for row in results.values()) else 1


if __name__ == '__main__':
    raise SystemExit(main())
