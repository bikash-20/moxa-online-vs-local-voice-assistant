"""Voice input/output helpers for Moxa's interactive chat session.

Supports:
- Strict male-voice local TTS on Apple Silicon MLX Qwen3-TTS (``Ryan``, ``Aiden``,
  ``Dylan``, ``Eric``, ``Uncle_Fu``) via native gapless streaming into the 48 kHz
  stereo ``ContinuousAudioPlayer`` (zero first-line cutoff, zero PortAudio crackle).
- Automatic CPU-local Kokoro fallback with male voices (``bm_daniel``, ``am_michael``,
  ``bm_george``, ``bm_lewis``, ``bm_fable``, ``am_adam``, ``am_fenrir``).
- Automatic Markdown / code / URL speech normalization so replies sound natural.
- TTY ``stdin`` flushing after playback so stray keypresses never auto-interrupt.
"""

from __future__ import annotations

import logging
import os
import queue
import re
import sys
import threading
from datetime import datetime
from typing import Any, Optional

from rich.markup import escape

logger = logging.getLogger(__name__)

VOICE_EXIT = object()

_SENTENCE_BREAK = re.compile(r"(?<=[.!?…])\s+")
_MIN_SPEECH_CHUNK_CHARS = 20

# Only local backends are warmed up with a real synthesis: for API backends
# it would be a billed request the user never asked for.
_LOCAL_TTS_BACKENDS = frozenset({"kokoro", "mlx_tts"})

# Strictly male voices permitted by Moxa's /voice selector.
ALLOWED_MALE_VOICES: dict[str, tuple[str, ...]] = {
    "mlx_tts": ("Ryan", "Aiden", "Dylan", "Eric", "Uncle_Fu"),
    "kokoro": (
        "bm_daniel",
        "am_michael",
        "bm_george",
        "bm_lewis",
        "bm_fable",
        "am_adam",
        "am_fenrir",
    ),
    "openai_tts": ("onyx", "echo", "ash"),
}

# Backend selection is shared with the API server and lives in
# moxa_persona.speech._tts_discovery. Keep lazy to avoid pulling numpy into bare CLI.
_LAZY_TTS_NAMES = {
    "_TTS_BACKEND_ORDER": "TTS_BACKEND_ORDER",
    "_BACKEND_DEFAULT_VOICE": "BACKEND_DEFAULT_VOICE",
}


def __getattr__(name: str) -> Any:
    target = _LAZY_TTS_NAMES.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from moxa_persona.speech import _tts_discovery

    return getattr(_tts_discovery, target)


def _terminal_safe_text(value: object) -> str:
    """Remove terminal controls and escape Rich markup from dynamic text."""
    printable = "".join(
        char for char in str(value) if char in ("\n", "\t") or char.isprintable()
    )
    return escape(printable)


def _flush_tty_stdin() -> None:
    """Discard any buffered keypresses that arrived while Moxa was speaking."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return
        import termios

        termios.tcflush(sys.stdin.fileno(), termios.TCIFLUSH)
    except Exception:
        pass


def local_time_greeting() -> str:
    """Return a concise male-voiced Moxa startup greeting matching local time."""
    hour = datetime.now().hour
    if 5 <= hour < 12:
        salutation = "Good morning"
    elif 12 <= hour < 17:
        salutation = "Good afternoon"
    else:
        salutation = "Good evening"
    return f"{salutation}. Moxa is online and ready."


def _normalize_if_markup(text: str) -> str:
    """Normalize Markdown/code/URLs while preserving plain sentences verbatim."""
    markers = ("`", "*", "#", "[", "http://", "https://", "```")
    if not text or not any(tok in text for tok in markers):
        return text
    from moxa_persona.speech._text_normalize import normalize_for_speech

    return normalize_for_speech(text) or text


def persist_speech_setting(key: str, value: str | float, config: Any = None) -> bool:
    """Persist a ``[speech]`` setting in Moxa's active ``config.toml``."""
    from moxa_persona.core.paths import get_config_path

    cfg_path = getattr(config, "_config_path", None) or get_config_path()
    try:
        if not cfg_path.exists():
            return False
        raw = cfg_path.read_text(encoding="utf-8")
        formatted = f'"{value}"' if isinstance(value, str) else f"{value:g}"
        lines = raw.splitlines()
        in_speech = False
        speech_idx = None
        for idx, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("[") and stripped.endswith("]"):
                if in_speech:
                    lines.insert(idx, f"{key} = {formatted}")
                    cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                    return True
                in_speech = stripped == "[speech]"
                if in_speech:
                    speech_idx = idx
                continue
            if in_speech and stripped.split("=")[0].strip() == key:
                lines[idx] = f"{key} = {formatted}"
                cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
                return True
        if in_speech and speech_idx is not None:
            lines.append(f"{key} = {formatted}")
        else:
            lines.extend(["", "[speech]", f"{key} = {formatted}"])
        cfg_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return True
    except OSError:
        return False


