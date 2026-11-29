"""Local Russian speech synthesis adapters."""

from __future__ import annotations

import importlib.util
import filecmp
import json
import os
import shutil
import sys
import warnings
from pathlib import Path
from threading import Event
from urllib.parse import quote
from typing import Any, Callable


ELEVEN_MODELS = {
    'eleven-v4-turbo': 'eleven_v4_turbo',
    'eleven-flash-v2.5': 'eleven_flash_v2_5',
}
DEMO_VOICE = 'EXAVITQu4vr4xnSDxMaL'  # Sarah


class _ElevenBusy(RuntimeError):
    pass


class ElevenTurboTTS:
    sample_rate = 24_000

    def __init__(self, *, speaker: str | None = None, model: str = 'eleven-v4-turbo') -> None:
        import httpx

        key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
        if not key:
            raise ValueError("Set ELEVENLABS_API_KEY to use ElevenLabs")
        self.speaker = speaker or os.environ.get("ELEVENLABS_VOICE_ID") or DEMO_VOICE
        self.model_id = ELEVEN_MODELS[model]
        self._client = httpx.Client(
            base_url="https://api.elevenlabs.io", timeout=httpx.Timeout(8, connect=2.8),
            headers={"xi-api-key": key, "Accept": "audio/pcm", "User-Agent": "cielink-voice-client/0.1"},
            limits=httpx.Limits(max_connections=4, max_keepalive_connections=2, keepalive_expiry=60),
        )
        self._unavailable: str | None = None

    def close(self) -> None:
        self._client.close()

    def stream(self, text: str, cancel: Event):
        import httpx

        try:
            yield from self._stream_once(text, cancel)
        except (_ElevenBusy, httpx.ConnectTimeout, httpx.ConnectError) as error:
            # A connection/handshake failure precedes the response. Retrying a
            # partially played response would repeat audio and falsify delivery.
            delay = .45 if isinstance(error, _ElevenBusy) else .08
            if not cancel.wait(delay):
                yield from self._stream_once(text, cancel)

    def _stream_once(self, text: str, cancel: Event):
        import numpy as np

        if self._unavailable:
            raise RuntimeError(self._unavailable)

        if cancel.is_set():
            return
        endpoint = f"/v1/text-to-speech/{quote(self.speaker, safe='')}/stream"
        # Keep regular chunks aligned with the 20 ms playback frames.
        block_bytes = self.sample_rate * 80 // 1000 * 2
        pending = bytearray()
        payload = {"text": text, "model_id": self.model_id, "language_code": "ru"}
        if self.speaker == DEMO_VOICE:
            payload["voice_settings"] = {"stability": 0.38, "similarity_boost": 0.75}
        with self._client.stream(
            "POST", endpoint, params={"output_format": "pcm_24000"},
            json=payload,
        ) as response:
            content_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if content_type not in ("audio/pcm", "audio/x-pcm", "application/octet-stream"):
                preview = next(response.iter_bytes(), b"")[:2048].decode("utf-8", "replace")
                if "Access restricted" in preview or "restrict access" in preview:
                    self._unavailable = (
                        "ElevenLabs access is restricted in this region. "
                        "Use a supported network region or a local TTS engine."
                    )
                    raise RuntimeError(self._unavailable)
                try:
                    detail = json.loads(preview).get('detail')
                    code = detail.get('status') if isinstance(detail, dict) else None
                except (ValueError, AttributeError):
                    code = None
                if code == 'too_many_concurrent_requests' and response.status_code == 429:
                    raise _ElevenBusy('ElevenLabs: too_many_concurrent_requests')
                if isinstance(code, str) and code.isidentifier() and len(code) < 64:
                    raise RuntimeError(f'ElevenLabs HTTP {response.status_code}: {code}')
                response.raise_for_status()
                raise RuntimeError(
                    f"ElevenLabs returned {content_type or 'unknown content'} instead of PCM"
                )
            response.raise_for_status()
            for chunk in response.iter_bytes():
                if cancel.is_set():
                    return
                pending.extend(chunk)
                while len(pending) >= block_bytes and not cancel.is_set():
                    yield np.frombuffer(bytes(pending[:block_bytes]), dtype="<i2").astype("float32") / 32768
                    del pending[:block_bytes]
            if pending and not cancel.is_set():
                if len(pending) % 2:
                    raise RuntimeError("ElevenLabs returned an incomplete PCM sample")
                yield np.frombuffer(bytes(pending), dtype="<i2").astype("float32") / 32768

    def synthesize(self, text: str):
        import numpy as np

        chunks = list(self.stream(text, Event()))
        if not chunks:
            raise RuntimeError("ElevenLabs returned no audio")
        return np.concatenate(chunks)


