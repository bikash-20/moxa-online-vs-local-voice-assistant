"""Moxa desktop app: always-listening background voice assistant for macOS & Windows.

Online-first with automatic offline local fallback:
- Online: OmniRoute cloud combo (``ultron-free``) + Edge Neural male voice
  (``en-US-ChristopherNeural`` / Hindi ``hi-IN-MadhurNeural``).
- Offline fallback: Local Ollama (``llama3.2:3b``), local Faster-Whisper
  (``tiny.en`` wake + ``small.en`` STT), and local Apple Silicon MLX Qwen3-TTS
  male voice (``Ryan`` / ``Aiden``) -> Kokoro CPU male (``bm_daniel`` / ``am_michael``).

Strict male-voice policy: only male voices are used in both online and offline modes.

Run on macOS:
  MOXA_HOME=~/.moxa .venv/bin/python -m ultron.ultron_desktop --headless
  (or pass ``--open`` to open the Moxa HUD at http://localhost:5173/moxa,
   ``--offline`` to force 100% local offline mode).
"""

from __future__ import annotations

import collections
import ctypes
import json
import logging
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path

import httpx
import numpy as np

from ultron import voice_id
from ultron.core.paths import get_config_dir

ROOT = Path(__file__).resolve().parents[2]
HOME_DIR = get_config_dir()
KEYS = HOME_DIR / "cloud-keys.env"
SETTINGS = HOME_DIR / "desktop.json"
API = "http://127.0.0.1:8000"
HUD_PORT = 5173  # ensure_services moves API/HUD to free ports if other apps hold these
HUD = "http://localhost:5173/moxa"
SR = 16000
CHUNK = 1280  # 80 ms frames
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
MAC_LAUNCH_AGENT = (
    Path.home() / "Library" / "LaunchAgents" / "com.moxa.desktop.plist"
)

log = logging.getLogger("moxa.desktop")

_DEFAULTS = {
    "listening": True,
    "private_voice": False,
    "offline_brain": False,
    "mic": "",
    "voice": "",  # "" = Moxa default male voice
    "wake_threshold": 0.5,
    "follow_up_s": 8,
    "pause_s": 1.1,
}
_HALLUCINATION = re.compile(
    r"^\W*(thank you|thanks for watching|you|bye|\.+|okay)\W*$", re.I
)
_STOP = re.compile(
    r"^\W*(stop|wait|enough|quiet|shut up|cancel|ruko|bas|chup)\b\W*$", re.I
)
# Speech-to-text spellings of "Moxa" (plus legacy "Ultron" alias).
_WAKE_WORDS = (
    r"(moxa|moxas|moksha|moksa|moxie|moka|mocha|mox a|moxer|moxie|boxa|maxa|"
    r"ultron|ultrons|iron ?tron|iron throne|ultran|ultrin|altron|alltron|"
    r"all tron|ul tron|ultra on|ultraon|old ron|ultrón)"
)
_WAKE_PREFIX = re.compile(
    r"^\W*(hey|hi|he|okay|ok)?\W*" + _WAKE_WORDS + r"\b\W*", re.I
)
_WAKE_ANY = re.compile(r"\b" + _WAKE_WORDS + r"\b", re.I)
_STT_HINTS = (
    "Moxa, Ultron, weather, email, Gmail, calendar, reminder, YouTube, "
    "Safari, Chrome, Terminal, Spotify, bug bounty, recon, scope."
)
_VIRTUAL = re.compile(
    r"virtual|oculus|vad|stereo mix|sound mapper|hands-free|cable|voicemeeter|"
    r"blackhole|zoomaudio|teams audio|iphone microphone",
    re.I,
)

# Cached local Faster-Whisper snapshot candidates on macOS (zero network download).
_LOCAL_WHISPER_CACHE = Path.home() / "paper" / "models_cache" / "faster_whisper"


def _find_cached_whisper(size_name: str) -> str:
    """Return a local Faster-Whisper snapshot directory if cached on disk, else *size_name*."""
    model_dir = _LOCAL_WHISPER_CACHE / f"models--Systran--faster-whisper-{size_name}" / "snapshots"
    if model_dir.is_dir():
        snaps = [p for p in sorted(model_dir.iterdir()) if p.is_dir() and (p / "model.bin").is_file()]
        if snaps:
            return str(snaps[-1])
    return size_name


# -- settings / environment --------------------------------------------------------


def load_settings() -> dict:
    try:
        s = {**_DEFAULTS, **json.loads(SETTINGS.read_text(encoding="utf-8"))}
        return s
    except (OSError, ValueError):
        return dict(_DEFAULTS)


def save_settings(s: dict) -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    SETTINGS.write_text(json.dumps(s, indent=1), encoding="utf-8")