class VoiceSession:
    """Cache healthy speech backends for one interactive chat session."""

    def __init__(self, config: object | None = None) -> None:
        self._config = config
        self._stt_resolved = False
        self._stt_backend: Any = None
        self._tts_backend: Any = None
        self._tts_attempted: set[str] = set()
        self._voice_prefs: tuple[str, str, float] | None = None
        self._voice_warned: set[str] = set()
        self._stt_lock = threading.RLock()
        self._tts_lock = threading.RLock()
        self._synthesis_lock = threading.Lock()

    def _synthesize(
        self,
        backend: Any,
        text: str,
        synth_kwargs: dict[str, Any],
        *,
        cancel_event: threading.Event | None = None,
    ) -> Any:
        """Serialize generation across replies and cancel work waiting for a slot."""
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Speech synthesis cancelled")
            if self._synthesis_lock.acquire(timeout=0.05):
                break
        try:
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("Speech synthesis cancelled")
            return backend.synthesize(text, **synth_kwargs)
        finally:
            self._synthesis_lock.release()

    def warm_up(self, *, include_stt: bool = False) -> None:
        """Load the local TTS (and optionally STT) model in a background thread."""
        threading.Thread(
            target=self._warm_up,
            kwargs={"include_stt": include_stt},
            name="voice-warmup",
            daemon=True,
        ).start()

    def _warm_up(self, *, include_stt: bool = True) -> None:
        if include_stt:
            with self._stt_lock:
                try:
                    stt = self.get_stt_backend()
                    ensure_model = getattr(stt, "_ensure_model", None)
                    if callable(ensure_model):
                        ensure_model()
                except Exception:
                    logger.debug("STT warm-up failed", exc_info=True)
        with self._tts_lock:
            try:
                backend = self.get_tts_backend()
                backend_id = getattr(backend, "backend_id", "")
                if backend_id == "mlx_tts":
                    ensure_model = getattr(backend, "_ensure_model", None)
                    if callable(ensure_model):
                        ensure_model()
                elif backend_id in _LOCAL_TTS_BACKENDS:
                    self._synthesize(backend, "Ok.", self.synth_kwargs_for(backend))
            except Exception:
                logger.debug("TTS warm-up failed", exc_info=True)

    def get_stt_backend(self) -> Any:
        """Resolve and health-check STT once, then reuse the loaded backend."""
        with self._stt_lock:
            if not self._stt_resolved:
                from moxa_persona.core.config import load_config
                from moxa_persona.speech._discovery import get_speech_backend

                config = self._config if self._config is not None else load_config()
                self._stt_backend = get_speech_backend(config)
                self._stt_resolved = True
            return self._stt_backend

    def get_stt_language(self) -> Optional[str]:
        """Return the configured ``speech.language``, or None to auto-detect."""
        from moxa_persona.core.config import load_config

        config = self._config if self._config is not None else load_config()
        return (getattr(config.speech, "language", "") or "").strip() or None

    def get_tts_backend(self) -> Any:
        """Return a cached healthy TTS backend, falling through once per key."""
        with self._tts_lock:
            if self._tts_backend is not None:
                return self._tts_backend

            from moxa_persona.speech._tts_discovery import get_tts_backend

            preferred, _, _ = self.get_voice_preferences()
            self._tts_backend = get_tts_backend(
                preferred, attempted=self._tts_attempted, config=self._config
            )
            return self._tts_backend

    def synth_kwargs_for(self, backend: Any, console: Any = None) -> dict[str, Any]:
        """Keyword arguments for ``backend.synthesize`` from the voice config."""
        voice_id, speed = self.voice_for_backend(backend, console)
        synth_kwargs: dict[str, Any] = {"output_format": "wav", "speed": speed}
        if voice_id:
            synth_kwargs["voice_id"] = voice_id
        return synth_kwargs

    def get_voice_preferences(self) -> tuple[str, str, float]:
        """Resolve configured (tts_backend, voice_id, speed), cached per session."""
        if self._voice_prefs is None:
            from moxa_persona.core.config import load_config
            from moxa_persona.speech._tts_discovery import voice_preferences

            config = self._config if self._config is not None else load_config()
            self._voice_prefs = voice_preferences(config)
        return self._voice_prefs

    def set_voice(
        self,
        voice_id: str,
        *,
        backend: str | None = None,
        speed: float | None = None,
        persist: bool = True,
    ) -> tuple[str, str, float]:
        """Switch Moxa's active male voice (strictly rejects female voices)."""
        cur_backend, cur_voice, cur_speed = self.get_voice_preferences()
        new_backend = (backend or cur_backend).strip().lower()
        new_speed = cur_speed if speed is None else max(0.5, min(float(speed), 2.0))
        candidate = voice_id.strip() if voice_id else cur_voice

        # Auto-infer backend if caller passed a known male voice from another backend.
        if backend is None and candidate:
            low = candidate.lower()
            for b_key, voices in ALLOWED_MALE_VOICES.items():
                match = next((v for v in voices if v.lower() == low), None)
                if match is not None:
                    new_backend = b_key
                    candidate = match
                    break

        allowed = ALLOWED_MALE_VOICES.get(new_backend)
        if allowed and candidate:
            match = next((v for v in allowed if v.lower() == candidate.lower()), None)
            if match is None:
                raise ValueError(
                    f"Voice {candidate!r} is not accepted — Moxa uses male voices "
                    f"only. Approved {new_backend} male voices: {', '.join(allowed)}."
                )
            candidate = match
        elif allowed and not candidate:
            candidate = allowed[0]

        if new_backend != cur_backend:
            self._tts_backend = None
            self._tts_attempted.clear()
        self._voice_prefs = (new_backend, candidate, new_speed)
        if persist:
            persist_speech_setting("tts_backend", new_backend, self._config)
            persist_speech_setting("voice_id", candidate, self._config)
            persist_speech_setting("voice_speed", new_speed, self._config)
        return self._voice_prefs

    def voice_for_backend(self, backend: Any, console: Any = None) -> tuple[str, float]:
        """Return the voice ID valid for ``backend``, plus the configured speed."""
        want_backend, voice_id, speed = self.get_voice_preferences()
        active = getattr(backend, "backend_id", "") or ""
        if active == want_backend:
            return voice_id, speed

        from moxa_persona.speech._tts_discovery import default_voice_for

        substitute = default_voice_for(active)
        if console is not None and active not in self._voice_warned:
            self._voice_warned.add(active)
            console.print(
                f"[dim yellow]Voice: {want_backend!r} unavailable — using "
                f"{active!r} with its male default voice "
                f"({substitute or 'backend default'}).[/dim yellow]"
            )
        return substitute, speed

    def discard_tts_backend(self) -> None:
        """Forget a backend that failed synthesis and allow the next fallback."""
        self._tts_backend = None


