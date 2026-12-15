"""Shared audio post-processing helpers for local TTS backends."""

from __future__ import annotations

import numpy as np


def polish_speech_audio(
    samples: np.ndarray,
    sample_rate: int,
    *,
    target_rms: float = 0.12,
    peak_ceiling: float = 0.90,
    max_gain: float = 3.5,
    fade_ms: float = 8.0,
    trim_silence: bool = False,
    silence_threshold: float = 0.004,
    pad_ms: float = 25.0,
) -> np.ndarray:
    """Clean, level, and de-click a mono float32 TTS waveform."""
    audio = np.asarray(samples, dtype=np.float32).reshape(-1)
    if audio.size == 0:
        return audio

    if not np.isfinite(audio).all():
        audio = np.nan_to_num(
            audio, nan=0.0, posinf=peak_ceiling, neginf=-peak_ceiling
        )

    audio = audio - float(np.mean(audio))

    if trim_silence and sample_rate > 0:
        active = np.flatnonzero(np.abs(audio) > silence_threshold)
        if active.size > 0:
            margin = int(sample_rate * (pad_ms / 1000.0))
            start = max(0, int(active[0]) - margin)
            end = min(audio.size, int(active[-1]) + margin + 1)
            audio = audio[start:end]

    rms = float(np.sqrt(np.mean(audio * audio)))
    peak = float(np.max(np.abs(audio)))
    if rms > 1e-6 and peak > 1e-6:
        desired_gain = target_rms / rms
        max_safe_gain = peak_ceiling / peak
        gain = min(max(desired_gain, 0.25), max_gain, max_safe_gain)
        audio = audio * gain

    fade_samples = min(int(sample_rate * (fade_ms / 1000.0)), audio.size // 4)
    if fade_samples > 1:
        phase = np.linspace(0.0, np.pi, fade_samples, dtype=np.float32)
        ramp = 0.5 * (1.0 - np.cos(phase))
        audio = audio.copy()
        audio[:fade_samples] *= ramp
        audio[-fade_samples:] *= ramp[::-1]

    return np.clip(audio, -1.0, 1.0).astype(np.float32, copy=False)


__all__ = ["polish_speech_audio"]