def load_env() -> None:
    """Load runtime defaults and optional cloud keys (keys stay in memory, never logged)."""
    for k, v in {
        "OMNIROUTE_SERVER_HOST": "127.0.0.1",
        "OMNIROUTE_LOCAL_FALLBACK": "llama3.2:3b",
        "ULTRON_NUM_CTX": "8192",
        "ULTRON_NUM_GPU": "999",
        "UV_NO_SYNC": "1",
    }.items():
        os.environ.setdefault(k, v)
    if sys.platform == "win32":
        os.environ["PATH"] += os.pathsep + r"C:\Program Files\eSpeak NG"
    elif sys.platform == "darwin" and Path("/opt/homebrew/bin").is_dir():
        if "/opt/homebrew/bin" not in os.environ.get("PATH", ""):
            os.environ["PATH"] = "/opt/homebrew/bin" + os.pathsep + os.environ.get("PATH", "")
    try:
        for line in KEYS.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if v.strip():
                    os.environ[k.strip()] = v.strip()
    except OSError:
        log.info("No optional cloud-keys file at %s (running with local fallback)", KEYS)


def _port_open(port: int) -> bool:
    try:
        socket.create_connection(("localhost", port), 0.5).close()
        return True
    except OSError:
        return False


_CHILDREN: list[subprocess.Popen] = []


def _is_ultron(port: int) -> bool:
    try:
        return (
            "available"
            in httpx.get(f"http://127.0.0.1:{port}/v1/speech/health", timeout=2).json()
        )
    except (httpx.HTTPError, ValueError, TypeError):
        return False


def _is_hud(port: int) -> bool:
    try:
        html = httpx.get(f"http://localhost:{port}/", timeout=2).text
        return "<title>Moxa</title>" in html or "<title>Ultron</title>" in html
    except httpx.HTTPError:
        return False


def _pick_port(first: int, ours, env: str) -> int:
    """`first`, unless another app already holds it: then the next free port. `env` pins it."""
    if os.environ.get(env, "").isdigit():
        return int(os.environ[env])
    for port in range(first, first + 10):
        if not _port_open(port) or ours(port):
            return port
    return first


def _api_port() -> int:
    return _pick_port(8000, _is_ultron, "ULTRON_API_PORT")


def _find_omniroute_bin() -> str | None:
    if sys.platform == "win32":
        p = Path(os.environ.get("APPDATA", "")) / "npm" / "omniroute.cmd"
        if p.is_file():
            return str(p)
    return shutil.which("omniroute")


def _find_cli_bin() -> list[str]:
    if sys.platform == "win32":
        for name in ("moxa.exe", "ultron.exe"):
            p = ROOT / ".venv" / "Scripts" / name
            if p.is_file():
                return [str(p)]
    else:
        for name in ("moxa", "ultron"):
            p = ROOT / ".venv" / "bin" / name
            if p.is_file():
                return [str(p)]
    return [sys.executable, "-m", "ultron.cli"]


def ensure_services() -> None:
    """Start OmniRoute (if installed) and the Moxa server/HUD unless already running."""
    global API, HUD, HUD_PORT
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    out = open(HOME_DIR / "desktop-services.log", "ab")  # noqa: SIM115
    omni_started = False
    if not _port_open(20128):
        omni = _find_omniroute_bin()
        if omni:
            log.info("Starting OmniRoute (%s)", omni)
            popen_kwargs = {"creationflags": NOWIN} if sys.platform == "win32" else {}
            _CHILDREN.append(
                subprocess.Popen(
                    [omni, "--no-open"],  # nosemgrep
                    cwd=Path.home(),
                    stdout=out,
                    stderr=out,
                    **popen_kwargs,
                )
            )
            omni_started = True
        else:
            log.info(
                "OmniRoute not installed; Moxa will automatically use local Ollama (%s) fallback",
                os.environ.get("OMNIROUTE_LOCAL_FALLBACK", "llama3.2:3b"),
            )
    port = _api_port()
    API = f"http://127.0.0.1:{port}"
    HUD_PORT = _pick_port(5173, _is_hud, "ULTRON_HUD_PORT")
    HUD = f"http://localhost:{HUD_PORT}/moxa"
    if (port, HUD_PORT) != (8000, 5173):
        log.info(
            "Default ports busy; Moxa uses API %d, HUD %d",
            port,
            HUD_PORT,
        )
    api_up = _port_open(port)
    if not api_up or not _is_hud(HUD_PORT):
        log.info("Starting Moxa %s", "HUD" if api_up else "server + HUD")
        popen_kwargs = {"creationflags": NOWIN} if sys.platform == "win32" else {}
        _CHILDREN.append(
            subprocess.Popen(
                [
                    *_find_cli_bin(),
                    "gui",
                    "--no-browser",
                    "--api-port",
                    str(port),
                    "--frontend-port",
                    str(HUD_PORT),
                ]
                + (["--no-server"] if api_up else []),
                cwd=ROOT,
                stdout=out,
                stderr=out,
                **popen_kwargs,
            )
        )
    for _ in range(90):
        if _port_open(port) and (not omni_started or _port_open(20128)):
            return
        time.sleep(1)
    log.warning("Moxa services did not all come up in time")


def stop_services() -> None:
    import psutil

    for p in _CHILDREN:
        try:
            for c in psutil.Process(p.pid).children(recursive=True):
                c.terminate()
            p.terminate()
        except psutil.Error:
            pass


