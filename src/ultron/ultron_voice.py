"""Moxa's dual-mode male voice engine: online Edge Neural TTS with local Apple Silicon MLX & Kokoro CPU fallback.

Used by the macOS/desktop voice app, the HUD (/v1/moxa/speak & /v1/ultron/speak),
and Telegram voice notes.

Strict male-voice policy:
- Online (Edge Neural TTS): ``en-US-ChristopherNeural`` (default English male)
  and ``hi-IN-MadhurNeural`` (Hindi male), with optional DSP ``fx()``.
- Offline Primary (Apple Silicon MLX Qwen3-TTS 0.6B CustomVoice 8-bit):
  ``Ryan`` (deep natural male, default), ``Aiden``, ``Dylan``, ``Eric``, ``Uncle_Fu``.
- Offline Fallback (Kokoro-82M on CPU):
  ``bm_daniel`` (British male, default), ``am_michael``, ``bm_george``,
  ``bm_lewis``, ``bm_fable``, ``am_adam``, ``am_fenrir``.
- Female voices are rejected/remapped to male defaults in every mode.

Tune with:
- ``MOXA_VOICE_MODE``: ``auto`` (online Edge -> offline local fallback, default),
  ``online`` (Edge first, fallback to local on network error), or ``local`` (offline only).
- ``MOXA_LOCAL_VOICE``: default local male speaker (default ``Ryan``).
- ``MOXA_FALLBACK_VOICE``: secondary Kokoro CPU male speaker (default ``bm_daniel``).
- ``MOXA_VOICE`` / ``ULTRON_VOICE``: online Edge male voice (default ``en-US-ChristopherNeural``).
- ``MOXA_FX`` / ``ULTRON_FX``: online metallic effect strength (0 = clean, 1 = classic).
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import threading
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)

# Online Edge Neural TTS defaults (strictly male).
VOICE = os.environ.get(
    "MOXA_VOICE", os.environ.get("ULTRON_VOICE", "en-US-ChristopherNeural")
)
PITCH = os.environ.get("MOXA_PITCH", os.environ.get("ULTRON_PITCH", "-12Hz"))
RATE = os.environ.get("MOXA_RATE", os.environ.get("ULTRON_RATE", "-6%"))
# Hindi (Devanagari) read by an English voice comes out mangled: use a male Hindi voice.
HINDI_VOICE = os.environ.get(
    "MOXA_HINDI_VOICE", os.environ.get("ULTRON_HINDI_VOICE", "hi-IN-MadhurNeural")
)

# Strictly male voice registries across every backend.
MALE_ONLINE_VOICES: tuple[str, ...] = (
    "en-US-ChristopherNeural",
    "en-US-GuyNeural",
    "en-US-EricNeural",
    "en-US-AndrewNeural",
    "en-US-BrianNeural",
    "en-GB-RyanNeural",
    "en-GB-ThomasNeural",
    "hi-IN-MadhurNeural",
)
MALE_MLX_VOICES: tuple[str, ...] = ("Ryan", "Aiden", "Dylan", "Eric", "Uncle_Fu")
MALE_KOKORO_VOICES: tuple[str, ...] = (
    "bm_daniel",
    "am_michael",
    "bm_george",
    "bm_lewis",
    "bm_fable",
    "am_adam",
    "am_fenrir",
)

_MALE_ONLINE_LOWER = {v.lower(): v for v in MALE_ONLINE_VOICES}
_MALE_MLX_LOWER = {v.lower(): v for v in MALE_MLX_VOICES}
_MALE_KOKORO_LOWER = {v.lower(): v for v in MALE_KOKORO_VOICES}

DEFAULT_LOCAL_VOICE = os.environ.get("MOXA_LOCAL_VOICE", "Ryan")
DEFAULT_KOKORO_VOICE = os.environ.get("MOXA_FALLBACK_VOICE", "bm_daniel")

_LOCAL_LOCK = threading.RLock()
_MLX_BACKEND: Any | None = None
_MLX_FAILED: bool = False
_KOKORO_BACKEND: Any | None = None


def _default_fx_amount() -> float:
    raw = os.environ.get("MOXA_FX", os.environ.get("ULTRON_FX", "1"))
    try:
        return float(raw)
    except ValueError:
        return 1.0


def resolve_male_online_voice(voice: str | None, text: str = "") -> str:
    """Return a guaranteed-male Edge Neural TTS voice ID."""
    if re.search(r"[\u0900-\u097f]", text):
        return _MALE_ONLINE_LOWER.get(HINDI_VOICE.lower(), "hi-IN-MadhurNeural")
    candidate = (voice or VOICE or "en-US-ChristopherNeural").strip()
    if candidate.lower() in _MALE_ONLINE_LOWER:
        return _MALE_ONLINE_LOWER[candidate.lower()]
    if candidate and candidate != VOICE:
        logger.warning(
            "Voice %r is not an approved male online voice; using %r.",
            candidate,
            "en-US-ChristopherNeural",
        )
    return _MALE_ONLINE_LOWER.get(VOICE.lower(), "en-US-ChristopherNeural")


def resolve_male_mlx_voice(voice: str | None = None) -> str:
    """Return a guaranteed-male MLX Qwen3-TTS speaker."""
    candidate = (voice or DEFAULT_LOCAL_VOICE or "Ryan").strip()
    if candidate.lower() in _MALE_MLX_LOWER:
        return _MALE_MLX_LOWER[candidate.lower()]
    return _MALE_MLX_LOWER.get(DEFAULT_LOCAL_VOICE.lower(), "Ryan")


def resolve_male_kokoro_voice(voice: str | None = None) -> str:
    """Return a guaranteed-male Kokoro voice ID."""
    candidate = (voice or DEFAULT_KOKORO_VOICE or "bm_daniel").strip()
    if candidate.lower() in _MALE_KOKORO_LOWER:
        return _MALE_KOKORO_LOWER[candidate.lower()]
    return _MALE_KOKORO_LOWER.get(DEFAULT_KOKORO_VOICE.lower(), "bm_daniel")


def is_local_voice_id(voice: str | None) -> bool:
    """True when *voice* explicitly selects a local MLX or Kokoro male speaker."""
    if not voice:
        return False
    low = voice.strip().lower()
    return low in _MALE_MLX_LOWER or low in _MALE_KOKORO_LOWER


def fx(audio: np.ndarray, sr: int, amount: float | None = None) -> np.ndarray:
    """Metallic resonance + a second, slightly late voice + a faint digital buzz."""
    from scipy.signal import butter, lfilter

    k = _default_fx_amount() if amount is None else amount
    x = audio.mean(axis=1) if audio.ndim > 1 else audio
    x = x.astype(np.float32)
    if k <= 0:
        return x
    d = int(sr * 0.0085)  # ~118 Hz comb = hollow metal-mask ring
    a = np.zeros(d + 1)
    a[0], a[d] = 1.0, -0.5
    comb = lfilter([1.0], a, x)
    late = np.concatenate([np.zeros(int(sr * 0.021), np.float32), x])[
        : len(x)
    ]  # layered "many voices"
    b, a2 = butter(2, 260 / (sr / 2))
    low = lfilter(b, a2, x)
    t = np.arange(len(x)) / sr
    ring = x * np.sin(2 * np.pi * 46 * t)
    y = x + k * (0.32 * comb + 0.28 * late + 0.55 * low + 0.12 * ring)
    peak = float(np.max(np.abs(y))) or 1.0
    return (y / peak * 0.9).astype(np.float32)


def _get_mlx_backend() -> Any | None:
    """Lazily initialize the local Apple Silicon MLX Qwen3-TTS backend."""
    global _MLX_BACKEND, _MLX_FAILED
    with _LOCAL_LOCK:
        if _MLX_BACKEND is not None:
            return _MLX_BACKEND
        if _MLX_FAILED:
            return None
        try:
            from ultron.core.config import load_config
            from ultron.speech.mlx_tts import MLXTTSBackend

            cfg = load_config()
            speech = getattr(cfg, "speech", None)
            kwargs: dict[str, Any] = {}
            if speech is not None:
                if getattr(speech, "tts_model", ""):
                    kwargs["model_id"] = speech.tts_model
                if getattr(speech, "voice_instruct", ""):
                    kwargs["instruct"] = speech.voice_instruct
            backend = MLXTTSBackend(**kwargs)
            if backend.health():
                _MLX_BACKEND = backend
                return _MLX_BACKEND
        except Exception as exc:
            logger.debug("Local MLX TTS unavailable: %s", exc)
        _MLX_FAILED = True
        return None


def _get_kokoro_backend() -> Any | None:
    """Lazily initialize the CPU-local Kokoro-82M fallback backend."""
    global _KOKORO_BACKEND
    with _LOCAL_LOCK:
        if _KOKORO_BACKEND is not None:
            return _KOKORO_BACKEND
        try:
            from ultron.speech.kokoro_tts import KokoroTTSBackend

            backend = KokoroTTSBackend(device="cpu")
            if backend.health():
                _KOKORO_BACKEND = backend
                return _KOKORO_BACKEND
        except Exception as exc:
            logger.debug("Local Kokoro TTS unavailable: %s", exc)
        return None


def offline_status() -> dict[str, Any]:
    """Report availability of local male TTS backends without heavy loading."""
    mlx_ready = False
    kokoro_ready = False
    try:
        from ultron.speech.mlx_tts import MLXTTSBackend

        mlx_ready = MLXTTSBackend().health()
    except Exception:
        pass
    try:
        import kokoro  # noqa: F401

        kokoro_ready = True
    except Exception:
        pass
    return {
        "mlx_available": mlx_ready,
        "kokoro_available": kokoro_ready,
        "default_local_voice": resolve_male_mlx_voice(),
        "default_kokoro_voice": resolve_male_kokoro_voice(),
        "default_online_voice": resolve_male_online_voice(None),
        "male_mlx_voices": list(MALE_MLX_VOICES),
        "male_kokoro_voices": list(MALE_KOKORO_VOICES),
        "male_online_voices": list(MALE_ONLINE_VOICES),
    }


def warm() -> None:
    """Import the voice libraries in the background so the first reply isn't late."""

    def load() -> None:
        try:
            import edge_tts  # noqa: F401
        except Exception:
            pass
        try:
            import scipy.signal  # noqa: F401
            import soundfile  # noqa: F401
        except Exception:
            pass
        # Pre-warm local MLX weights if explicitly running in local-only mode.
        if os.environ.get("MOXA_VOICE_MODE", "").strip().lower() == "local":
            try:
                backend = _get_mlx_backend()
                if backend is not None and hasattr(backend, "_ensure_model"):
                    backend._ensure_model()
            except Exception:
                pass

    threading.Thread(target=load, name="moxa-voice-warm", daemon=True).start()


