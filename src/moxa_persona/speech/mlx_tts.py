"""Apple Silicon MLX-Audio local TTS backend for Moxa (male voices only).

Runs modern neural TTS models natively on Apple Silicon via ``mlx-audio``
(Qwen3-TTS CustomVoice / VoiceDesign / Base cloning, Chatterbox-Turbo, etc.).

Requires: ``uv sync --extra voice-mlx`` (macOS arm64 only).
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import logging
import sys
import threading
import warnings
from pathlib import Path
from typing import Any, Dict, List

from moxa_persona.core.registry import TTSRegistry
from moxa_persona.speech._audio_utils import polish_speech_audio
from moxa_persona.speech.tts import TTSBackend, TTSResult

logger = logging.getLogger(__name__)

_DEFAULT_MODEL_ID = "mlx-community/Qwen3-TTS-12Hz-0.6B-CustomVoice-8bit"
_DEFAULT_VOICE_ID = "Ryan"
_DEFAULT_LANGUAGE = "English"
_DEFAULT_TEMPERATURE = 0.65
_DEFAULT_TOP_P = 0.85
_STREAMING_INTERVAL_SECONDS = 1.5
# Utterances up to this length decode quickly (~1-2s) in a single pass with
# zero chunk boundaries and zero concurrent MLX GIL contention during playback.
_SINGLE_PASS_MAX_CHARS = 120

_LANG_CODE_TO_NAME: Dict[str, str] = {
    "en": "English",
    "english": "English",
    "a": "English",
    "b": "English",
    "zh": "Chinese",
    "chinese": "Chinese",
    "ja": "Japanese",
    "japanese": "Japanese",
    "ko": "Korean",
    "korean": "Korean",
    "fr": "French",
    "french": "French",
    "de": "German",
    "german": "German",
    "es": "Spanish",
    "spanish": "Spanish",
    "pt": "Portuguese",
    "portuguese": "Portuguese",
    "it": "Italian",
    "italian": "Italian",
    "ru": "Russian",
    "russian": "Russian",
}

# Moxa enforces male voices only.
_QWEN3_MALE_VOICES = [
    "Ryan",
    "Aiden",
    "Dylan",
    "Eric",
    "Uncle_Fu",
]
_DISALLOWED_FEMALE_VOICES = frozenset({"serena", "vivian", "ono_anna", "sohee"})


def _normalize_language(language: str) -> str:
    cleaned = (language or "").strip()
    if not cleaned:
        return _DEFAULT_LANGUAGE
    return _LANG_CODE_TO_NAME.get(cleaned.lower(), cleaned)


_QWEN3_MALE_LOWER = {v.lower(): v for v in _QWEN3_MALE_VOICES}


def _resolve_male_speaker(voice_id: str) -> str:
    """Resolve a speaker name, guaranteeing Moxa never uses a female voice."""
    candidate = (voice_id or "").strip()
    if not candidate or candidate.lower() in _DISALLOWED_FEMALE_VOICES:
        return _DEFAULT_VOICE_ID
    return _QWEN3_MALE_LOWER.get(candidate.lower(), candidate)


def _mlx_audio_available() -> bool:
    """Return whether ``mlx_audio`` and ``mlx`` are installed on Apple Silicon."""
    if sys.platform != "darwin":
        return False
    return (
        importlib.util.find_spec("mlx_audio") is not None
        and importlib.util.find_spec("mlx") is not None
    )


@TTSRegistry.register("mlx_tts")
class MLXTTSBackend(TTSBackend):
    """Local neural TTS on Apple Silicon via ``mlx-audio`` (male voices)."""

    backend_id = "mlx_tts"

    def __init__(
        self,
        *,
        model_id: str = "",
        language: str = _DEFAULT_LANGUAGE,
        instruct: str = "",
        ref_audio: str = "",
        ref_text: str = "",
    ) -> None:
        self._model_id = (model_id or "").strip() or _DEFAULT_MODEL_ID
        self._language = _normalize_language(language)
        self._instruct = (instruct or "").strip()
        self._ref_audio = (ref_audio or "").strip()
        self._ref_text = (ref_text or "").strip()
        self._model: Any | None = None
        self._lock = threading.RLock()

    def _resolve_local_model_ref(self) -> str:
        """Prefer an already-cached local HuggingFace snapshot to stay offline-safe."""
        expanded = Path(self._model_id).expanduser()
        if expanded.exists():
            return str(expanded)
        try:
            from huggingface_hub import try_to_load_from_cache

            cached_cfg = try_to_load_from_cache(self._model_id, "config.json")
            if isinstance(cached_cfg, str):
                snapshot_dir = Path(cached_cfg).parent
                if snapshot_dir.is_dir():
                    return str(snapshot_dir)
        except Exception:
            pass
        return self._model_id

    def _ensure_model(self) -> Any:
        with self._lock:
            if self._model is not None:
                return self._model
            if sys.platform != "darwin":
                raise RuntimeError("mlx_tts requires macOS on Apple Silicon")
            try:
                from mlx_audio.tts.utils import load_model
            except ImportError as exc:
                raise RuntimeError(
                    "mlx-audio package not installed. "
                    "Install with: uv sync --extra voice-mlx"
                ) from exc

            model_ref = self._resolve_local_model_ref()
            prev_tf_verbosity = None
            tf_logging = None
            try:
                from transformers.utils import logging as _tf_logging

                tf_logging = _tf_logging
                prev_tf_verbosity = tf_logging.get_verbosity()
                tf_logging.set_verbosity_error()
            except Exception:
                pass

            try:
                with (
                    warnings.catch_warnings(),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    warnings.filterwarnings("ignore", category=UserWarning)
                    warnings.filterwarnings("ignore", category=FutureWarning)
                    self._model = load_model(model_ref)
            finally:
                if tf_logging is not None and prev_tf_verbosity is not None:
                    try:
                        tf_logging.set_verbosity(prev_tf_verbosity)
                    except Exception:
                        pass
            return self._model

    def close(self) -> None:
        """Release cached model references."""
        with self._lock:
            self._model = None

    def _model_kind(self, model: Any) -> str:
        if self._ref_audio:
            return "clone"
        model_type = str(
            getattr(getattr(model, "config", None), "tts_model_type", "") or ""
        ).lower()
        lower_id = self._model_id.lower()
        if hasattr(model, "generate_voice_design") and (
            model_type == "voice_design" or "voicedesign" in lower_id
        ):
            return "voice_design"
        if hasattr(model, "generate_custom_voice") and (
            model_type == "custom_voice" or "customvoice" in lower_id
        ):
            return "custom_voice"
        return "generic"

    def _generate_results(
        self,
        model: Any,
        text: str,
        *,
        voice_id: str,
        speed: float,
        stream: bool = False,
    ) -> Any:
        kind = self._model_kind(model)

        if kind == "clone":
            ref_path = str(Path(self._ref_audio).expanduser())
            kwargs: Dict[str, Any] = {"text": text, "ref_audio": ref_path}
            if self._ref_text:
                kwargs["ref_text"] = self._ref_text
            code_vars = getattr(
                getattr(model.generate, "__code__", None), "co_varnames", ()
            )
            if "lang_code" in code_vars:
                kwargs["lang_code"] = self._language
            if stream and "stream" in code_vars:
                kwargs["stream"] = True
                kwargs["streaming_interval"] = _STREAMING_INTERVAL_SECONDS
            return model.generate(**kwargs)

        if kind == "voice_design":
            instruct = (
                self._instruct
                or voice_id
                or (
                    "A deep, calm, confident male voice speaking clear "
                    "natural English."
                )
            )
            kwargs = {
                "text": text,
                "language": self._language,
                "instruct": instruct,
                "temperature": _DEFAULT_TEMPERATURE,
                "top_p": _DEFAULT_TOP_P,
            }
            if stream:
                kwargs["stream"] = True
                kwargs["streaming_interval"] = _STREAMING_INTERVAL_SECONDS
            return model.generate_voice_design(**kwargs)

        if kind == "custom_voice":
            speaker = _resolve_male_speaker(voice_id)
            kwargs = {
                "text": text,
                "speaker": speaker,
                "language": self._language,
                "temperature": _DEFAULT_TEMPERATURE,
                "top_p": _DEFAULT_TOP_P,
            }
            if self._instruct:
                kwargs["instruct"] = self._instruct
            if stream:
                kwargs["stream"] = True
                kwargs["streaming_interval"] = _STREAMING_INTERVAL_SECONDS
            return model.generate_custom_voice(**kwargs)

        kwargs = {"text": text}
        speaker = _resolve_male_speaker(voice_id)
        if speaker:
            kwargs["voice"] = speaker
        if speed and speed != 1.0:
            kwargs["speed"] = speed
        return model.generate(**kwargs)

    def synthesize_stream(
        self,
        text: str,
        *,
        voice_id: str = "",
        speed: float = 1.0,
        cancel_event: threading.Event | None = None,
    ):
        """Yield phase-continuous float32 PCM chunks via native MLX streaming."""
        import numpy as np

        cleaned_text = text.strip()
        if not cleaned_text:
            return

        with self._lock:
            model = self._ensure_model()
            sample_rate = int(getattr(model, "sample_rate", 24000) or 24000)
            supports_stream = self._model_kind(model) in {
                "custom_voice",
                "voice_design",
                "clone",
            }
            use_native_stream = (
                supports_stream and len(cleaned_text) > _SINGLE_PASS_MAX_CHARS
            )

            if not use_native_stream:
                chunks: list[np.ndarray] = []
                for item in self._generate_results(
                    model,
                    cleaned_text,
                    voice_id=voice_id,
                    speed=speed,
                    stream=False,
                ):
                    if cancel_event is not None and cancel_event.is_set():
                        return
                    audio = getattr(item, "audio", None)
                    if audio is None:
                        continue
                    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
                    if arr.size > 0:
                        chunks.append(arr)
                    sr = getattr(item, "sample_rate", None)
                    if sr:
                        sample_rate = int(sr)
                if chunks:
                    polished = polish_speech_audio(
                        np.concatenate(chunks),
                        sample_rate,
                        trim_silence=False,
                    )
                    yield polished, sample_rate
                return

            try:
                iterator = self._generate_results(
                    model,
                    cleaned_text,
                    voice_id=voice_id,
                    speed=speed,
                    stream=True,
                )
            except TypeError:
                iterator = self._generate_results(
                    model,
                    cleaned_text,
                    voice_id=voice_id,
                    speed=speed,
                    stream=False,
                )

            first_chunk = True
            prev_last: float | None = None
            for item in iterator:
                if cancel_event is not None and cancel_event.is_set():
                    break
                audio = getattr(item, "audio", None)
                if audio is None:
                    continue
                arr = np.asarray(audio, dtype=np.float32).reshape(-1)
                if arr.size == 0:
                    continue
                sr = int(getattr(item, "sample_rate", None) or sample_rate)
                sample_rate = sr
                if not np.isfinite(arr).all():
                    arr = np.nan_to_num(arr, nan=0.0, posinf=0.9, neginf=-0.9)
                arr = arr.copy()
                arr -= float(np.mean(arr))
                peak = float(np.max(np.abs(arr)))
                if peak > 0.90:
                    arr *= 0.90 / peak
                if first_chunk:
                    fade = min(int(sr * 0.008), arr.size // 4)
                    if fade > 1:
                        phase = np.linspace(0.0, np.pi, fade, dtype=np.float32)
                        arr[:fade] *= 0.5 * (1.0 - np.cos(phase))
                    first_chunk = False
                elif prev_last is not None:
                    delta = prev_last - float(arr[0])
                    if abs(delta) > 1e-4:
                        blend = min(int(sr * 0.004), arr.size // 4)
                        if blend > 1:
                            arr[:blend] += delta * np.linspace(
                                1.0, 0.0, blend, dtype=np.float32
                            )
                if getattr(item, "is_final_chunk", False):
                    fade = min(int(sr * 0.010), arr.size // 4)
                    if fade > 1:
                        phase = np.linspace(0.0, np.pi, fade, dtype=np.float32)
                        arr[-fade:] *= 0.5 * (1.0 + np.cos(phase))
                arr = np.clip(arr, -1.0, 1.0).astype(np.float32, copy=False)
                prev_last = float(arr[-1])
                yield arr, sr

    def synthesize(
        self,
        text: str,
        *,
        voice_id: str = "",
        speed: float = 1.0,
        output_format: str = "wav",
    ) -> TTSResult:
        import numpy as np
        import soundfile as sf

        speaker = _resolve_male_speaker(voice_id)
        cleaned_text = text.strip()
        if not cleaned_text:
            return TTSResult(
                audio=b"",
                format=output_format,
                voice_id=speaker,
                sample_rate=24000,
                metadata={"backend": "mlx_tts", "model": self._model_id},
            )

        with self._lock:
            model = self._ensure_model()
            results = list(
                self._generate_results(
                    model,
                    cleaned_text,
                    voice_id=speaker,
                    speed=speed,
                )
            )

        chunks: list[np.ndarray] = []
        sample_rate = int(getattr(model, "sample_rate", 24000) or 24000)
        for item in results:
            audio = getattr(item, "audio", None)
            if audio is None:
                continue
            arr = np.asarray(audio, dtype=np.float32).reshape(-1)
            if arr.size > 0:
                chunks.append(arr)
            sr = getattr(item, "sample_rate", None)
            if sr:
                sample_rate = int(sr)

        if not chunks:
            return TTSResult(
                audio=b"",
                format=output_format,
                voice_id=speaker,
                sample_rate=sample_rate,
                metadata={"backend": "mlx_tts", "model": self._model_id},
            )

        combined = polish_speech_audio(
            np.concatenate(chunks),
            sample_rate,
            trim_silence=True,
            pad_ms=80.0,
        )
        buf = io.BytesIO()
        sf.write(buf, combined, sample_rate, format=output_format.upper())
        buf.seek(0)

        return TTSResult(
            audio=buf.read(),
            format=output_format,
            voice_id=speaker,
            sample_rate=sample_rate,
            duration_seconds=len(combined) / sample_rate,
            metadata={"backend": "mlx_tts", "model": self._model_id},
        )

    def available_voices(self) -> List[str]:
        return list(_QWEN3_MALE_VOICES)

    def health(self) -> bool:
        return _mlx_audio_available()


__all__ = ["MLXTTSBackend"]