def set_autostart(on: bool) -> None:
    if sys.platform == "darwin":
        if on:
            MAC_LAUNCH_AGENT.parent.mkdir(parents=True, exist_ok=True)
            plist = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>com.moxa.desktop</string>
  <key>ProgramArguments</key>
  <array>
    <string>{sys.executable}</string>
    <string>-m</string>
    <string>ultron.ultron_desktop</string>
    <string>--headless</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>MOXA_HOME</key><string>{HOME_DIR}</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><false/>
</dict>
</plist>
"""
            MAC_LAUNCH_AGENT.write_text(plist, encoding="utf-8")
        else:
            MAC_LAUNCH_AGENT.unlink(missing_ok=True)
        return

    if sys.platform != "win32":
        return
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        if on:
            exe = ROOT / ".venv" / "Scripts" / "pythonw.exe"
            winreg.SetValueEx(
                k, "Moxa", 0, winreg.REG_SZ, f'"{exe}" -m ultron.ultron_desktop'
            )
        else:
            try:
                winreg.DeleteValue(k, "Moxa")
            except FileNotFoundError:
                pass


def autostart_on() -> bool:
    if sys.platform == "darwin":
        return MAC_LAUNCH_AGENT.exists()
    if sys.platform != "win32":
        return False
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, "Moxa")
            return True
    except OSError:
        return False


# -- presence ------------------------------------------------------------------------------


def report_state(state: str) -> None:
    """Tell the API our voice state so the HUD follows it."""

    def post():
        try:
            httpx.post(f"{API}/v1/moxa/presence", json={"state": state}, timeout=2)
        except Exception:
            pass

    threading.Thread(target=post, daemon=True).start()


# -- voice out ------------------------------------------------------------------------

AUDIO_LOCK = threading.Lock()


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9']+", text.lower()) if len(w) > 2]


def is_echo(heard: str, said: list[str]) -> bool:
    """Most of what was heard is words Moxa just spoke."""
    words, spoken = _words(heard), set(_words(" ".join(said)))
    return len(words) >= 2 and sum(w in spoken for w in words) >= 0.7 * len(words)


class Mouth:
    """Speaks strictly-male sentences in order; online Edge -> local MLX/Kokoro fallback."""

    def __init__(self, settings: dict):
        self.s = settings
        self.q: queue.Queue[tuple[int, str]] = queue.Queue()
        self.ready: queue.Queue[tuple[int, str, object]] = queue.Queue()
        self.gen = 0
        self.busy = False
        self.last_spoke = 0.0
        self.said: collections.deque = collections.deque(maxlen=8)
        from ultron import ultron_voice

        ultron_voice.warm()
        threading.Thread(target=self._synth, daemon=True, name="moxa-voice").start()
        threading.Thread(target=self._loop, daemon=True, name="moxa-mouth").start()

    def say(self, text: str) -> None:
        if re.search(r"[a-z0-9]", text, re.I):
            self.q.put((self.gen, text))

    def stop(self) -> None:
        import sounddevice as sd

        self.gen += 1
        try:
            sd.stop()
        except Exception:
            pass

    def echo(self, heard: str) -> bool:
        """True when the mic only caught Moxa's own recent words."""
        return is_echo(heard, [t for at, t in self.said if time.time() - at < 20])

    @property
    def speaking(self) -> bool:
        return self.busy or not self.q.empty() or not self.ready.empty()

    def _synthesize_sentence(self, text: str) -> tuple[np.ndarray, int] | None:
        from ultron import ultron_voice

        offline = bool(self.s.get("private_voice"))
        voice = self.s.get("voice") or None
        try:
            return ultron_voice.synth(text, voice=voice, offline=offline)
        except Exception as exc:
            log.warning(
                "Moxa voice synthesis failed (%s); trying offline male fallback",
                type(exc).__name__,
            )
            if not offline:
                try:
                    return ultron_voice.synth_offline(text)
                except Exception as exc2:
                    log.warning("Offline male voice fallback failed: %s", exc2)
            return None

    def _synth(self) -> None:
        while True:
            gen, text = self.q.get()
            if gen != self.gen:
                continue
            audio = self._synthesize_sentence(text)
            self.ready.put((gen, text, audio))

    def _loop(self) -> None:
        from ultron.speech.voice_io import play_pcm

        while True:
            gen, text, audio = self.ready.get()
            if gen != self.gen:
                continue
            self.busy = True
            self.said.append((time.time(), text))
            try:
                if gen == self.gen and audio is not None:
                    samples, sr = audio
                    if len(samples) > 0:
                        with AUDIO_LOCK:
                            play_pcm(samples, sample_rate=sr)
            except Exception:
                log.warning("Speaking failed", exc_info=True)
            finally:
                self.busy = False
                self.last_spoke = time.time()


# -- brain --------------------------------------------------------------------------------


