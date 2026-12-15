"""Microphone recording with adaptive VAD and zero-underflow audio playback."""

from __future__ import annotations

import io
import math
import threading
import time
import wave
from collections import deque
from pathlib import Path
from typing import Any

_SAMPLE_RATE = 16000
_CHANNELS = 1
_CHUNK = 1024
_SILENCE_THRESHOLD = 500  # Baseline RMS below this → silence
_SILENCE_SECONDS = 2.2  # seconds of silence before auto-stop (allows thinking pauses)
_STARTUP_SILENCE_SECONDS = 6.0  # give up early if speech never begins
_MAX_RECORD_SECONDS = 60  # safety ceiling for longer spoken prompts
_PRE_SPEECH_SECONDS = 0.45  # audio preserved before detected speech onset
_CALIBRATION_SECONDS = 0.25  # ambient noise floor sampling window
# Apple Silicon MacBook speakers power down their amp during idle silence and
# need ~250-350ms to wake up cleanly without swallowing the first word.
_LEAD_PAD_MS = 350.0
_TAIL_PAD_MS = 100.0  # Trailing cushion so final consonants aren't truncated
_HARDWARE_DRAIN_SECONDS = 0.22  # CoreAudio output buffer settle time before stop()
_INTER_CHUNK_PAUSE_MS = 240.0  # Natural breath gap between separate sentence chunks
# Fixed 2048-frame callback block (~42.7ms at 48kHz) keeps Python GIL callback
# rate low (~23 Hz instead of >1500 Hz with blocksize=0 on macOS CoreAudio).
_OUTPUT_BLOCKSIZE = 2048


def _rms(data: bytes) -> float:
    """Compute RMS amplitude of 16-bit PCM bytes."""
    import struct

    n = len(data) // 2
    if n == 0:
        return 0.0
    shorts = struct.unpack(f"{n}h", data[: n * 2])
    return (sum(s * s for s in shorts) / n) ** 0.5