def _decode_wav_mono(wav_data: bytes) -> tuple[np.ndarray, int]:
    import soundfile as sf

    data, sr = sf.read(io.BytesIO(wav_data), dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    return data.astype(np.float32), int(sr)


def synth_offline_with_meta(
    text: str,
    voice: str | None = None,
    *,
    speed: float = 1.0,
) -> tuple[np.ndarray, int, str, str]:
    """Synthesize strictly-male speech completely offline.

    Order:
    1. If *voice* is explicitly a Kokoro male voice (e.g. ``bm_daniel``), try
       Kokoro CPU first, then MLX Qwen3-TTS.
    2. Otherwise try Apple Silicon MLX Qwen3-TTS (default ``Ryan``), falling
       back to Kokoro CPU (default ``bm_daniel``).
    """
    from ultron.speech._text_normalize import normalize_for_speech

    clean = normalize_for_speech(text) or text.strip()
    if not clean:
        return np.zeros(0, dtype=np.float32), 24000, "offline", resolve_male_mlx_voice()

    prefer_kokoro = bool(voice and voice.strip().lower() in _MALE_KOKORO_LOWER)
    order = ("kokoro", "mlx_tts") if prefer_kokoro else ("mlx_tts", "kokoro")
    errors: list[str] = []

    for backend_name in order:
        if backend_name == "mlx_tts":
            backend = _get_mlx_backend()
            if backend is None:
                continue
            speaker = resolve_male_mlx_voice(voice)
            try:
                with _LOCAL_LOCK:
                    result = backend.synthesize(clean, voice_id=speaker, speed=speed)
                if result.audio:
                    audio, sr = _decode_wav_mono(result.audio)
                    return audio, sr, "mlx_tts", speaker
            except Exception as exc:
                errors.append(f"mlx_tts: {exc}")
                logger.warning("Local MLX TTS failed (%s); trying fallback", exc)
        else:
            backend = _get_kokoro_backend()
            if backend is None:
                continue
            speaker = resolve_male_kokoro_voice(voice)
            try:
                with _LOCAL_LOCK:
                    result = backend.synthesize(clean, voice_id=speaker, speed=speed)
                if result.audio:
                    audio, sr = _decode_wav_mono(result.audio)
                    return audio, sr, "kokoro", speaker
            except Exception as exc:
                errors.append(f"kokoro: {exc}")
                logger.warning("Local Kokoro TTS failed (%s)", exc)

    raise RuntimeError(
        "Offline male TTS unavailable (" + ("; ".join(errors) or "no local backend") + ")"
    )


def synth_offline(
    text: str, voice: str | None = None, *, speed: float = 1.0
) -> tuple[np.ndarray, int]:
    """Text -> (mono float32 audio, sample rate) using local male MLX / Kokoro TTS."""
    audio, sr, _, _ = synth_offline_with_meta(text, voice=voice, speed=speed)
    return audio, sr


def _synth_online(
    text: str, voice: str | None = None
) -> tuple[np.ndarray, int, str, str]:
    """Text -> (mono float32 audio with Edge Neural male voice, sr, backend, voice_id)."""
    import edge_tts
    import soundfile as sf

    from ultron.speech._text_normalize import normalize_for_speech

    clean = normalize_for_speech(text) or text.strip()
    chosen = resolve_male_online_voice(voice, clean)

    async def grab() -> bytes:
        buf = b""
        async for chunk in edge_tts.Communicate(
            clean,
            chosen,
            rate=RATE,
            pitch=PITCH,
        ).stream():
            if chunk["type"] == "audio":
                buf += chunk["data"]
        return buf

    raw_bytes = asyncio.run(grab())
    if not raw_bytes:
        raise RuntimeError("Edge TTS returned empty audio")
    data, sr = sf.read(io.BytesIO(raw_bytes), dtype="float32")
    return fx(data, sr), int(sr), "edge_tts", chosen


def synth_with_meta(
    text: str,
    voice: str | None = None,
    *,
    offline: bool = False,
    speed: float = 1.0,
) -> tuple[np.ndarray, int, str, str]:
    """Synthesize Moxa's male voice (online Edge TTS -> automatic offline local fallback).

    Returns ``(mono_float32_audio, sample_rate, backend_id, voice_id)``.
    """
    mode = os.environ.get("MOXA_VOICE_MODE", "auto").strip().lower()
    if offline or mode == "local" or is_local_voice_id(voice):
        return synth_offline_with_meta(text, voice=voice, speed=speed)

    try:
        return _synth_online(text, voice=voice)
    except Exception as exc:
        logger.warning(
            "Online Edge TTS failed (%s); falling back to local male voice", exc
        )
        return synth_offline_with_meta(text, voice=None, speed=speed)


def synth(
    text: str,
    voice: str | None = None,
    *,
    offline: bool = False,
    speed: float = 1.0,
) -> tuple[np.ndarray, int]:
    """Text -> (mono float32 audio, sample rate). Online Edge TTS with offline male fallback."""
    audio, sr, _, _ = synth_with_meta(text, voice=voice, offline=offline, speed=speed)
    return audio, sr


def wav_bytes(
    audio: np.ndarray, sr: int, fmt: str = "WAV", subtype: str | None = None
) -> bytes:
    import soundfile as sf

    out = io.BytesIO()
    sf.write(out, audio, sr, format=fmt, subtype=subtype)
    return out.getvalue()


if __name__ == "__main__":
    import sys

    sr = 24000
    tone = np.sin(2 * np.pi * 220 * np.arange(sr) / sr).astype(np.float32) * 0.5
    y = fx(tone, sr)
    assert (
        y.shape == tone.shape and np.max(np.abs(y)) <= 0.91 and not np.allclose(y, tone)
    )
    assert np.allclose(fx(tone, sr, 0), tone)
    print("moxa voice fx ok")
    if len(sys.argv) > 1:  # python -m ultron.ultron_voice out.wav "text"
        a, r = synth(
            sys.argv[2] if len(sys.argv) > 2 else "I am Moxa. How can I help you today?"
        )
        open(sys.argv[1], "wb").write(wav_bytes(a, r))
        print("wrote", sys.argv[1])