def _persona(text: str) -> str:
    from ultron.engine.openai_compat_engines import OmniRouteEngine

    text = OmniRouteEngine._persona(text)
    creator = os.environ.get("MOXA_CREATOR", os.environ.get("ULTRON_CREATOR", "")).strip()
    if creator:
        text = re.sub(
            r"\bcreated by (my|your) creator\b",
            f"created by {creator}",
            text,
            flags=re.I,
        )
    return text


class Brain:
    SYSTEM = (
        "You are Moxa, the user's personal AI voice assistant. "
        "Your manner is calm, confident, concise, and helpful. "
        "You are speaking out loud: answer in one to three short sentences, no lists or markdown."
    )

    def __init__(self, mouth: Mouth, settings: dict | None = None):
        self.mouth = mouth
        self.s = settings or {}
        self.history: list[dict] = []

    def ask(self, text: str, on_text=None) -> str:
        self.history.append({"role": "user", "content": text})
        messages = [
            {"role": "system", "content": self.SYSTEM},
            {"role": "user", "content": "Who are you?"},
            {
                "role": "assistant",
                "content": "I am Moxa, your personal voice assistant, ready in both online and local offline mode.",
            },
            *self.history[-12:],
        ]
        gen = self.mouth.gen
        full = pending = ""
        try:
            with httpx.stream(
                "POST",
                f"{API}/v1/moxa/reply/stream",
                timeout=180,
                json={
                    "conversation_id": "desktop",
                    "messages": messages,
                    "offline": bool(self.s.get("offline_brain")),
                },
            ) as r:
                r.raise_for_status()
                for delta in r.iter_text():
                    if gen != self.mouth.gen:
                        break
                    full += delta
                    pending += delta
                    while m := re.match(r"^([\s\S]*?[.!?…।])(\s+)", pending):
                        self.mouth.say(_persona(m.group(1)))
                        pending = pending[m.end() :]
        except Exception as exc:
            log.warning("Brain request failed: %s", exc)
            full = full or "Sorry, I can't reach my brain right now."
            pending = pending or full
        if gen == self.mouth.gen:
            self.mouth.say(_persona(pending))
        self.history.append({"role": "assistant", "content": full.strip()})
        return full


# -- ears ------------------------------------------------------------------------------------


def _preferred_hostapi_index() -> int | None:
    import sounddevice as sd

    apis = sd.query_hostapis()
    if sys.platform == "darwin":
        wanted = "Core Audio"
    elif sys.platform == "win32":
        wanted = "MME"
    else:
        wanted = ""
    if wanted:
        hit = next((i for i, h in enumerate(apis) if h["name"] == wanted), None)
        if hit is not None:
            return hit
    return None


def pick_mic(wanted: str) -> int | None:
    import sounddevice as sd

    hostapi = _preferred_hostapi_index()
    mics = [
        (i, d["name"])
        for i, d in enumerate(sd.query_devices())
        if d["max_input_channels"] > 0
        and (hostapi is None or d["hostapi"] == hostapi)
    ]
    if wanted:
        hit = next((i for i, n in mics if wanted.lower() in n.lower()), None)
        if hit is not None:
            return hit
    default = sd.default.device[0]
    if (
        default is not None
        and default >= 0
        and not _VIRTUAL.search(sd.query_devices(default)["name"])
    ):
        return int(default)
    return next((i for i, n in mics if not _VIRTUAL.search(n)), None)


def list_mics() -> list[str]:
    import sounddevice as sd

    hostapi = _preferred_hostapi_index()
    return [
        d["name"]
        for d in sd.query_devices()
        if d["max_input_channels"] > 0
        and (hostapi is None or d["hostapi"] == hostapi)
        and not _VIRTUAL.search(d["name"])
    ]


_LEARN = re.compile(r"\b(learn|train on|record|set up|remember) my voice\b", re.I)