def handle_voice_command(
    raw: str, console: Any, session: VoiceSession | None
) -> bool:
    """Handle ``/voice ...`` slash commands inside ``moxa chat``."""
    parts = raw.strip().split()
    if not parts or parts[0].lower() != "/voice":
        return False

    if session is None:
        console.print(
            "[yellow]Voice mode is off. Restart with `moxa chat --voice`.[/yellow]"
        )
        return True

    sub = parts[1].lower() if len(parts) > 1 else "status"
    if sub in ("status", "info"):
        backend, voice_id, speed = session.get_voice_preferences()
        mode = os.environ.get("MOXA_VOICE_MODE", "auto")
        console.print(
            f"[cyan]Voice:[/cyan] backend=[bold]{backend}[/bold]  "
            f"speaker=[bold]{voice_id}[/bold] (male-only)  "
            f"speed=[bold]{speed:g}x[/bold]  mode=[bold]{mode}[/bold]"
        )
        return True

    if sub in ("list", "voices"):
        mlx_list = ", ".join(ALLOWED_MALE_VOICES["mlx_tts"])
        kokoro_list = ", ".join(ALLOWED_MALE_VOICES["kokoro"])
        console.print(
            "[bold]Approved Moxa Male Voices:[/bold]\n"
            f"  MLX Qwen3-TTS (local primary): {mlx_list}\n"
            f"  Kokoro CPU (local fallback):   {kokoro_list}\n"
            "  Use [cyan]/voice set Ryan[/cyan] or [cyan]/voice set bm_daniel[/cyan]."
        )
        return True

    if sub == "set" and len(parts) >= 3:
        target = parts[2]
        try:
            b, v, sp = session.set_voice(target)
            console.print(
                f"[green]Voice updated:[/green] {b} / [bold]{v}[/bold] ({sp:g}x)"
            )
        except ValueError as exc:
            console.print(f"[red]{_terminal_safe_text(exc)}[/red]")
        return True

    if sub == "speed" and len(parts) >= 3:
        try:
            _, cur_voice, _ = session.get_voice_preferences()
            b, v, sp = session.set_voice(cur_voice, speed=float(parts[2]))
            console.print(
                f"[green]Voice speed set to {sp:g}x[/green] ({b} / {v})"
            )
        except ValueError:
            console.print("[red]Usage: /voice speed <0.5..2.0>[/red]")
        return True

    if sub == "backend" and len(parts) >= 3:
        target_b = parts[2].lower()
        if target_b not in ALLOWED_MALE_VOICES:
            console.print(
                f"[red]Unknown backend {target_b!r}. Choose mlx_tts or kokoro.[/red]"
            )
            return True
        b, v, sp = session.set_voice(ALLOWED_MALE_VOICES[target_b][0], backend=target_b)
        console.print(
            f"[green]Voice backend switched:[/green] {b} / [bold]{v}[/bold] ({sp:g}x)"
        )
        return True

    if sub == "mode" and len(parts) >= 3:
        mode = parts[2].lower()
        if mode not in ("auto", "online", "local"):
            console.print("[red]Usage: /voice mode <auto|online|local>[/red]")
            return True
        os.environ["MOXA_VOICE_MODE"] = mode
        console.print(f"[green]Moxa voice mode set to {mode}.[/green]")
        return True

    console.print(
        "[bold]Voice commands:[/bold]\n"
        "  /voice                  — show active male voice & backend\n"
        "  /voice list             — list approved male voices\n"
        "  /voice set <name>       — switch male voice (Ryan, Aiden, bm_daniel)\n"
        "  /voice speed <0.5..2.0> — change speaking speed\n"
        "  /voice backend <name>   — switch backend (mlx_tts or kokoro)\n"
        "  /voice mode <mode>      — set auto, online, or local mode"
    )
    return True


