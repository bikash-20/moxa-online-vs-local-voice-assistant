"""Auto-discover available text-to-speech backends.

Mirrors ``speech/_discovery.py``, which does the same for speech-to-text. The
selection rules used to live in ``cli/_voice_chat.py``; they moved here so the
API server can reuse them instead of importing from the CLI package.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from moxa_persona.core.config import UltronConfig

logger = logging.getLogger(__name__)

# Priority order: local first, then cloud.
# NOTE: "kokoro" precedes "mlx_tts" in the automatic fallback chain so callers
# expecting the standard CPU-local fallback keep deterministic behavior; an
# explicit ``preferred="mlx_tts"`` (Moxa's Apple Silicon default) is always
# tried first.
TTS_BACKEND_ORDER = ("kokoro", "mlx_tts", "openai_tts", "cartesia", "elevenlabs")

# Voice IDs are backend-specific and NOT portable. ``speech.voice_id`` applies
# only to ``speech.tts_backend``; if synthesis falls back to another backend we
# use that backend's own male default rather than passing an unrecognized ID through.
BACKEND_DEFAULT_VOICE = {
    "mlx_tts": "Ryan",  # Native English male (Qwen3-TTS CustomVoice)
    "kokoro": "bm_george",  # British male
    "openai_tts": "onyx",  # deepest OpenAI male preset
    "cartesia": "",  # no safe static default; let Cartesia choose
    "elevenlabs": "JBFqnCBsd6RMkjVDRZzb",  # "George", British male
}


def default_voice_for(backend_id: str) -> str:
    """Return the fallback voice ID for *backend_id*, or an empty string."""
    return BACKEND_DEFAULT_VOICE.get(backend_id, "")


def _instantiate_tts_backend(
    key: str,
    backend_cls: Any,
    config: Optional["UltronConfig"] = None,
) -> Any:
    """Instantiate a TTS backend, forwarding speech config for backends that need it."""
    if key == "mlx_tts" and config is not None:
        speech = getattr(config, "speech", None)
        kwargs: dict[str, Any] = {}
        if speech is not None:
            if getattr(speech, "tts_model", ""):
                kwargs["model_id"] = speech.tts_model
            if getattr(speech, "voice_instruct", ""):
                kwargs["instruct"] = speech.voice_instruct
            if getattr(speech, "voice_ref_audio", ""):
                kwargs["ref_audio"] = speech.voice_ref_audio
            if getattr(speech, "voice_ref_text", ""):
                kwargs["ref_text"] = speech.voice_ref_text
            if getattr(speech, "language", ""):
                kwargs["language"] = speech.language
        return backend_cls(**kwargs)
    return backend_cls()


def get_tts_backend(
    preferred: str = "",
    *,
    attempted: Optional[set[str]] = None,
    config: Optional["UltronConfig"] = None,
) -> Optional[Any]:
    """Return the first healthy TTS backend, preferring *preferred*.

    ``attempted`` lets a caller carry state across calls so a backend that
    already failed is not retried; it is mutated in place.
    """
    # Import triggers built-in backend registration only when voice output is
    # actually requested.
    import moxa_persona.speech  # noqa: F401
    from moxa_persona.core.registry import TTSRegistry

    seen = attempted if attempted is not None else set()

    for key in dict.fromkeys((preferred, *TTS_BACKEND_ORDER)):
        if not key or key in seen:
            continue
        seen.add(key)
        if not TTSRegistry.contains(key):
            continue
        try:
            candidate = _instantiate_tts_backend(key, TTSRegistry.get(key), config)
            if candidate.health():
                return candidate
        except Exception:
            logger.debug("TTS backend %s unavailable", key, exc_info=True)
            continue
    return None


def voice_preferences(config: "UltronConfig") -> tuple[str, str, float]:
    """Resolve ``(tts_backend, voice_id, speed)`` from *config*."""
    speech = getattr(config, "speech", None)
    return (
        getattr(speech, "tts_backend", "kokoro") or "kokoro",
        getattr(speech, "voice_id", "") or "",
        float(getattr(speech, "voice_speed", 1.0)),
    )


__all__ = [
    "BACKEND_DEFAULT_VOICE",
    "TTS_BACKEND_ORDER",
    "default_voice_for",
    "get_tts_backend",
    "voice_preferences",
]