class Ears:
    def __init__(self, app: UltronApp):
        self.app = app
        self.restart = threading.Event()

    def _models(self):
        from faster_whisper import WhisperModel

        wake_ref = os.environ.get("MOXA_WAKE_STT") or _find_cached_whisper("tiny.en")
        stt_ref = (
            os.environ.get("MOXA_DESKTOP_STT")
            or os.environ.get("ULTRON_DESKTOP_STT")
            or _find_cached_whisper("small.en")
        )
        log.info("Loading local Whisper models: wake=%s stt=%s", wake_ref, stt_ref)
        wake = WhisperModel(wake_ref, device="cpu", compute_type="int8", cpu_threads=2)
        stt = WhisperModel(stt_ref, device="cpu", compute_type="int8")
        return wake, stt

    @staticmethod
    def is_wake(wake, audio: np.ndarray) -> bool:
        import warnings

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r".*encountered in matmul.*")
            segs, _ = wake.transcribe(
                audio,
                language="en",
                beam_size=1,
                hotwords="Moxa Ultron",
                without_timestamps=True,
            )
            heard = " ".join(seg.text for seg in segs)
        hit = bool(_WAKE_ANY.search(heard))
        log.info("Wake check: %r -> %s", heard.strip()[:80], "WAKE" if hit else "no")
        return hit

    def run(self) -> None:
        import sounddevice as sd

        wake, stt = self._models()
        log.info("Moxa ears ready")
        voice_id.ensure_model()
        while not self.app.done:
            self.restart.clear()
            dev = pick_mic(self.app.s["mic"])
            try:
                with sd.InputStream(
                    samplerate=SR,
                    channels=1,
                    dtype="int16",
                    blocksize=CHUNK,
                    device=dev,
                ) as stream:
                    log.info(
                        "Listening on %s",
                        sd.query_devices(dev)["name"]
                        if dev is not None
                        else "default mic",
                    )
                    self._loop(stream, wake, stt)
            except Exception:
                log.warning("Microphone error; retrying in 5 s", exc_info=True)
                self.app.set_state("error")
                time.sleep(5)
                try:
                    with AUDIO_LOCK:
                        sd._terminate()
                        sd._initialize()
                except Exception:
                    log.warning("Audio reset failed", exc_info=True)

    def _loop(self, stream, wake, stt) -> None:
        s = self.app.s
        mouth = self.app.mouth
        noise = 300.0
        pre: collections.deque = collections.deque(maxlen=5)
        while not self.restart.is_set() and not self.app.done:
            chunk = stream.read(CHUNK)[0][:, 0]
            if not s["listening"] or self.app.hud_listening:
                self.app.set_state("paused")
                continue
            level = float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2)))
            follow = (
                not mouth.speaking
                and time.time() - mouth.last_spoke < s["follow_up_s"]
                and self.app.conversing
            )
            echoing = mouth.speaking or time.time() - mouth.last_spoke < 0.6
            loud = level > max(noise * (6 if echoing else 3), 500)
            if follow and loud:
                self.app.set_state("hearing")
                self._hear(stream, stt, [*pre, chunk], noise, wake_word=False)
                pre.clear()
            elif loud:
                frames, quiet, peak = [chunk], 0, level
                while len(frames) < 20 and quiet < 6:
                    c = stream.read(CHUNK)[0][:, 0]
                    frames.append(c)
                    lv = float(np.sqrt(np.mean(c.astype(np.float32) ** 2)))
                    peak = max(peak, lv)
                    quiet = quiet + 1 if lv < max(noise * 1.8, 250) else 0
                audio = np.concatenate([*pre, *frames]).astype(np.float32) / 32768.0
                audio = np.concatenate([audio, np.zeros(SR // 4, np.float32)])
                log.info(
                    "Wake burst %.2fs, peak %.0f, noise %.0f",
                    len(audio) / SR,
                    peak,
                    noise,
                )
                frames = [*pre, *frames]
                pre.clear()
                if self.is_wake(wake, audio) and voice_id.is_owner(audio):
                    mouth.stop()
                    self.app.set_state("hearing")
                    self._hear(stream, stt, frames, noise, wake_word=True)
            else:
                pre.append(chunk)
                noise = noise * 0.98 + level * 0.02 if not mouth.speaking else noise
                self.app.set_state(
                    "speaking" if mouth.speaking else "follow" if follow else "idle"
                )

    def _hear(self, stream, stt, frames, noise, wake_word: bool) -> None:
        import warnings

        s = self.app.s
        start = last_voice = time.time()
        voiced = bool(frames)
        while time.time() - start < 20:
            chunk = stream.read(CHUNK)[0][:, 0]
            frames.append(chunk)
            if float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2))) > max(
                noise * 2.5, 400
            ):
                last_voice, voiced = time.time(), True
            if voiced and time.time() - last_voice > s["pause_s"]:
                break
            if not voiced and time.time() - start > 5:
                self.app.set_state("idle")
                if wake_word:
                    self.app.mouth.say("Yes?")
                    self.app.conversing = True
                return
        audio = np.concatenate(frames).astype(np.float32) / 32768.0
        self.app.set_state("thinking")
        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", message=r".*encountered in matmul.*")
            segs, _ = stt.transcribe(
                audio,
                language="en",
                beam_size=5,
                vad_filter=True,
                initial_prompt=_STT_HINTS,
            )
            text = " ".join(seg.text for seg in segs).strip()
        text = _WAKE_PREFIX.sub("", text).strip()
        log.info("Heard: %s", text[:200])
        if not text or _HALLUCINATION.match(text):
            if wake_word:
                self.app.mouth.say("Yes?")
                self.app.conversing = True
            return
        if not voice_id.is_owner(audio):
            log.info("Ignored: not the owner's voice")
            return
        if _LEARN.search(text):
            open_hud()
        if self.app.mouth.echo(text):
            log.info("Ignored: Moxa's own voice")
            return
        if _STOP.match(text):
            self.app.mouth.stop()
            self.app.conversing = False
            return
        self.app.conversing = True
        threading.Thread(target=self.app.brain.ask, args=(text,), daemon=True).start()


# -- HUD window + floating widget ------------------------------------------------------------------

EDGE = next(
    (
        p
        for p in (
            Path(os.environ.get("ProgramFiles(x86)", ""))
            / "Microsoft/Edge/Application/msedge.exe",
            Path(os.environ.get("ProgramFiles", ""))
            / "Microsoft/Edge/Application/msedge.exe",
        )
        if p.is_file()
    ),
    None,
)