def record_until_silence(
    *,
    sample_rate: int = _SAMPLE_RATE,
    silence_threshold: int = _SILENCE_THRESHOLD,
    silence_seconds: float = _SILENCE_SECONDS,
    startup_silence_seconds: float = _STARTUP_SILENCE_SECONDS,
    max_seconds: float = _MAX_RECORD_SECONDS,
    adaptive_threshold: bool = True,
    return_empty_on_silence: bool = False,
) -> bytes:
    """Record from the default microphone until silence is detected."""
    try:
        import sounddevice as sd
    except ImportError:
        raise RuntimeError(
            "sounddevice is required for voice input. "
            "Install with: pip install sounddevice"
        )

    chunks_per_second = sample_rate / _CHUNK
    silence_chunks = max(1, int(silence_seconds * chunks_per_second))
    startup_silence_chunks = max(1, int(startup_silence_seconds * chunks_per_second))
    max_chunks = max(1, int(max_seconds * chunks_per_second))

    use_adaptive = adaptive_threshold and chunks_per_second >= 4.0
    calibration_chunks = max(3, int(_CALIBRATION_SECONDS * chunks_per_second))
    pre_speech_maxlen = max(1, int(_PRE_SPEECH_SECONDS * chunks_per_second))

    frames: list[bytes] = []
    pre_speech: deque[bytes] = deque(maxlen=pre_speech_maxlen)
    ambient_samples: list[float] = []
    start_threshold = float(silence_threshold)
    continue_threshold = float(silence_threshold)
    calibrated = False

    silence_count = 0
    total_reads = 0
    has_speech = False

    with sd.RawInputStream(
        samplerate=sample_rate,
        channels=_CHANNELS,
        dtype="int16",
        blocksize=_CHUNK,
    ) as stream:
        for _ in range(max_chunks):
            raw, _ = stream.read(_CHUNK)
            data = bytes(raw)
            total_reads += 1

            amplitude = _rms(data)

            if not has_speech:
                if use_adaptive and not calibrated:
                    if amplitude > start_threshold:
                        has_speech = True
                        continue_threshold = max(140.0, start_threshold * 0.55)
                        frames.extend(pre_speech)
                        frames.append(data)
                        silence_count = 0
                        continue
                    ambient_samples.append(amplitude)
                    pre_speech.append(data)
                    if len(ambient_samples) >= calibration_chunks:
                        ordered = sorted(ambient_samples)
                        floor_idx = max(0, len(ordered) // 4)
                        noise_floor = ordered[floor_idx]
                        if noise_floor > 0.0:
                            quiet_floor = min(
                                float(silence_threshold),
                                noise_floor * 2.5 + 120.0,
                            )
                            adapted = max(noise_floor * 2.0 + 110.0, quiet_floor)
                            start_threshold = max(200.0, min(2000.0, adapted))
                            continue_threshold = max(
                                140.0,
                                max(noise_floor * 1.35 + 60.0, start_threshold * 0.55),
                            )
                        calibrated = True
                elif amplitude > start_threshold:
                    has_speech = True
                    if use_adaptive:
                        continue_threshold = min(
                            continue_threshold,
                            max(140.0, start_threshold * 0.55),
                        )
                    frames.extend(pre_speech)
                    frames.append(data)
                    silence_count = 0
                else:
                    pre_speech.append(data)

                if not has_speech and total_reads >= startup_silence_chunks:
                    break
            else:
                frames.append(data)
                if amplitude > continue_threshold:
                    silence_count = 0
                else:
                    silence_count += 1
                    if silence_count >= silence_chunks:
                        break

    if not has_speech:
        if return_empty_on_silence:
            return b""
        frames = list(pre_speech)

    return _frames_to_wav(frames, sample_rate)


def _frames_to_wav(frames: list[bytes], sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(_CHANNELS)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"".join(frames))
    return buf.getvalue()


def _decode_audio_bytes(audio: bytes, sample_rate: int) -> tuple[Any, int]:
    import numpy as np
    import soundfile as sf

    buf = io.BytesIO(audio)
    try:
        data, sr = sf.read(buf, dtype="float32")
    except Exception:
        import struct

        n = len(audio) // 2
        data = (
            np.array(struct.unpack(f"{n}h", audio[: n * 2]), dtype="float32") / 32768.0
        )
        sr = sample_rate
    return np.asarray(data, dtype="float32"), int(sr)


def _pad_silence(data: Any, sample_rate: int, lead_ms: float, tail_ms: float) -> Any:
    import numpy as np

    if data.size == 0 or sample_rate <= 0:
        return data
    lead = int(sample_rate * (lead_ms / 1000.0))
    tail = int(sample_rate * (tail_ms / 1000.0))
    if lead <= 0 and tail <= 0:
        return data
    if data.ndim == 1:
        return np.pad(data, (lead, tail), mode="constant")
    return np.pad(data, ((lead, tail), (0, 0)), mode="constant")


def _query_native_output_format(
    sd: Any, fallback_sr: int, fallback_channels: int
) -> tuple[int, int]:
    """Return the default output device's native (sample_rate, channels)."""
    query = getattr(sd, "query_devices", None)
    if not callable(query):
        return fallback_sr, fallback_channels
    try:
        info = query(kind="output")
        if isinstance(info, dict):
            native_sr = int(round(float(info.get("default_samplerate") or 0)))
            max_ch = int(info.get("max_output_channels") or 0)
            target_sr = native_sr if native_sr >= 8000 else fallback_sr
            target_ch = (
                2
                if (fallback_channels == 1 and max_ch >= 2)
                else (
                    min(fallback_channels, max_ch)
                    if max_ch >= 1
                    else fallback_channels
                )
            )
            return target_sr, target_ch
    except Exception:
        pass
    return fallback_sr, fallback_channels


def _prepare_output_frames(
    data: Any, src_sr: int, dst_sr: int, dst_channels: int
) -> Any:
    """Resample and channel-match float32 audio cleanly for native hardware playback."""
    import numpy as np

    arr = np.asarray(data, dtype=np.float32)
    if arr.size == 0:
        return np.zeros((0, dst_channels), dtype=np.float32)

    frames = arr.reshape(-1, 1) if arr.ndim == 1 else arr

    if src_sr > 0 and dst_sr > 0 and src_sr != dst_sr:
        gcd = math.gcd(dst_sr, src_sr)
        up = dst_sr // gcd
        down = src_sr // gcd
        try:
            from scipy.signal import resample_poly

            frames = resample_poly(frames, up, down, axis=0).astype(
                np.float32, copy=False
            )
        except Exception:
            out_len = max(1, int(round(frames.shape[0] * dst_sr / src_sr)))
            x_old = np.linspace(0.0, 1.0, frames.shape[0], dtype=np.float64)
            x_new = np.linspace(0.0, 1.0, out_len, dtype=np.float64)
            cols = [
                np.interp(x_new, x_old, frames[:, c]).astype(np.float32)
                for c in range(frames.shape[1])
            ]
            frames = np.column_stack(cols)

    src_ch = frames.shape[1]
    if src_ch == 1 and dst_channels == 2:
        frames = np.repeat(frames, 2, axis=1)
    elif src_ch > dst_channels:
        frames = frames[:, :dst_channels]
    elif src_ch < dst_channels:
        pad = np.zeros((frames.shape[0], dst_channels - src_ch), dtype=np.float32)
        frames = np.concatenate([frames, pad], axis=1)

    return np.ascontiguousarray(np.clip(frames, -1.0, 1.0), dtype=np.float32)


def play_audio_file(path: str | Path) -> None:
    """Decode and play an audio file using its own sample rate."""
    try:
        import sounddevice as sd
        import soundfile as sf
    except ImportError:
        raise RuntimeError(
            "sounddevice and soundfile are required for audio playback. "
            "Install with: pip install 'openjarvis[speech]'"
        ) from None

    data, sample_rate = sf.read(str(path), dtype="float32")
    try:
        sd.play(data, sample_rate)
        sd.wait()
    finally:
        sd.stop()


def play_wav(audio: bytes, sample_rate: int = 24000) -> None:
    """Play raw WAV bytes cleanly through the default output device."""
    try:
        import sounddevice as sd
        import soundfile as sf  # noqa: F401
    except ImportError:
        raise RuntimeError(
            "sounddevice, numpy, and soundfile are required for voice output. "
            "Install with: pip install sounddevice numpy soundfile"
        )

    data, sr = _decode_audio_bytes(audio, sample_rate)
    src_ch = 1 if data.ndim == 1 else data.shape[1]
    dst_sr, dst_ch = _query_native_output_format(sd, sr, src_ch)
    frames = _prepare_output_frames(data, sr, dst_sr, dst_ch)
    padded = _pad_silence(frames, dst_sr, _LEAD_PAD_MS, _TAIL_PAD_MS)
    try:
        sd.play(padded, dst_sr)
        sd.wait()
    finally:
        sd.stop()


def play_pcm(samples: Any, sample_rate: int = 24000) -> None:
    """Play mono/stereo float32 samples natively with speaker wake-up cushion."""
    try:
        import sounddevice as sd
    except ImportError:
        raise RuntimeError("sounddevice is required for voice output.")

    src_ch = 1 if getattr(samples, "ndim", 1) == 1 else samples.shape[1]
    dst_sr, dst_ch = _query_native_output_format(sd, sample_rate, src_ch)
    frames = _prepare_output_frames(samples, sample_rate, dst_sr, dst_ch)
    padded = _pad_silence(frames, dst_sr, _LEAD_PAD_MS, _TAIL_PAD_MS)
    try:
        sd.play(padded, dst_sr)
        sd.wait()
    finally:
        sd.stop()


class ContinuousAudioPlayer:
    """Zero-underflow callback-driven output stream for continuous TTS playback."""

    def __init__(self, inter_chunk_pause_ms: float = _INTER_CHUNK_PAUSE_MS) -> None:
        self._pause_ms = inter_chunk_pause_ms
        self._stream: Any = None
        self._sample_rate: int = 0
        self._channels: int = 0
        self._played_any: bool = False
        self._lock = threading.Lock()
        self._queue: deque[Any] = deque()
        self._current: Any = None
        self._offset: int = 0
        self._drained = threading.Event()
        self._drained.set()
        self._callback_driven: bool = False

    def __enter__(self) -> "ContinuousAudioPlayer":
        return self

    def _audio_callback(self, outdata: Any, frames: int, time_info: Any, status: Any):
        del time_info, status
        written = 0
        with self._lock:
            while written < frames:
                if self._current is None:
                    if not self._queue:
                        break
                    self._current = self._queue.popleft()
                    self._offset = 0
                remaining_cur = self._current.shape[0] - self._offset
                take = min(frames - written, remaining_cur)
                outdata[written : written + take] = self._current[
                    self._offset : self._offset + take
                ]
                written += take
                self._offset += take
                if self._offset >= self._current.shape[0]:
                    self._current = None
                    self._offset = 0
            if written < frames:
                outdata[written:] = 0.0
                if self._current is None and not self._queue:
                    self._drained.set()

    def _ensure_stream(self, sample_rate: int, channels: int) -> Any:
        import numpy as np
        import sounddevice as sd

        dst_sr, dst_ch = _query_native_output_format(sd, sample_rate, channels)
        if (
            self._stream is not None
            and self._sample_rate == dst_sr
            and self._channels == dst_ch
        ):
            return self._stream

        self.close()
        self._sample_rate = dst_sr
        self._channels = dst_ch
        lead_frames = int(dst_sr * (_LEAD_PAD_MS / 1000.0))

        try:
            stream = sd.OutputStream(
                samplerate=dst_sr,
                channels=dst_ch,
                dtype="float32",
                blocksize=_OUTPUT_BLOCKSIZE,
                latency="high",
                callback=self._audio_callback,
            )
            self._callback_driven = True
        except TypeError:
            stream = sd.OutputStream(
                samplerate=dst_sr,
                channels=dst_ch,
                dtype="float32",
            )
            self._callback_driven = False

        if self._callback_driven:
            if lead_frames > 0:
                self._enqueue_frames(np.zeros((lead_frames, dst_ch), dtype="float32"))
            stream.start()
        else:
            stream.start()
            if lead_frames > 0:
                stream.write(np.zeros((lead_frames, dst_ch), dtype="float32"))

        self._stream = stream
        return stream

    def _enqueue_frames(self, frames: Any) -> None:
        import numpy as np

        chunk = np.ascontiguousarray(frames, dtype="float32")
        if chunk.size == 0:
            return
        with self._lock:
            self._queue.append(chunk)
            self._drained.clear()

    def write_pcm(
        self,
        samples: Any,
        sample_rate: int = 24000,
        *,
        pause_before_ms: float = 0.0,
    ) -> None:
        """Resample and enqueue decoded float32 PCM samples onto the active stream."""
        import numpy as np

        data = np.asarray(samples, dtype="float32")
        if data.size == 0:
            return
        src_ch = 1 if data.ndim == 1 else data.shape[1]
        stream = self._ensure_stream(int(sample_rate), src_ch)
        frames = _prepare_output_frames(
            data, int(sample_rate), self._sample_rate, self._channels
        )

        if self._played_any and pause_before_ms > 0:
            gap_frames = int(self._sample_rate * (pause_before_ms / 1000.0))
            if gap_frames > 0:
                gap = np.zeros((gap_frames, self._channels), dtype="float32")
                if self._callback_driven:
                    self._enqueue_frames(gap)
                else:
                    stream.write(gap)

        if self._callback_driven:
            self._enqueue_frames(frames)
        else:
            stream.write(frames)
        self._played_any = True

    def write_wav(self, audio: bytes, sample_rate: int = 24000) -> None:
        """Decode and enqueue one WAV chunk with natural inter-sentence spacing."""
        data, sr = _decode_audio_bytes(audio, sample_rate)
        self.write_pcm(data, sr, pause_before_ms=self._pause_ms)

    def drain(self) -> None:
        """Wait cleanly until all queued audio finishes playing out of the speakers."""
        if not self._callback_driven or self._stream is None:
            return
        while not self._drained.wait(timeout=0.03):
            pass
        time.sleep(_HARDWARE_DRAIN_SECONDS)

    def close(self, *, abort: bool = False) -> None:
        """Drain (or abort on interrupt) and close the underlying audio stream."""
        stream = self._stream
        self._stream = None
        if stream is None:
            return
        try:
            if abort:
                with self._lock:
                    self._queue.clear()
                    self._current = None
                    self._offset = 0
                    self._drained.set()
                stream.abort()
            else:
                if self._sample_rate > 0 and self._channels > 0:
                    import numpy as np

                    tail_frames = int(self._sample_rate * (_TAIL_PAD_MS / 1000.0))
                    if tail_frames > 0:
                        tail = np.zeros((tail_frames, self._channels), dtype="float32")
                        if self._callback_driven:
                            self._enqueue_frames(tail)
                        else:
                            stream.write(tail)
                if self._callback_driven:
                    try:
                        while not self._drained.wait(timeout=0.03):
                            pass
                        time.sleep(_HARDWARE_DRAIN_SECONDS)
                    except BaseException:
                        with self._lock:
                            self._queue.clear()
                            self._current = None
                            self._offset = 0
                            self._drained.set()
                        stream.abort()
                        raise
                stream.stop()
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close(abort=exc_type is not None)


__all__ = [
    "ContinuousAudioPlayer",
    "play_audio_file",
    "play_pcm",
    "play_wav",
    "record_until_silence",
]
