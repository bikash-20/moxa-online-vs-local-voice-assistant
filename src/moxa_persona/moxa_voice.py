"""Moxa's studio-grade strictly-male voice engine.

Voice routing priority (all strictly male — no female voices accepted):
1. **Online Premium — ElevenLabs** (when ``ELEVENLABS_API_KEY`` is configured in
   ``~/.moxa/cloud-keys.env`` or the environment): ultra-realistic male voices
   (``George``, ``Brian``, ``Adam``, ``Daniel``, ``Chris``, ``Callum``) using
   ``eleven_flash_v2_5`` for low-latency natural speech.
2. **Online Free — Clean Edge Neural Male** (zero API key needed):
   ``en-US-BrianMultilingualNeural`` (default — calm, deep, natural human voice
   with zero robotic FX) and ``en-US-AndrewMultilingualNeural``, plus
   ``hi-IN-MadhurNeural`` for Devanagari Hindi.
3. **Offline Local Primary — Apple Silicon MLX Qwen3-TTS**:
   ``Ryan`` (deep natural male, default), ``Aiden``, ``Dylan``, ``Eric``, ``Uncle_Fu``.
4. **Offline Local Fallback — Kokoro-82M on CPU**:
   ``bm_daniel`` (British male, default), ``am_michael``, ``bm_george``,
   ``bm_lewis``, ``bm_fable``, ``am_adam``, ``am_fenrir``.

Metallic/robotic DSP FX is **OFF by default** (``MOXA_FX=0``) so voices sound
genuinely human. Set ``MOXA_FX=1`` only if you explicitly want a synth effect.

Environment overrides:
- ``MOXA_VOICE_MODE``: ``auto`` (ElevenLabs -> Clean Edge -> Local MLX/Kokoro),
  ``elevenlabs``, ``online``, or ``local`` (100% offline).
- ``ELEVENLABS_API_KEY`` / ``ELEVENLABS_VOICE_ID`` / ``ELEVENLABS_MODEL``.
- ``MOXA_VOICE``: online Edge male voice (default ``en-US-BrianMultilingualNeural``).
- ``MOXA_LOCAL_VOICE``: local MLX male speaker (default ``Ryan``).
- ``MOXA_FALLBACK_VOICE``: local Kokoro CPU male speaker (default ``bm_daniel``).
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

# Clean, natural online Edge Neural defaults (strictly male, zero pitch/FX distortion).
VOICE = os.environ.get(
    "MOXA_VOICE", os.environ.get("ULTRON_VOICE", "en-US-BrianMultilingualNeural")
)
PITCH = os.environ.get("MOXA_PITCH", "+0Hz")
RATE = os.environ.get("MOXA_RATE", "+0%")
# Hindi (Devanagari) gets a natural male Hindi voice.
HINDI_VOICE = os.environ.get(
    "MOXA_HINDI_VOICE", os.environ.get("ULTRON_HINDI_VOICE", "hi-IN-MadhurNeural")
)

# Curated strictly-male ElevenLabs premade voices (friendly name -> ElevenLabs voice_id).
MALE_ELEVENLABS_VOICES: dict[str, str] = {
    "George": "JBFqnCBsd6RMkjVDRZzb",  # Warm resonant British male
    "Brian": "nPczCjzI2devNBz1zQrb",  # Deep smooth American male
    "Adam": "pNInz6obpgDQGcFmaJgB",  # Rich studio American male
    "Daniel": "onwK4e9ZLuTAKqWW03F9",  # Crisp authoritative British male
    "Chris": "iP95p4xoKVk53GoZ742B",  # Natural conversational American male
    "Callum": "N2lVS1w4EtoT3dr4eOWO",  # Warm gravelly male
}
_MALE_EL_BY_NAME = {k.lower(): (k, v) for k, v in MALE_ELEVENLABS_VOICES.items()}
_MALE_EL_BY_ID = {v.lower(): (k, v) for k, v in MALE_ELEVENLABS_VOICES.items()}
DEFAULT_ELEVENLABS_MODEL = os.environ.get("ELEVENLABS_MODEL", "eleven_flash_v2_5")
DEFAULT_ELEVENLABS_VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "George")

# Strictly male voice registries across Edge, MLX, and Kokoro.
MALE_ONLINE_VOICES: tuple[str, ...] = (
    "en-US-BrianMultilingualNeural",
    "en-US-AndrewMultilingualNeural",
    "en-US-ChristopherNeural",
    "en-US-BrianNeural",
    "en-US-AndrewNeural",
    "en-US-GuyNeural",
    "en-US-EricNeural",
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
    """Default to 0.0 (natural human voice, zero robotic metallic distortion)."""
    raw = os.environ.get("MOXA_FX", os.environ.get("ULTRON_FX", "0"))
    try:
        return float(raw)
    except ValueError:
        return 0.0


def elevenlabs_configured() -> bool:
    """True when ELEVENLABS_API_KEY is present in the environment."""
    return bool(os.environ.get("ELEVENLABS_API_KEY", "").strip())


def resolve_male_elevenlabs_voice(voice: str | None = None) -> tuple[str, str]:
    """Return ``(display_name, voice_id)`` for a male ElevenLabs voice."""
    raw = (
        voice
        or os.environ.get("ELEVENLABS_VOICE_ID", "")
        or DEFAULT_ELEVENLABS_VOICE
        or "George"
    ).strip()
    low = raw.lower()
    if low in _MALE_EL_BY_NAME:
        return _MALE_EL_BY_NAME[low]
    if low in _MALE_EL_BY_ID:
        return _MALE_EL_BY_ID[low]
    # Allow an explicit 20-char custom ElevenLabs male voice_id from env/settings.
    if re.fullmatch(r"[A-Za-z0-9]{16,32}", raw):
        return (raw, raw)
    return ("George", MALE_ELEVENLABS_VOICES["George"])


def is_elevenlabs_voice(voice: str | None) -> bool:
    """True when *voice* names a curated ElevenLabs male speaker or voice ID."""
    if not voice:
        return False
    low = voice.strip().lower()
    return (
        low in _MALE_EL_BY_NAME
        or low in _MALE_EL_BY_ID
        or bool(re.fullmatch(r"[A-Za-z0-9]{18,32}", voice.strip()))
    )


def resolve_male_online_voice(voice: str | None, text: str = "") -> str:
    """Return a guaranteed-male Edge Neural TTS voice ID."""
    if re.search(r"[\u0900-\u097f]", text):
        return _MALE_ONLINE_LOWER.get(HINDI_VOICE.lower(), "hi-IN-MadhurNeural")
    candidate = (voice or VOICE or "en-US-BrianMultilingualNeural").strip()
    if candidate.lower() in _MALE_ONLINE_LOWER:
        return _MALE_ONLINE_LOWER[candidate.lower()]
    if candidate and candidate != VOICE:
        logger.warning(
            "Voice %r is not an approved male online voice; using %r.",
            candidate,
            "en-US-BrianMultilingualNeural",
        )
    return _MALE_ONLINE_LOWER.get(VOICE.lower(), "en-US-BrianMultilingualNeural")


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
    """Optional DSP filter (off by default at amount=0 for clean natural human speech)."""
    from scipy.signal import butter, lfilter

    k = _default_fx_amount() if amount is None else amount
    x = audio.mean(axis=1) if audio.ndim > 1 else audio
    x = x.astype(np.float32)
    if k <= 0:
        return x
    d = int(sr * 0.0085)
    a = np.zeros(d + 1)
    a[0], a[d] = 1.0, -0.5
    comb = lfilter([1.0], a, x)
    late = np.concatenate([np.zeros(int(sr * 0.021), np.float32), x])[: len(x)]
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
            from moxa_persona.core.config import load_config
            from moxa_persona.speech.mlx_tts import MLXTTSBackend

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
            from moxa_persona.speech.kokoro_tts import KokoroTTSBackend

            backend = KokoroTTSBackend(device="cpu")
            if backend.health():
                _KOKORO_BACKEND = backend
                return _KOKORO_BACKEND
        except Exception as exc:
            logger.debug("Local Kokoro TTS unavailable: %s", exc)
        return None


def offline_status() -> dict[str, Any]:
    """Report availability of ElevenLabs, clean Edge, and local male TTS backends."""
    mlx_ready = False
    kokoro_ready = False
    try:
        from moxa_persona.speech.mlx_tts import MLXTTSBackend

        mlx_ready = MLXTTSBackend().health()
    except Exception:
        pass
    try:
        import kokoro  # noqa: F401

        kokoro_ready = True
    except Exception:
        pass
    el_name, _ = resolve_male_elevenlabs_voice()
    return {
        "elevenlabs_configured": elevenlabs_configured(),
        "default_elevenlabs_voice": el_name,
        "male_elevenlabs_voices": list(MALE_ELEVENLABS_VOICES.keys()),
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
    """Synthesize strictly-male speech completely offline (MLX Qwen3-TTS -> Kokoro CPU)."""
    from moxa_persona.speech._text_normalize import normalize_for_speech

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


def _synth_elevenlabs(
    text: str, voice: str | None = None, *, speed: float = 1.0
) -> tuple[np.ndarray, int, str, str]:
    """Synthesize lifelike human male speech via ElevenLabs REST API."""
    from moxa_persona.speech._audio_utils import polish_speech_audio
    from moxa_persona.speech._text_normalize import normalize_for_speech
    from moxa_persona.speech.elevenlabs_tts import ElevenLabsTTSBackend

    api_key = os.environ.get("ELEVENLABS_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("ELEVENLABS_API_KEY not set")
    clean = normalize_for_speech(text) or text.strip()
    display_name, voice_id = resolve_male_elevenlabs_voice(voice)
    model = os.environ.get("ELEVENLABS_MODEL", DEFAULT_ELEVENLABS_MODEL)
    backend = ElevenLabsTTSBackend(api_key=api_key, model=model, voice_id=voice_id)
    result = backend.synthesize(
        clean,
        voice_id=voice_id,
        speed=max(0.7, min(1.2, float(speed))),
        output_format="wav",
    )
    audio, sr = _decode_wav_mono(result.audio)
    audio = polish_speech_audio(audio, sr)
    return audio, sr, "elevenlabs", display_name


def _format_edge_rate(speed: float) -> str:
    if abs(speed - 1.0) < 0.02:
        return RATE
    pct = max(-40, min(50, round((speed - 1.0) * 100)))
    return f"{pct:+d}%"


def _synth_online(
    text: str, voice: str | None = None, *, speed: float = 1.0
) -> tuple[np.ndarray, int, str, str]:
    """Clean, natural Edge Neural male speech (zero robotic FX by default)."""
    import edge_tts
    import soundfile as sf

    from moxa_persona.speech._audio_utils import polish_speech_audio
    from moxa_persona.speech._text_normalize import normalize_for_speech

    clean = normalize_for_speech(text) or text.strip()
    chosen = resolve_male_online_voice(voice, clean)
    edge_rate = _format_edge_rate(speed)

    async def grab() -> bytes:
        buf = b""
        async for chunk in edge_tts.Communicate(
            clean,
            chosen,
            rate=edge_rate,
            pitch=PITCH,
        ).stream():
            if chunk["type"] == "audio":
                buf += chunk["data"]
        return buf

    raw_bytes = asyncio.run(grab())
    if not raw_bytes:
        raise RuntimeError("Edge TTS returned empty audio")
    data, sr = sf.read(io.BytesIO(raw_bytes), dtype="float32")
    if data.ndim > 1:
        data = data.mean(axis=1)
    audio = fx(data, int(sr))
    audio = polish_speech_audio(audio, int(sr))
    return audio, int(sr), "edge_tts", chosen


def synth_with_meta(
    text: str,
    voice: str | None = None,
    *,
    offline: bool = False,
    speed: float = 1.0,
) -> tuple[np.ndarray, int, str, str]:
    """Synthesize Moxa's natural male voice: ElevenLabs -> Clean Edge -> Local MLX/Kokoro.

    Returns ``(mono_float32_audio, sample_rate, backend_id, voice_id)``.
    """
    mode = os.environ.get("MOXA_VOICE_MODE", "auto").strip().lower()
    if offline or mode == "local" or is_local_voice_id(voice):
        return synth_offline_with_meta(text, voice=voice, speed=speed)

    # Tier 1: ElevenLabs when API key is configured (or explicitly requested).
    want_el = mode == "elevenlabs" or is_elevenlabs_voice(voice)
    if elevenlabs_configured() and (want_el or not (voice and voice.lower() in _MALE_ONLINE_LOWER)):
        try:
            return _synth_elevenlabs(text, voice=voice, speed=speed)
        except Exception as exc:
            logger.warning(
                "ElevenLabs TTS failed (%s); falling back to clean Edge male voice",
                exc,
            )

    # Tier 2: Clean zero-FX Edge Neural male voice (en-US-BrianMultilingualNeural).
    try:
        edge_voice = voice if (voice and voice.lower() in _MALE_ONLINE_LOWER) else None
        return _synth_online(text, voice=edge_voice, speed=speed)
    except Exception as exc:
        logger.warning(
            "Online Edge TTS failed (%s); falling back to local MLX/Kokoro male voice",
            exc,
        )
        return synth_offline_with_meta(text, voice=None, speed=speed)


def synth(
    text: str,
    voice: str | None = None,
    *,
    offline: bool = False,
    speed: float = 1.0,
) -> tuple[np.ndarray, int]:
    """Text -> (mono float32 audio, sample rate). Online natural male -> local male fallback."""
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
    assert np.allclose(fx(tone, sr), tone)
    y = fx(tone, sr, 1.0)
    assert y.shape == tone.shape and np.max(np.abs(y)) <= 0.91 and not np.allclose(y, tone)
    print("moxa voice ok")
    if len(sys.argv) > 1:
        a, r = synth(
            sys.argv[2] if len(sys.argv) > 2 else "I am Moxa. How can I help you today?"
        )
        open(sys.argv[1], "wb").write(wav_bytes(a, r))
        print("wrote", sys.argv[1])