def open_hud() -> None:
    """Open the Moxa HUD once the web server is up."""

    def go():
        url = HUD
        for _ in range(120):
            env = os.environ.get("ULTRON_HUD_PORT", "")
            ports = [int(env)] if env.isdigit() else range(5173, 5183)
            port = next((p for p in ports if _is_hud(p)), None)
            if port:
                url = f"http://localhost:{port}/moxa"
                break
            time.sleep(1)
        if sys.platform == "win32" and EDGE:
            subprocess.Popen(
                [str(EDGE), f"--app={url}", "--window-size=1280,820"],  # nosemgrep
                creationflags=NOWIN,
            )
        else:
            webbrowser.open(url)

    threading.Thread(target=go, daemon=True, name="moxa-open-hud").start()


def orb_frames(state: str, size: int):
    from PIL import Image, ImageOps, ImageSequence

    look = {"follow": "hearing", "starting": "idle", "paused": "idle"}.get(state, state)
    frames = []
    with Image.open(Path(__file__).with_name("widget_orb") / f"{look}.webp") as im:
        for f in ImageSequence.Iterator(im):
            f = f.convert("RGBA").resize((size, size), Image.LANCZOS)
            if state in ("starting", "paused"):
                f = Image.merge(
                    "RGBA",
                    (*ImageOps.grayscale(f).convert("RGB").split(), f.getchannel("A")),
                )
            frames.append(f)
    return frames


class Widget:
    """Floating orb widget (Windows)."""

    KEY = "#010203"
    ALPHA = {
        "idle": 0.9,
        "follow": 1.0,
        "hearing": 1.0,
        "thinking": 1.0,
        "speaking": 1.0,
        "paused": 0.55,
        "error": 0.9,
        "starting": 0.6,
    }
    ACTIVE = ("hearing", "thinking", "speaking", "follow")
    SIZE = 96

    def __init__(self, app: UltronApp):
        import tkinter as tk

        self.app = app
        if sys.platform == "win32":
            self.SIZE = round(96 * ctypes.windll.user32.GetDpiForSystem() / 96)
        self.root = tk.Tk()
        self.root.withdraw()
        self.win = tk.Toplevel(self.root)
        self.win.overrideredirect(True)
        if sys.platform == "win32":
            self.win.attributes(
                "-topmost", True, "-transparentcolor", self.KEY, "-alpha", 0.4
            )
        else:
            self.win.attributes("-topmost", True, "-alpha", 0.9)
        self.win.configure(bg=self.KEY)
        self.LABEL_H = round(self.SIZE * 0.3)
        self.canvas = tk.Canvas(
            self.win,
            width=self.SIZE,
            height=self.SIZE + self.LABEL_H,
            bg=self.KEY,
            highlightthickness=0,
            bd=0,
        )
        self.canvas.pack()
        self.img = self.canvas.create_image(0, 0, anchor="nw")
        font_family = "SF Pro Display" if sys.platform == "darwin" else "Segoe UI"
        font = (font_family, max(10, round(self.SIZE * 0.16)), "bold")
        ty = self.SIZE + self.LABEL_H // 2
        self.canvas.create_text(
            self.SIZE // 2 + 1, ty + 1, text="MOXA", fill="#1a0202", font=font
        )
        self.canvas.create_text(
            self.SIZE // 2, ty, text="MOXA", fill="#ff3b2e", font=font
        )
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x, y = app.s.get("widget_pos") or (sw - self.SIZE - 24, sh - self.SIZE - 90)
        if sys.platform == "win32":
            m = ctypes.windll.user32.GetSystemMetrics
            vx, vy, vw, vh = m(76), m(77), m(78), m(79)
            x, y = (
                min(max(vx, x), vx + vw - self.SIZE),
                min(max(vy, y), vy + vh - self.SIZE),
            )
        self.win.geometry(f"{self.SIZE}x{self.SIZE + self.LABEL_H}+{x}+{y}")
        self.frames: dict[str, list] = {}
        self.tick, self.press, self.shown = 0, None, None
        self.pil: dict[str, list] = {}

        def render():
            try:
                for st in (
                    "idle",
                    "starting",
                    "paused",
                    "hearing",
                    "speaking",
                    "thinking",
                    "follow",
                    "error",
                ):
                    self.pil[st] = orb_frames(st, self.SIZE)
            except Exception:
                log.exception("Orb rendering failed")

        threading.Thread(target=render, daemon=True, name="moxa-orb").start()
        self.menu = tk.Menu(self.win, tearoff=0)
        self.menu.add_command(label="Open Moxa", command=open_hud)
        self.menu.add_command(label="Hide this widget", command=app.toggle_widget)
        for ev, fn in (
            ("<ButtonPress-1>", self._down),
            ("<B1-Motion>", self._drag),
            ("<ButtonRelease-1>", self._up),
            ("<Button-3>", lambda e: self.menu.tk_popup(e.x_root, e.y_root)),
        ):
            self.canvas.bind(ev, fn)
        self._frame()

    def _down(self, e):
        self.press = [e.x_root, e.y_root, self.win.winfo_x(), self.win.winfo_y(), False]

    def _drag(self, e):
        x0, y0, wx, wy, moved = self.press
        dx, dy = e.x_root - x0, e.y_root - y0
        if moved or abs(dx) + abs(dy) > 4:
            self.press[4] = True
            self.win.geometry(f"+{wx + dx}+{wy + dy}")

    def _up(self, _e):
        if self.press and self.press[4]:
            self.app.s["widget_pos"] = [self.win.winfo_x(), self.win.winfo_y()]
            save_settings(self.app.s)
        else:
            open_hud()
        self.press = None

    def _frame(self):
        if self.app.done:
            self.root.destroy()
            return
        state = self.app.state or "starting"
        visible = self.app.s.get("widget", True)
        if visible != self.shown:
            (self.win.deiconify if visible else self.win.withdraw)()
            self.shown = visible
        if visible:
            self.win.attributes("-topmost", True, "-alpha", self.ALPHA[state])
            from PIL import ImageTk

            for st in (state, "idle"):
                if st not in self.frames and st in self.pil:
                    self.frames[st] = [ImageTk.PhotoImage(f) for f in self.pil[st]]
            frames = self.frames.get(state) or self.frames.get("idle")
            if frames:
                self.tick += 1
                i = self.tick if state in self.ACTIVE else self.tick // 2
                self.canvas.itemconfigure(self.img, image=frames[i % len(frames)])
        self.root.after(70, self._frame)

    def run(self):
        self.root.mainloop()