def read_voice_input(console: Any, session: VoiceSession) -> Optional[str] | object:
    """Accept a typed command/message, or record after an empty submission."""
    _flush_tty_stdin()
    try:
        typed = input("You> [type, or press Enter to speak] ")
    except (EOFError, KeyboardInterrupt):
        return VOICE_EXIT
    typed = typed.strip()
    return typed if typed else record_voice(console, session)


def record_voice(
    console: Any,
    session: VoiceSession | None = None,
) -> Optional[str] | object:
    """Record from mic, transcribe, and return text or a loop sentinel."""
    from moxa_persona.speech.voice_io import record_until_silence

    active_session = session or VoiceSession()
    backend = active_session.get_stt_backend()
    if backend is None:
        console.print(
            "[red]No speech-to-text backend available. "
            "Install the voice dependencies with: "
            "uv sync --extra voice --extra desktop[/red]"
        )
        return VOICE_EXIT

    console.print("[dim cyan]Listening… (speak now, stops on silence)[/dim cyan]")
    try:
        audio_bytes = record_until_silence()
    except KeyboardInterrupt:
        return VOICE_EXIT
    except Exception as exc:
        console.print(f"[red]Mic error: {_terminal_safe_text(exc)}[/red]")
        return VOICE_EXIT

    console.print("[dim]Transcribing…[/dim]")
    try:
        result = backend.transcribe(
            audio_bytes, format="wav", language=active_session.get_stt_language()
        )
        text = result.text.strip()
        if text:
            console.print(f"[bold]You (voice):[/bold] {_terminal_safe_text(text)}")
            return text
        console.print("[dim]Nothing heard — try again.[/dim]")
        return None
    except Exception as exc:
        console.print(f"[red]Transcription error: {_terminal_safe_text(exc)}[/red]")
        return None


def _speak_native_stream(
    backend: Any,
    text: str,
    voice_id: str,
    speed: float,
    console: Any,
    session: VoiceSession,
) -> bool:
    """Stream raw float32 PCM chunks directly into ``ContinuousAudioPlayer``."""
    from moxa_persona.speech.voice_io import ContinuousAudioPlayer

    with session._synthesis_lock:
        try:
            gen = backend.synthesize_stream(text, voice_id=voice_id, speed=speed)
            first_item = next(gen, None)
        except Exception:
            raise

        if first_item is None:
            return True

        first_pcm, sr = first_item
        try:
            with ContinuousAudioPlayer(sample_rate=sr) as player:
                player.write(first_pcm)
                for pcm, _chunk_sr in gen:
                    player.write(pcm)
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            console.print(
                "[dim yellow]Voice playback failed: "
                f"{_terminal_safe_text(exc)}[/dim yellow]"
            )
        finally:
            _flush_tty_stdin()
    return True


