"""Vosk speech-to-text backend (local, offline)."""

from __future__ import annotations

import io
import json
import logging
import threading
import wave
from pathlib import Path
from typing import Any, List, Optional

from moxa_persona.core.registry import SpeechRegistry
from moxa_persona.speech._stubs import SpeechBackend, TranscriptionResult

try:
    import vosk
except ImportError:
    vosk = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


@SpeechRegistry.register("vosk")
class VoskSpeechBackend(SpeechBackend):
    """Offline speech recognition using an installed Vosk model directory."""

    backend_id = "vosk"

    def __init__(self, model_path: str = "") -> None:
        self._model_path = model_path
        self._model: Any = None
        self._last_error: Optional[str] = None
        self._model_lock = threading.Lock()

    def _ensure_model(self) -> Any:
        """Load the configured Vosk model once, on first use."""
        with self._model_lock:
            if self._model is not None:
                return self._model
            if vosk is None:
                raise ImportError(
                    "Vosk is not installed. Install with: uv sync --extra speech-vosk"
                )
            if not self._model_path:
                raise ValueError(
                    "speech.vosk_model_path must point to a local Vosk model directory"
                )

            model_path = Path(self._model_path).expanduser()
            if not model_path.is_dir():
                raise FileNotFoundError(
                    f"Vosk model directory does not exist: {model_path}"
                )
            set_log_level = getattr(vosk, "SetLogLevel", None)
            if callable(set_log_level):
                set_log_level(-1)
            self._model = vosk.Model(str(model_path))
            self._last_error = None
            return self._model

    def transcribe(
        self,
        audio: bytes,
        *,
        format: str = "wav",
        language: Optional[str] = None,
        hotwords: Optional[str] = None,
    ) -> TranscriptionResult:
        """Transcribe mono, 16-bit PCM WAV audio with the configured model."""
        del language, hotwords
        if format.lstrip(".").lower() != "wav":
            raise ValueError("Vosk supports WAV input only")

        try:
            model = self._ensure_model()
            with wave.open(io.BytesIO(audio), "rb") as wav_file:
                if wav_file.getcomptype() != "NONE":
                    raise ValueError("Vosk requires uncompressed PCM WAV audio")
                if wav_file.getnchannels() != 1 or wav_file.getsampwidth() != 2:
                    raise ValueError("Vosk requires mono, 16-bit PCM WAV audio")
                sample_rate = wav_file.getframerate()
                duration = (
                    wav_file.getnframes() / sample_rate if sample_rate > 0 else 0.0
                )
                recognizer = vosk.KaldiRecognizer(model, sample_rate)
                while frames := wav_file.readframes(4000):
                    recognizer.AcceptWaveform(frames)
                result = json.loads(recognizer.FinalResult())
        except Exception as exc:
            self._last_error = str(exc)
            raise

        self._last_error = None
        return TranscriptionResult(
            text=str(result.get("text", "")).strip(),
            duration_seconds=duration,
        )

    def health(self) -> bool:
        """Return whether the configured local model can be loaded."""
        try:
            self._ensure_model()
            return True
        except Exception as exc:
            self._last_error = str(exc)
            logger.debug("Vosk health check failed: %s", exc)
            return False

    def last_error(self) -> Optional[str]:
        return self._last_error

    def supported_formats(self) -> List[str]:
        return ["wav"]