# -- tray / headless app -------------------------------------------------------------------------


class UltronApp:
    COLORS = {
        "idle": (255, 40, 30),
        "follow": (255, 90, 40),
        "hearing": (255, 70, 50),
        "thinking": (255, 150, 30),
        "speaking": (255, 30, 20),
        "paused": (110, 110, 110),
        "error": (180, 0, 200),
        "starting": (110, 110, 110),
    }
    TIPS = {
        "idle": 'Moxa: say "Moxa"',
        "follow": "Moxa: listening for your follow-up",
        "hearing": "Moxa: hearing you",
        "thinking": "Moxa: thinking",
        "speaking": "Moxa: speaking",
        "paused": "Moxa: microphone off",
        "error": "Moxa: microphone problem (see desktop.log)",
        "starting": "Moxa: starting up",
    }

    def __init__(self, *, offline: bool = False):
        self.s = load_settings()
        if offline:
            self.s["private_voice"] = True
            self.s["offline_brain"] = True
        self.mouth = Mouth(self.s)
        self.brain = Brain(self.mouth, self.s)
        self.ears = Ears(self)
        self.hud_listening = False
        self.conversing = False
        self.state = ""
        self.icon = None
        self.done = False

    def _image(self, rgb):
        from PIL import Image, ImageDraw

        img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        d.ellipse((4, 4, 60, 60), outline=rgb + (255,), width=6)
        d.ellipse((22, 22, 42, 42), fill=rgb + (255,))
        return img

    def set_state(self, state: str) -> None:
        if state == self.state:
            return
        self.state = state
        report_state(state)
        if self.icon is not None:
            self.icon.icon = self._image(self.COLORS[state])
            self.icon.title = self.TIPS[state]

    def _events(self) -> None:
        while not self.done:
            try:
                d = httpx.get(
                    f"{API}/v1/moxa/events", params={"client": "desktop"}, timeout=5
                ).json()
                self.hud_listening = bool(d.get("hud_listening"))
                for ev in d.get("events", []):
                    if time.time() - ev.get("ts", 0) < 600:
                        self.mouth.say(_persona(ev["text"]))
                        if self.icon is not None:
                            self.icon.notify(ev["text"][:250], "Moxa")
            except Exception:
                pass
            time.sleep(4)

    def _toggle(self, key: str):
        def fn(_icon, _item):
            self.s[key] = not self.s[key]
            save_settings(self.s)
            if key == "listening" and not self.s[key]:
                self.mouth.stop()

        return fn

    def _set_mic(self, name: str):
        def fn(_icon, _item):
            self.s["mic"] = name
            save_settings(self.s)
            self.ears.restart.set()

        return fn

    def menu(self):
        import pystray
        from pystray import MenuItem as Item

        mics = [
            Item(
                n,
                self._set_mic(n),
                checked=lambda _i, n=n: self.s["mic"] == n,
                radio=True,
            )
            for n in list_mics()
        ]
        autostart_label = (
            "Start at macOS login" if sys.platform == "darwin" else "Start with Windows"
        )
        items = [
            Item("Open Moxa HUD", lambda *_: open_hud(), default=True),
            Item(
                'Listening ("Moxa")',
                self._toggle("listening"),
                checked=lambda _i: self.s["listening"],
            ),
            Item(
                "Local male voice (offline MLX/Kokoro)",
                self._toggle("private_voice"),
                checked=lambda _i: self.s["private_voice"],
            ),
            Item(
                "Offline brain (local Ollama llama3.2:3b)",
                self._toggle("offline_brain"),
                checked=lambda _i: self.s.get("offline_brain", False),
            ),
            Item("Microphone", pystray.Menu(*mics)) if mics else Item("Microphone (default)", None, enabled=False),
            Item(
                autostart_label,
                lambda *_: set_autostart(not autostart_on()),
                checked=lambda _i: autostart_on(),
            ),
            pystray.Menu.SEPARATOR,
            Item("Quit Moxa", self.quit),
        ]
        if sys.platform == "win32":
            items.insert(
                1,
                Item(
                    "Floating widget",
                    lambda *_: self.toggle_widget(),
                    checked=lambda _i: self.s.get("widget", True),
                ),
            )
        return pystray.Menu(*items)

    def toggle_widget(self) -> None:
        self.s["widget"] = not self.s.get("widget", True)
        save_settings(self.s)

    def quit(self, icon=None, _item=None) -> None:
        self.mouth.stop()
        stop_services()
        self.done = True
        if icon is not None:
            icon.stop()

    def _boot(self) -> None:
        self.set_state("starting")
        ensure_services()
        self.set_state("idle")
        threading.Thread(target=self._events, daemon=True, name="moxa-events").start()
        threading.Thread(target=self.ears.run, daemon=True, name="moxa-ears").start()
        self.mouth.say("Moxa online.")

    def run(self, *, headless: bool = False) -> None:
        if headless:
            threading.Thread(target=self._boot, daemon=True, name="moxa-boot").start()
            try:
                while not self.done:
                    time.sleep(0.5)
            except KeyboardInterrupt:
                self.quit()
            return

        import pystray

        self.icon = pystray.Icon(
            "moxa",
            self._image(self.COLORS["starting"]),
            "Moxa: starting up",
            self.menu(),
        )
        threading.Thread(target=self._boot, daemon=True, name="moxa-boot").start()
        if sys.platform == "darwin":
            # On macOS AppKit requires the menu bar tray icon to own the main thread.
            self.icon.run()
        else:
            self.icon.run_detached()
            Widget(self).run()