def speak(text: str, console: Any, session: VoiceSession | None = None) -> None:
    """Synthesize and play text, reusing a healthy backend for the session."""
    from moxa_persona.speech.voice_io import play_wav

    active_session = session or VoiceSession()

    try:
        active_session.get_voice_preferences()
    except Exception as exc:
        console.print(f"[red]Invalid speech config: {_terminal_safe_text(exc)}[/red]")
        return

    spoken_text = _normalize_if_markup(text)
    chunks = _split_for_speech(spoken_text)
    while (backend := active_session.get_tts_backend()) is not None:
        if callable(getattr(backend, "synthesize_stream", None)):
            voice_id, speed = active_session.voice_for_backend(backend, console)
            try:
                _speak_native_stream(
                    backend, spoken_text, voice_id, speed, console, active_session
                )
                return
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                console.print(
                    f"[dim yellow]Voice backend "
                    f"{getattr(backend, 'backend_id', '?')!r} failed: "
                    f"{_terminal_safe_text(exc)}[/dim yellow]"
                )
                active_session.discard_tts_backend()
                continue

        try:
            synth_kwargs = active_session.synth_kwargs_for(backend, console)
            first = active_session._synthesize(backend, chunks[0], synth_kwargs)
        except Exception as exc:
            console.print(
                f"[dim yellow]Voice backend "
                f"{getattr(backend, 'backend_id', '?')!r} failed: "
                f"{_terminal_safe_text(exc)}[/dim yellow]"
            )
            active_session.discard_tts_backend()
            continue
        _play_pipelined(
            backend, first, chunks[1:], synth_kwargs, console, play_wav, active_session
        )
        _flush_tty_stdin()
        return

    console.print(
        "[dim yellow]No TTS backend available — install mlx-audio or kokoro"
        "[/dim yellow]"
    )


def _split_for_speech(text: str) -> list[str]:
    """Split a reply into sentence-sized chunks for incremental playback."""
    chunks: list[str] = []
    pending = ""
    for sentence in _SENTENCE_BREAK.split(text.strip()):
        pending = f"{pending} {sentence}".strip()
        if len(pending) >= _MIN_SPEECH_CHUNK_CHARS:
            chunks.append(pending)
            pending = ""
    if pending:
        chunks.append(pending)
    return chunks or [text]


def _play_pipelined(
    backend: Any,
    first: Any,
    rest: list[str],
    synth_kwargs: dict[str, Any],
    console: Any,
    play_wav: Any,
    session: VoiceSession,
) -> None:
    """Play ``first`` while prefetching at most one subsequent chunk."""
    results: queue.Queue[Any] = queue.Queue(maxsize=1)
    stop = threading.Event()
    finished = threading.Event()
    slots = threading.Semaphore(1)

    def synthesize_rest() -> None:
        try:
            for chunk in rest:
                while not stop.is_set():
                    if slots.acquire(timeout=0.05):
                        break
                else:
                    return
                if stop.is_set():
                    return
                try:
                    result = session._synthesize(
                        backend, chunk, synth_kwargs, cancel_event=stop
                    )
                except Exception as exc:
                    if not stop.is_set():
                        results.put(exc)
                    return
                if stop.is_set():
                    return
                results.put(result)
        finally:
            finished.set()

    producer = None
    if rest:
        producer = threading.Thread(
            target=synthesize_rest, name="voice-tts", daemon=True
        )
        producer.start()

    try:
        result = first
        for remaining in range(len(rest), -1, -1):
            if isinstance(result, Exception):
                console.print(
                    f"[dim yellow]Voice playback stopped: "
                    f"{_terminal_safe_text(result)}[/dim yellow]"
                )
                return
            if result.audio:
                play_wav(result.audio, sample_rate=result.sample_rate)
            if remaining:
                while True:
                    try:
                        result = results.get(timeout=0.05)
                    except queue.Empty:
                        if finished.is_set() and results.empty():
                            raise RuntimeError(
                                "Speech synthesis ended before the next audio chunk"
                            ) from None
                    else:
                        slots.release()
                        break
    except Exception as exc:
        console.print(
            "[dim yellow]Voice playback failed: "
            f"{_terminal_safe_text(exc)}[/dim yellow]"
        )
    finally:
        stop.set()
        slots.release()
        if producer is not None:
            producer.join(timeout=0.25)


__all__ = [
    "ALLOWED_MALE_VOICES",
    "VOICE_EXIT",
    "VoiceSession",
    "handle_voice_command",
    "local_time_greeting",
    "persist_speech_setting",
    "read_voice_input",
    "record_voice",
    "speak",
]
