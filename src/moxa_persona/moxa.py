"""Voice identification: Moxa answers only its owner's voice.

On first start (or "learn my voice") the owner talks three times; Ultron keeps
a voiceprint (the average speaker embedding) in ~/.openjarvis/voiceid/. After that
every utterance is compared with it, and other voices (its own echo, the TV,
other people) are ignored.

Model: WeSpeaker ResNet34 trained on VoxCeleb (CC BY 4.0), run with onnxruntime.
Input is 80-band Kaldi-style log-mel filterbanks, computed here with numpy.
Without the model or a voiceprint, everyone is let through (the feature is off).
"""

from __future__ import annotations

import logging
import os
from functools import lru_cache

import numpy as np

from moxa_persona.core.paths import get_config_dir

log = logging.getLogger("moxa_persona.moxa")
DIR = get_config_dir() / "voiceid"
MODEL = DIR / "voxceleb_resnet34_LM.onnx"
PRINT = DIR / "owner.npy"
# Owner scored 0.36-0.54 live (enrolled in the window, heard by the desktop mic);
# softer late-night speech can dip into 0.24-0.30, while other voices score ~0.08-0.16.
# Override with MOXA_VOICE_ID or ULTRON_VOICE_ID.
THRESHOLD = float(
    os.environ.get("MOXA_VOICE_ID", os.environ.get("ULTRON_VOICE_ID", "0.22"))
)
MIN_SECONDS = 0.8  # shorter clips ("yes", "stop") can't be judged: let them through
SR = 16000
# Read-aloud lines for learning a voice, like phone assistants use.
LINES = [
    "Moxa, what's the weather like today?",
    "Moxa, open my email and read the latest message.",
    "Moxa, set a timer for ten minutes and remind me to stretch.",
]


@lru_cache(maxsize=1)
def _mel_bank() -> np.ndarray:
    """Kaldi's 80 triangular mel filters over 256 FFT bins (20 Hz to 8 kHz)."""

    def mel(f):
        return 1127.0 * np.log(1.0 + np.asarray(f) / 700.0)

    edges = np.linspace(mel(20.0), mel(SR / 2), 82)
    bins = mel(np.arange(256) * SR / 512)
    lo, mid, hi = edges[:-2, None], edges[1:-1, None], edges[2:, None]
    up = (bins - lo) / (mid - lo)
    down = (hi - bins) / (hi - mid)
    return np.maximum(0.0, np.minimum(up, down))  # (80, 256)


def _trim_active_speech(audio: np.ndarray) -> np.ndarray:
    """Strip leading/trailing room noise and long pauses before computing embeddings.

    The HUD MediaRecorder can buffer up to 12 s of idle room noise before speech starts;
    feeding all of those silent frames into WeSpeaker dilutes the speaker embedding by
    ~0.20 cosine similarity and causes false owner rejections.
    """
    if len(audio) < 400:
        return audio
    hop, win = 160, 400
    n = 1 + (len(audio) - win) // hop
    if n <= 1:
        return audio
    frames = audio[np.arange(win)[None, :] + hop * np.arange(n)[:, None]]
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    peak = float(np.max(rms))
    if not np.isfinite(peak) or peak <= 1e-6:
        return audio
    floor = float(np.percentile(rms, 20))
    thresh = max(peak * 0.12, floor * 2.5, 1e-4)
    active = np.where(rms >= thresh)[0]
    if len(active) == 0:
        return audio
    pad = 15  # 150 ms context around active speech frames
    keep = np.zeros(n, dtype=bool)
    for idx in active:
        keep[max(0, idx - pad) : min(n, idx + pad + 1)] = True
    sample_keep = np.zeros(len(audio), dtype=bool)
    for idx in np.where(keep)[0]:
        sample_keep[idx * hop : min(len(audio), idx * hop + win)] = True
    trimmed = audio[sample_keep]
    return trimmed if len(trimmed) >= int(0.4 * SR) else audio