# Keep alias for imports
MoxaApp = UltronApp

_LOCK_FD = None


def _acquire_single_instance() -> bool:
    """Prevent duplicate Moxa background listeners on both macOS/Linux and Windows."""
    global _LOCK_FD
    if sys.platform == "win32":
        ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\MoxaDesktop")
        return ctypes.windll.kernel32.GetLastError() != 183
    import fcntl

    HOME_DIR.mkdir(parents=True, exist_ok=True)
    lock_file = HOME_DIR / "desktop.lock"
    fd = open(lock_file, "w")  # noqa: SIM115
    try:
        fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fd.close()
        return False
    _LOCK_FD = fd
    return True


def watchdog() -> None:
    """Run the app in a child process and restart it if it crashes."""
    args = [a for a in sys.argv[1:] if a != "--child"]
    crashes: list[float] = []
    while True:
        rc = subprocess.call(
            [sys.executable, "-m", "ultron.ultron_desktop", "--child", *args]
        )
        if rc == 0:
            return
        now = time.time()
        crashes = [t for t in crashes if now - t < 300] + [now]
        log.error("Moxa desktop exited with code %#x; restarting", rc & 0xFFFFFFFF)
        if len(crashes) > 5:
            log.error("Moxa desktop keeps crashing; giving up")
            return
        args = [a for a in args if a != "--open"]
        time.sleep(3)


def main() -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        filename=HOME_DIR / "desktop.log",
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    headless = "--headless" in sys.argv
    offline = "--offline" in sys.argv
    if "--child" not in sys.argv and not headless:
        watchdog()
        return
    if not _acquire_single_instance():
        if "--open" in sys.argv:
            open_hud()
            time.sleep(3)
        return
    if sys.platform == "win32":
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass
    load_env()
    if "--open" in sys.argv:
        open_hud()
    try:
        MoxaApp(offline=offline).run(headless=headless)
    except Exception:
        log.exception("Moxa desktop crashed")
        raise


if __name__ == "__main__":
    if "--check" in sys.argv:
        assert (
            _WAKE_PREFIX.sub("", "Hey Moxa, what's the time?").strip()
            == "what's the time?"
        )
        assert (
            _WAKE_PREFIX.sub("", "Hey Ultron, what's the time?").strip()
            == "what's the time?"
        )
        assert (
            _WAKE_PREFIX.match("Moxa.")
            and _WAKE_PREFIX.match(" He Ultron")
            and _WAKE_PREFIX.match("Altron.")
            and not _WAKE_PREFIX.match("Ultraviolet light")
        )
        assert _HALLUCINATION.match("Thank you.") and not _HALLUCINATION.match(
            "thank you for the help"
        )
        assert _STOP.match("stop") and not _STOP.match("stop the music")
        print("mic:", pick_mic(""), list_mics())
        print("moxa desktop checks ok")
    else:
        main()