class SileroTTS:
    def __init__(
        self,
        *,
        speaker: str = "baya",
        sample_rate: int = 8_000,
        model_loader: Callable[..., Any] | None = None,
    ) -> None:
        if model_loader is None:
            try:
                import torch
            except ImportError as exc:
                raise RuntimeError(
                    "PyTorch is required for Silero TTS. Install CIELINK ASR dependencies."
                ) from exc
            model_loader = lambda: torch.hub.load(
                repo_or_dir="snakers4/silero-models",
                model="silero_tts",
                language="ru",
                speaker="v5_ru",
            )[0]

        self._model = model_loader()
        self.speaker = speaker
        self.sample_rate = sample_rate

    @classmethod
    def from_cache(cls, *, speaker: str = "baya", sample_rate: int = 8_000) -> SileroTTS | None:
        import torch

        package = Path(torch.hub.get_dir()) / "snakers4_silero-models_master/src/silero/model/v5_ru.pt"
        if not package.is_file():
            return None
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r"TypedStorage is deprecated.*",
                                    category=UserWarning, module=r"torch\.package\.package_importer")
            model = torch.package.PackageImporter(str(package)).load_pickle("tts_models", "model")
        return cls(model_loader=lambda: model, speaker=speaker, sample_rate=sample_rate)

    def synthesize(self, text: str) -> Any:
        if not text.strip():
            raise ValueError("Text to synthesize must not be empty")
        return self._model.apply_tts(
            text=text,
            speaker=self.speaker,
            sample_rate=self.sample_rate,
        )