def fbank(audio: np.ndarray) -> np.ndarray:
    """(frames, 80) log-mel features, mean-normalized, like Kaldi/WeSpeaker."""
    speech = _trim_active_speech(np.nan_to_num(np.asarray(audio, dtype=np.float32)))
    x = speech.astype(np.float64) * 32768.0
    n = 1 + (len(x) - 400) // 160
    if n < 1:
        x = np.pad(x, (0, max(0, 400 - len(x))))
        n = 1
    frames = x[np.arange(400)[None, :] + 160 * np.arange(n)[:, None]]
    frames -= frames.mean(axis=1, keepdims=True)
    frames[:, 1:] -= 0.97 * frames[:, :-1].copy()
    frames[:, 0] *= 0.03
    window = (0.5 - 0.5 * np.cos(2 * np.pi * np.arange(400) / 399)) ** 0.85
    power = np.abs(np.fft.rfft(frames * window, 512)) ** 2
    # Apple Accelerate BLAS emits spurious FPU matmul warnings on sparse mel matrices.
    with np.errstate(divide="ignore", over="ignore", invalid="ignore"):
        mel_energies = power[:, :256] @ _mel_bank().T
    mel_energies = np.nan_to_num(mel_energies, nan=0.0, posinf=1e18, neginf=0.0)
    feats = np.log(np.maximum(mel_energies, 1.19e-7))
    return (feats - feats.mean(axis=0)).astype(np.float32)


URL = (
    "https://huggingface.co/Wespeaker/wespeaker-voxceleb-resnet34-LM"
    "/resolve/main/voxceleb_resnet34_LM.onnx"
)
SHA256 = "7bb2f06e9df17cdf1ef14ee8a15ab08ed28e8d0ef5054ee135741560df2ec068"


def ensure_model() -> bool:
    """Download the 26 MB model once (fixed URL, hash-checked). True if present."""
    if MODEL.exists():
        return True
    import hashlib

    import httpx

    try:
        DIR.mkdir(parents=True, exist_ok=True)
        tmp = MODEL.with_suffix(".part")
        r = httpx.get(URL, follow_redirects=True, timeout=120)
        r.raise_for_status()
        tmp.write_bytes(r.content)
        if hashlib.sha256(tmp.read_bytes()).hexdigest() != SHA256:
            tmp.unlink()
            log.warning("Voice model download didn't match its checksum")
            return False
        tmp.replace(MODEL)
        return True
    except Exception as exc:
        log.warning("Voice model download failed: %s", exc)
        return False


@lru_cache(maxsize=1)
def _session():
    import onnxruntime as ort

    return ort.InferenceSession(str(MODEL), providers=["CPUExecutionProvider"])


def embed(audio: np.ndarray) -> np.ndarray:
    """Unit-length 256-number voiceprint of one clip (16 kHz float audio)."""
    out = _session().run(None, {"feats": fbank(audio)[None]})[0][0]
    norm = float(np.linalg.norm(out))
    if not np.isfinite(norm) or norm <= 0.0:
        raise ValueError("Voice embedding norm is zero or non-finite")
    return out / norm


def enroll(clips: list[np.ndarray]) -> None:
    """Save the owner's voiceprint: the average of a few clips of them talking."""
    mean = np.mean([embed(c) for c in clips], axis=0)
    DIR.mkdir(parents=True, exist_ok=True)
    np.save(PRINT, mean / np.linalg.norm(mean))
    _owner.cache_clear()


def forget() -> bool:
    """Delete the voiceprint (everyone is heard again). True if there was one."""
    had = PRINT.exists()
    PRINT.unlink(missing_ok=True)
    _owner.cache_clear()
    return had


@lru_cache(maxsize=1)
def _owner() -> np.ndarray | None:
    return np.load(PRINT) if PRINT.exists() else None


def active() -> bool:
    return MODEL.exists() and _owner() is not None


def score(audio: np.ndarray) -> float | None:
    """Similarity to the owner (about -1..1), or None when it can't be judged."""
    if not active() or len(audio) < MIN_SECONDS * SR:
        return None
    val = float(embed(audio) @ _owner())
    return val if np.isfinite(val) else None


def check_owner(audio: np.ndarray) -> tuple[bool, float | None]:
    """Return (allowed, score); fails open on model errors or non-finite scores."""
    try:
        s = score(audio)
    except Exception as exc:  # a broken model must never make Moxa deaf
        log.warning("Voice ID failed: %s", exc)
        return True, None
    if s is None or not np.isfinite(s):
        return True, None
    if s < THRESHOLD:
        log.warning(
            "Voice ID rejected clip: score %.2f < threshold %.2f", s, THRESHOLD
        )
        return False, s
    log.info("Voice ID accepted clip: score %.2f >= threshold %.2f", s, THRESHOLD)
    return True, s


def is_owner(audio: np.ndarray) -> bool:
    """True unless voice ID is on and this clearly isn't the owner speaking."""
    ok, _s = check_owner(audio)
    return ok