class KokoroTTS:
    """Kokoro-RU 82M with Russian stress-aware grapheme-to-phoneme conversion."""

    repo_id = "zaakirio/kokoro-ru"

    def __init__(self, *, speaker: str = "sveta", device: str = "cpu") -> None:
        try:
            import numpy as np
            import onnxruntime as ort
            from huggingface_hub import hf_hub_download, snapshot_download
        except ImportError as exc:
            raise RuntimeError(
                "Kokoro TTS dependencies are missing. Install with "
                "`pip install -e '.[asr,voice-test]'`."
            ) from exc

        if speaker not in {"sveta", "masha", "dima"}:
            raise ValueError("Kokoro-RU speaker must be sveta, masha, or dima")

        model_dir = snapshot_download(
            repo_id=self.repo_id,
            allow_patterns=[
                "kokoro-config.json",
                "ru_g2p.py",
                "espeak-data/ru_dict",
                f"onnx/model{'_dima' if speaker == 'dima' else ''}_quantized.onnx",
                f"voices/{speaker}.bin",
            ],
        )
        try:
            import espeakng_loader
            from phonemizer.backend.espeak.wrapper import EspeakWrapper
        except ImportError as exc:
            raise RuntimeError(
                "Kokoro's eSpeak runtime is missing. Reinstall with "
                "`pip install -e '.[asr,voice-test]'`."
            ) from exc

        # Keep the DLL search handle alive for the lifetime of the TTS adapter.
        if hasattr(os, "add_dll_directory"):
            self._espeak_dll_directory = os.add_dll_directory(
                str(Path(espeakng_loader.get_library_path()).parent)
            )
        EspeakWrapper.set_library(espeakng_loader.get_library_path())

        # The model's custom ru_dict is paired with its own espeak build. The
        # portable loader ships a compatible binary data set, so merge only
        # that dictionary into a cached copy of the loader's data.
        loader_data = Path(espeakng_loader.get_data_path())
        merged_data = Path.home() / ".cache" / "cielink" / "espeak-data"
        custom_ru_dict = Path(model_dir) / "espeak-data" / "ru_dict"
        merged_ru_dict = merged_data / "ru_dict"
        if not merged_ru_dict.exists() or not filecmp.cmp(
            custom_ru_dict, merged_ru_dict, shallow=False
        ):
            shutil.copytree(loader_data, merged_data, dirs_exist_ok=True)
            shutil.copy2(custom_ru_dict, merged_ru_dict)
        EspeakWrapper.set_data_path(str(merged_data))

        module_path = f"{model_dir}/ru_g2p.py"
        config_path = Path(model_dir) / "kokoro-config.json"
        g2p_config_path = Path.home() / ".cache" / "cielink" / "kokoro-config.json"
        g2p_config_path.parent.mkdir(parents=True, exist_ok=True)
        g2p_config_path.write_text(
            json.dumps(json.loads(config_path.read_text(encoding="utf-8")), ensure_ascii=True),
            encoding="ascii",
        )
        spec = importlib.util.spec_from_file_location("cielink_kokoro_ru_g2p", module_path)
        if spec is None or spec.loader is None:
            raise RuntimeError("Could not load Kokoro-RU phonemizer")
        g2p_module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = g2p_module
        spec.loader.exec_module(g2p_module)
        # HF stores snapshot files through symlinks. Pass the snapshot asset
        # paths explicitly because ru_g2p.py resolves its own __file__ to the
        # blob cache, where the companion espeak-data directory does not live.
        self._g2p = g2p_module.RuG2P(
            espeak_data=str(merged_data),
            vocab_path=str(g2p_config_path),
        )
        espeak_g2p = self._g2p._espeak

        def phonemize_with_metadata(text: str) -> tuple[str, None]:
            return espeak_g2p(text), None

        self._g2p._espeak = phonemize_with_metadata

        model_name = f"model{'_dima' if speaker == 'dima' else ''}_quantized.onnx"
        model_path = hf_hub_download(self.repo_id, f"onnx/{model_name}")
        voice_path = hf_hub_download(self.repo_id, f"voices/{speaker}.bin")
        config_path = hf_hub_download(self.repo_id, "kokoro-config.json")
        self._session = ort.InferenceSession(
            model_path,
            providers=["CPUExecutionProvider"],
        )
        self._voice = np.fromfile(voice_path, dtype=np.float32).reshape(510, 256)
        with open(config_path, encoding="utf-8") as config_file:
            self._vocab = json.load(config_file)["vocab"]
        self._np = np
        self.speaker = speaker
        self.sample_rate = 24_000

    def synthesize(self, text: str) -> Any:
        if not text.strip():
            raise ValueError("Text to synthesize must not be empty")
        phonemes, unknown = self._g2p(text)
        if unknown:
            raise ValueError(f"Kokoro-RU cannot pronounce symbols: {''.join(sorted(unknown))}")
        if not phonemes:
            raise ValueError('Text contains no pronounceable phonemes')
        limit = len(self._voice)
        pieces = [self._synthesize_piece(phonemes[i:i + limit]) for i in range(0, len(phonemes), limit)]
        return pieces[0] if len(pieces) == 1 else self._np.concatenate(pieces)

    def _synthesize_piece(self, phonemes: str) -> Any:
        input_ids = self._np.asarray(
            [[0, *(self._vocab[symbol] for symbol in phonemes), 0]], dtype=self._np.int64
        )
        output = self._session.run(
            None,
            {
                "input_ids": input_ids,
                "style": self._voice[len(phonemes) - 1][None, :],
                "speed": self._np.ones(1, dtype=self._np.float32),
            },
        )[0]
        return self._np.asarray(output, dtype="float32").reshape(-1)


class OmniVoiceTTS:
    """GPU OmniVoice adapter with a reproducible automatic Russian voice."""

    repo_id = "k2-fsa/OmniVoice"

    def __init__(
        self,
        *,
        device: str = "cuda",
        language: str = "Russian",
        speed: float = 1.0,
        style_instruction: str | None = None,
    ) -> None:
        try:
            import torch
            from omnivoice import OmniVoice
        except ImportError as exc:
            raise RuntimeError(
                "OmniVoice dependencies are missing. Install with "
                "`pip install -e '.[asr,voice-test]'`."
            ) from exc

        if device.startswith("cuda") and not torch.cuda.is_available():
            raise RuntimeError("OmniVoice requires a CUDA GPU for this local adapter")
        self._torch = torch
        self._model = OmniVoice.from_pretrained(
            self.repo_id,
            device_map=device,
            dtype=torch.float16 if device.startswith("cuda") else torch.float32,
        )
        self._model.eval()
        self.language = language
        self.device = device
        if speed <= 0:
            raise ValueError("OmniVoice speed must be positive")
        self.speed = speed
        self.style_instruction = style_instruction
        self.speaker = "fixed synthetic voice"
        self.sample_rate = int(self._model.sampling_rate)
        self._voice_prompt = self._create_voice_prompt()

    def _generate(self, text: str, **kwargs: Any) -> Any:
        devices = [self._torch.cuda.current_device()] if self.device.startswith("cuda") else []
        with self._torch.random.fork_rng(devices=devices):
            self._torch.manual_seed(42)
            if devices:
                self._torch.cuda.manual_seed_all(42)
            return self._model.generate(
                text=text,
                language=self.language,
                num_step=32,
                guidance_scale=2.0,
                speed=self.speed,
                **kwargs,
            )[0]

    def _create_voice_prompt(self) -> Any:
        reference_text = "Здравствуйте. Я голосовой помощник провайдера. Спокойно и подробно отвечу на ваши вопросы."
        reference_audio = self._generate(
            reference_text,
            instruct="male, middle-aged, moderate pitch",
        )
        waveform = self._torch.from_numpy(reference_audio)
        return self._model.create_voice_clone_prompt(
            ref_audio=(waveform, self.sample_rate),
            ref_text=reference_text,
        )

    def synthesize(self, text: str) -> Any:
        if not text.strip():
            raise ValueError("Text to synthesize must not be empty")
        kwargs: dict[str, Any] = {"voice_clone_prompt": self._voice_prompt}
        if self.style_instruction:
            kwargs["instruct"] = self.style_instruction
        return self._generate(text, **kwargs)


class Qwen3TTSTTS:
    """Qwen3-TTS 0.6B CustomVoice adapter for multilingual local tests."""

    repo_id = "Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice"

    def __init__(
        self,
        *,
        device: str = "cuda",
        speaker: str = "Uncle_Fu",
        language: str = "Russian",
        speed: float = 1.0,
        style_instruction: str | None = None,
    ) -> None:
        try:
            import torch
            from qwen_tts import Qwen3TTSModel
        except ImportError as exc:
            raise RuntimeError(
                "Qwen3-TTS dependencies are missing. Install with "
                "See the Serena installation in docs/jury-start.md."
            ) from exc

        if speed <= 0:
            raise ValueError("Qwen3-TTS speed must be positive")
        if device.startswith("cuda") and not torch.cuda.is_available():
            raise RuntimeError("Qwen3-TTS requires a CUDA GPU for this local adapter")
        self._torch = torch
        self.language = language
        self.speaker = speaker
        self.speed = speed
        self.style_instruction = style_instruction
        model_kwargs: dict[str, Any] = {
            "device_map": device,
            "dtype": torch.bfloat16 if device.startswith("cuda") else torch.float32,
            "attn_implementation": "sdpa",
        }
        model_path = os.environ.get("CIELINK_QWEN_MODEL")
        if not model_path:
            from huggingface_hub import snapshot_download
            model_path = snapshot_download(self.repo_id, revision="85e237c12c027371202489a0ec509ded67b5e4b5")
        self._model = Qwen3TTSModel.from_pretrained(model_path, **model_kwargs)
        self.sample_rate = 24_000

    def synthesize(self, text: str) -> Any:
        if not text.strip():
            raise ValueError("Text to synthesize must not be empty")
        instructions = []
        if self.style_instruction:
            instructions.append(self.style_instruction.strip())
        if self.speed != 1.0:
            pace = "медленнее" if self.speed < 1.0 else "быстрее"
            instructions.append(f"Говори {pace}, скорость примерно {self.speed:g} от обычной.")
        instruct = " ".join(instructions) or None
        wavs, sample_rate = self._model.generate_custom_voice(
            text=text,
            language=self.language,
            speaker=self.speaker,
            instruct=instruct,
        )
        self.sample_rate = int(sample_rate)
        return wavs[0]
