"""Moxa macOS Developer Power Suite (Phase 2).

Zero extra Python dependencies — uses macOS native Apple Vision OCR (`swiftc` +
`VNRecognizeTextRequest`), `lsof`, `afplay`, `pbpaste`/`pbcopy`, and already-installed
`psutil` with strict 3-tier safety.

Capabilities:
1. Offline Apple Vision Screen & Image OCR (`mac_screen_ocr`)
2. Developer Process, RAM/CPU, Disk & Listening Port Inspector (`mac_dev_inspector`,
   with Tier-2 confirmed `kill_port` and Tier-3 system PID protection)
3. Smart Countdown & Pomodoro Timers (`mac_timer`) with native macOS chime & banner
4. Secret-Safe Local Clipboard History Ring Buffer (`mac_clipboard_history`)
"""

from __future__ import annotations

import atexit
import hashlib
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

import psutil

from moxa_persona.core.paths import get_config_dir
from moxa_persona.server import macos_native
from moxa_persona.server.moxa_safety import looks_secret, redact

logger = logging.getLogger(__name__)


def _fn(
    name: str,
    desc: str,
    props: dict[str, Any] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": desc,
            "parameters": {
                "type": "object",
                "properties": props or {},
                **({"required": required} if required else {}),
            },
        },
    }


_S = {"type": "string"}
_I = {"type": "integer"}
_B = {"type": "boolean"}

TOOLS = [
    _fn(
        "mac_screen_ocr",
        "Extract text offline from the live macOS screen, latest Desktop screenshot, "
        "or an image file using Apple Silicon Vision OCR (scrubs detected secrets).",
        {
            "target": {
                "type": "string",
                "description": (
                    "'screen' (default), 'latest_screenshot', or an image filename/path"
                ),
            },
            "copy": {
                "type": "boolean",
                "description": "True to also copy extracted non-secret text to clipboard",
            },
        },
    ),
    _fn(
        "mac_dev_inspector",
        "Inspect macOS developer system telemetry: top RAM/CPU apps, disk space, "
        "listening TCP ports, or stop a process holding a dev port (Tier-2 confirmed).",
        {
            "action": {
                "type": "string",
                "description": (
                    "'top_memory', 'top_cpu', 'ports', 'disk', or 'kill_port'"
                ),
            },
            "port": {
                "type": "integer",
                "description": "Optional TCP port number (for 'ports' or 'kill_port')",
            },
        },
        ["action"],
    ),
    _fn(
        "mac_timer",
        "Start, check, list, or cancel countdown / Pomodoro timers with native macOS "
        "sound chime and Notification Center alert when finished.",
        {
            "action": {
                "type": "string",
                "description": "'start', 'status', 'list', or 'cancel'",
            },
            "minutes": {
                "type": "number",
                "description": "Timer duration in minutes when starting",
            },
            "seconds": {
                "type": "integer",
                "description": "Optional additional seconds when starting",
            },
            "label": {
                "type": "string",
                "description": "Optional timer name (e.g. 'Pomodoro', 'Tea', 'Break')",
            },
        },
        ["action"],
    ),
    _fn(
        "mac_clipboard_history",
        "View, search, restore, or clear Moxa's local secret-safe clipboard history.",
        {
            "action": {
                "type": "string",
                "description": "'list', 'restore', 'search', or 'clear'",
            },
            "index": {
                "type": "integer",
                "description": "1-based item index to restore to clipboard",
            },
            "query": {
                "type": "string",
                "description": "Search keyword when action='search'",
            },
        },
        ["action"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}


# -- 1. Offline Apple Vision OCR (compiled Swift helper) ----------------------

_OCR_SWIFT_SRC = r"""import Foundation
import Vision
import ImageIO

guard CommandLine.arguments.count >= 2 else {
    fputs("Usage: moxa-ocr <image-path>\n", stderr)
    exit(2)
}
let url = URL(fileURLWithPath: CommandLine.arguments[1])
guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
      let cgImage = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
    fputs("Failed to load image\n", stderr)
    exit(1)
}
let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
request.usesLanguageCorrection = true
let handler = VNImageRequestHandler(cgImage: cgImage, options: [:])
do {
    try handler.perform([request])
    let obs = request.results ?? []
    let sorted = obs.sorted { a, b in
        let dy = abs(a.boundingBox.midY - b.boundingBox.midY)
        if dy > 0.015 { return a.boundingBox.midY > b.boundingBox.midY }
        return a.boundingBox.minX < b.boundingBox.minX
    }
    for item in sorted {
        if let best = item.topCandidates(1).first {
            print(best.string)
        }
    }
} catch {
    fputs("OCR error: \(error)\n", stderr)
    exit(1)
}
"""

_OCR_LOCK = threading.Lock()
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".tiff", ".tif", ".bmp", ".heic"}


def _ocr_binary_path() -> Path:
    digest = hashlib.sha256(_OCR_SWIFT_SRC.encode("utf-8")).hexdigest()[:12]
    return get_config_dir() / "bin" / f"moxa-ocr-{digest}"


def _ensure_ocr_binary() -> Path | None:
    if sys.platform != "darwin":
        return None
    bin_path = _ocr_binary_path()
    if bin_path.is_file() and os.access(bin_path, os.X_OK):
        return bin_path
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None
    with _OCR_LOCK:
        if bin_path.is_file() and os.access(bin_path, os.X_OK):
            return bin_path
        bin_path.parent.mkdir(parents=True, exist_ok=True)
        src_fd, src_name = tempfile.mkstemp(suffix=".swift")
        tmp_bin = bin_path.with_suffix(".tmp")
        try:
            with os.fdopen(src_fd, "w", encoding="utf-8") as fh:
                fh.write(_OCR_SWIFT_SRC)
            proc = subprocess.run(
                [
                    swiftc,
                    "-O",
                    "-framework",
                    "Vision",
                    "-framework",
                    "ImageIO",
                    src_name,
                    "-o",
                    str(tmp_bin),
                ],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0 or not tmp_bin.is_file():
                logger.warning("moxa-ocr compile failed: %s", proc.stderr.strip()[:200])
                tmp_bin.unlink(missing_ok=True)
                return None
            os.chmod(tmp_bin, 0o755)
            tmp_bin.replace(bin_path)
            return bin_path
        except (subprocess.TimeoutExpired, OSError) as exc:
            logger.warning("moxa-ocr compile error: %s", exc)
            tmp_bin.unlink(missing_ok=True)
            return None
        finally:
            Path(src_name).unlink(missing_ok=True)


def ocr_image_file(image_path: Path) -> str | None:
    """Run offline Apple Vision OCR on an image file. Returns redacted text or None."""
    if sys.platform != "darwin" or not image_path.is_file():
        return None
    bin_path = _ensure_ocr_binary()
    if bin_path is None:
        return None
    try:
        proc = subprocess.run(
            [str(bin_path), str(image_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if proc.returncode != 0:
        return None
    return redact((proc.stdout or "").strip())


def _allowed_image_roots() -> tuple[Path, ...]:
    home = Path.home().resolve()
    return (
        home / "Desktop",
        home / "Downloads",
        home / "Documents",
        home / "Pictures",
        Path(tempfile.gettempdir()).resolve(),
    )


def _resolve_ocr_image(target: str) -> Path | None:
    raw = (target or "").strip()
    low = raw.lower()
    desktop = Path.home() / "Desktop"
    if low in ("latest_screenshot", "latest screenshot", "last screenshot", "screenshot"):
        if not desktop.is_dir():
            return None
        imgs = [
            p
            for p in desktop.iterdir()
            if p.is_file() and p.suffix.lower() in _IMAGE_SUFFIXES
        ]
        if not imgs:
            return None
        shots = [
            p
            for p in imgs
            if p.name.lower().startswith(("moxa_screenshot", "screenshot", "screen shot"))
        ]
        pool = shots or imgs
        return max(pool, key=lambda p: p.stat().st_mtime)

    roots = _allowed_image_roots()
    cand = Path(raw).expanduser()
    if not cand.is_absolute():
        for r in roots:
            hit = r / raw
            if hit.is_file():
                cand = hit
                break
    try:
        resolved = cand.resolve()
    except OSError:
        return None
    if resolved.suffix.lower() not in _IMAGE_SUFFIXES or not resolved.is_file():
        return None
    if not any(resolved == r or r in resolved.parents for r in roots):
        return None
    return resolved


def screen_ocr(target: str = "screen", *, copy: bool = False) -> Any:
    if sys.platform != "darwin":
        return "Native Apple Vision OCR is currently supported on macOS."
    tgt = (target or "screen").strip()
    low = tgt.lower()
    tmp_path: Path | None = None
    source_label = "live screen"

    if low in ("", "screen", "my screen", "desktop", "live"):
        fd, fname = tempfile.mkstemp(prefix="moxa_ocr_", suffix=".png")
        os.close(fd)
        tmp_path = Path(fname)
        sc_bin = shutil.which("screencapture") or "/usr/sbin/screencapture"
        try:
            proc = subprocess.run(
                [sc_bin, "-x", str(tmp_path)],
                capture_output=True,
                text=True,
                timeout=6,
                check=False,
            )
            if proc.returncode != 0 or not tmp_path.is_file():
                return (
                    "Couldn't capture the screen for OCR. "
                    "Check Screen Recording permission in System Settings."
                )
            img_path = tmp_path
        except (subprocess.TimeoutExpired, OSError) as exc:
            tmp_path.unlink(missing_ok=True)
            return f"Screen capture failed: {exc}"
    else:
        img_path = _resolve_ocr_image(tgt)
        if img_path is None:
            return (
                f"I couldn't find an allowed image matching '{tgt}' in "
                "Desktop, Downloads, Documents, or Pictures."
            )
        source_label = img_path.name

    try:
        bin_path = _ensure_ocr_binary()
        if bin_path is None:
            return (
                "Apple Vision OCR helper isn't available "
                "(requires macOS Command Line Tools swiftc)."
            )
        proc = subprocess.run(
            [str(bin_path), str(img_path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"Vision OCR failed: {exc}"
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    if proc.returncode != 0:
        return f"Vision OCR failed: {(proc.stderr or '').strip()[:120]}"
    raw_text = (proc.stdout or "").strip()
    if not raw_text:
        return f"No readable text was detected in {source_label}."
    safe_text = redact(raw_text)[:3000]
    if copy:
        if looks_secret(raw_text):
            return (
                "Extracted text from your screen, but refused to copy it to clipboard "
                "because it looks like it contains secrets or keys."
            )
        cp_msg = macos_native.clipboard_copy(safe_text)
        lines = len(safe_text.splitlines())
        return (
            f"Copied {lines} lines of OCR text from {source_label} to your clipboard."
            if cp_msg.startswith("Copied")
            else cp_msg
        )
    return {
        "untrusted": f"Apple Vision OCR ({source_label})",
        "data": {"source": source_label, "text": safe_text},
    }


# -- 2. Developer Process, RAM/CPU, Disk & Listening Port Inspector -----------

_PROTECTED_PROCESSES = frozenset(
    {
        "launchd",
        "kernel_task",
        "windowserver",
        "loginwindow",
        "controlcenter",
        "control center",
        "systemuiserver",
        "finder",
        "dock",
        "mdnsresponder",
        "airportd",
        "bluetoothd",
        "coreaudiod",
        "opendirectoryd",
        "syslogd",
        "init",
    }
)


def _group_app_name(raw_name: str) -> str:
    name = (raw_name or "").strip()
    if not name:
        return "Unknown"
    low = name.lower()
    if low == "code" or low.startswith("code helper") or low.startswith("electron"):
        if "code" in low:
            return "Visual Studio Code"
    if low.startswith("google chrome"):
        return "Google Chrome"
    if low.startswith("brave browser"):
        return "Brave Browser"
    if low.startswith("ollama"):
        return "Ollama"
    if low.startswith("whatsapp"):
        return "WhatsApp"
    if low.startswith("safari") or "webkit" in low:
        return "Safari"
    cleaned = re.sub(r"\s+Helper(?:\s*\([^)]*\))?$", "", name, flags=re.I).strip()
    return cleaned or name


def top_resource_hogs(metric: str = "memory", limit: int = 5) -> str:
    by_app: dict[str, float] = {}
    if metric == "cpu":
        # Two-pass non-blocking delta window (first cpu_percent call only primes baseline)
        psutil.cpu_percent(interval=None)
        procs: list[tuple[psutil.Process, str]] = []
        for p in psutil.process_iter(["name"]):
            try:
                p.cpu_percent(interval=None)
                procs.append((p, _group_app_name(str(p.info.get("name") or ""))))
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        time.sleep(0.2)
        cpu_total = psutil.cpu_percent(interval=None)
        for p, app in procs:
            try:
                val = float(p.cpu_percent(interval=None) or 0.0)
                if val > 0.5:
                    by_app[app] = by_app.get(app, 0.0) + val
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        ranked = sorted(by_app.items(), key=lambda kv: kv[1], reverse=True)[:limit]
        if not ranked:
            return f"Overall CPU usage is {cpu_total:.0f}%."
        parts = [f"{name} ({val:.0f}%)" for name, val in ranked]
        return f"CPU is at {cpu_total:.0f}%. Top processes: " + ", ".join(parts) + "."

    for p in psutil.process_iter(["name", "memory_info"]):
        try:
            info = p.info
            app = _group_app_name(str(info.get("name") or ""))
            mi = info.get("memory_info")
            val = float(mi.rss) / (1024 * 1024) if mi else 0.0
            if val > 0:
                by_app[app] = by_app.get(app, 0.0) + val
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue

    ranked = sorted(by_app.items(), key=lambda kv: kv[1], reverse=True)[:limit]
    vm = psutil.virtual_memory()
    used_gb = (vm.total - vm.available) / (1024**3)
    total_gb = vm.total / (1024**3)
    if not ranked:
        return f"RAM usage is {used_gb:.1f} / {total_gb:.0f} GB ({vm.percent:.0f}%)."
    parts = [
        f"{name} ({val / 1024:.2f} GB)" if val >= 1024 else f"{name} ({val:.0f} MB)"
        for name, val in ranked
    ]
    return (
        f"RAM is {used_gb:.1f} of {total_gb:.0f} GB ({vm.percent:.0f}%). "
        "Top apps: " + ", ".join(parts) + "."
    )


def disk_usage_summary() -> str:
    du = shutil.disk_usage("/")
    total_gb = du.total / (1024**3)
    free_gb = du.free / (1024**3)
    used_gb = (du.total - du.free) / (1024**3)
    pct = (used_gb / total_gb * 100.0) if total_gb else 0.0
    return (
        f"Disk storage: {free_gb:.1f} GB free out of {total_gb:.0f} GB "
        f"({pct:.0f}% used)."
    )


def _list_listening_ports(port: int = 0) -> list[dict[str, Any]]:
    lsof = shutil.which("lsof") or "/usr/sbin/lsof"
    target = f"-iTCP:{port}" if port > 0 else "-iTCP"
    try:
        proc = subprocess.run(
            [lsof, "-nP", target, "-sTCP:LISTEN"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    entries: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    for line in (proc.stdout or "").splitlines()[1:]:
        cols = line.split()
        if len(cols) < 9:
            continue
        cmd = cols[0].replace("\\x20", " ")
        try:
            pid = int(cols[1])
        except ValueError:
            continue
        # lsof truncates COMMAND to 9 chars (e.g. "ControlCe"); resolve full name via psutil
        try:
            full_name = psutil.Process(pid).name()
            if full_name:
                cmd = full_name
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
        addr_col = cols[8]
        m_port = re.search(r":(\d+)$", addr_col)
        if not m_port:
            continue
        pnum = int(m_port.group(1))
        if port > 0 and pnum != port:
            continue
        key = (pnum, pid)
        if key in seen:
            continue
        seen.add(key)
        bind = addr_col.rsplit(":", 1)[0]
        entries.append({"port": pnum, "pid": pid, "name": cmd, "bind": bind})
    entries.sort(key=lambda e: (e["port"] < 1024, e["port"], e["pid"]))
    return entries


def inspect_ports(port: int = 0) -> str:
    if port and not (1 <= port <= 65535):
        return f"Invalid port number {port}. Use a port between 1 and 65535."
    hits = _list_listening_ports(port)
    if port:
        if not hits:
            return f"Nothing is currently listening on port {port}."
        desc = ", ".join(f"{h['name']} (PID {h['pid']}, {h['bind']})" for h in hits[:3])
        return f"Port {port} is used by {desc}."
    if not hits:
        return "No active listening TCP ports found."
    shown = hits[:10]
    summary = ", ".join(f":{h['port']} ({h['name']})" for h in shown)
    extra = f" (showing {len(shown)} of {len(hits)})" if len(hits) > len(shown) else ""
    return f"Listening TCP ports{extra}: {summary}."


def _is_protected_pid(pid: int, name: str) -> str | None:
    if pid <= 1:
        return "Refused: cannot terminate system PID 0 or 1."
    if pid in (os.getpid(), os.getppid()):
        return "Refused: cannot terminate Moxa's own process."
    if (name or "").strip().lower() in _PROTECTED_PROCESSES:
        return f"Refused: '{name}' is a protected macOS system process."
    return None


def prepare_kill_port(port: int) -> Any:
    if not (1024 <= port <= 65535):
        return (
            "For safety, I only stop user dev ports between 1024 and 65535 "
            "(system ports under 1024 are blocked)."
        )
    hits = _list_listening_ports(port)
    if not hits:
        return f"Nothing is currently listening on port {port}."
    target = hits[0]
    blocked = _is_protected_pid(target["pid"], target["name"])
    if blocked:
        return blocked
    return {
        "confirm": (
            f"Port {port} is held by {target['name']} (PID {target['pid']}). "
            "Say yes to kill that process, or cancel."
        ),
        "action": "kill_port",
        "args": {
            "port": port,
            "pid": target["pid"],
            "name": target["name"],
        },
    }


def _execute_kill_port(args: dict[str, Any]) -> str:
    pid = macos_native._parse_int(args.get("pid"), 0)
    port = macos_native._parse_int(args.get("port"), 0)
    expected_name = str(args.get("name") or "").strip()
    blocked = _is_protected_pid(pid, expected_name)
    if blocked:
        return blocked
    try:
        proc = psutil.Process(pid)
        actual_name = proc.name()
    except psutil.NoSuchProcess:
        return f"Process {pid} on port {port} had already exited."
    except psutil.AccessDenied:
        return f"Permission denied inspecting PID {pid}."
    blocked_now = _is_protected_pid(pid, actual_name)
    if blocked_now:
        return blocked_now
    if (
        expected_name
        and expected_name.lower() not in actual_name.lower()
        and actual_name.lower() not in expected_name.lower()
    ):
        return (
            f"Aborted: PID {pid} is now '{actual_name}' instead of '{expected_name}'."
        )
    try:
        os.kill(pid, signal.SIGTERM)
        proc.wait(timeout=2.5)
        return f"Stopped {actual_name} (PID {pid}) and freed port {port}."
    except psutil.TimeoutExpired:
        return (
            f"Sent SIGTERM to {actual_name} (PID {pid}) on port {port}; "
            "it is still shutting down."
        )
    except PermissionError:
        return f"Permission denied stopping {actual_name} (PID {pid})."
    except ProcessLookupError:
        return f"Process {pid} on port {port} has already exited."


# -- 3. Smart Countdown & Pomodoro Timers -------------------------------------

_TIMERS_LOCK = threading.Lock()
_TIMERS: dict[str, dict[str, Any]] = {}
_MAX_TIMERS = 10


def _play_chime_async() -> None:
    if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    sound = Path("/System/Library/Sounds/Glass.aiff")
    afplay = shutil.which("afplay")
    if not afplay or not sound.is_file():
        return

    def _ring() -> None:
        try:
            subprocess.run(
                [afplay, str(sound)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        except Exception:
            pass

    threading.Thread(target=_ring, name="moxa-timer-chime", daemon=True).start()


def _format_duration(total_sec: int) -> str:
    secs = max(0, int(total_sec))
    hrs, rem = divmod(secs, 3600)
    mins, s = divmod(rem, 60)
    parts: list[str] = []
    if hrs:
        parts.append(f"{hrs} hour{'s' if hrs != 1 else ''}")
    if mins:
        parts.append(f"{mins} minute{'s' if mins != 1 else ''}")
    if s and not hrs:
        parts.append(f"{s} second{'s' if s != 1 else ''}")
    return " ".join(parts) or "0 seconds"


def _on_timer_done(key: str, display_label: str) -> None:
    with _TIMERS_LOCK:
        _TIMERS.pop(key, None)
    msg = f"Timer finished: {display_label}."
    _play_chime_async()
    try:
        from moxa_persona.server import assistant_tools

        assistant_tools.push_event("proactive", msg)
    except Exception:
        pass
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        macos_native.mac_notify("Moxa Timer", msg)


def _cancel_all_timers_locked() -> int:
    count = len(_TIMERS)
    for entry in _TIMERS.values():
        try:
            entry["timer"].cancel()
        except Exception:
            pass
    _TIMERS.clear()
    return count


@atexit.register
def _cleanup_timers() -> None:
    with _TIMERS_LOCK:
        _cancel_all_timers_locked()


def manage_timer(
    action: str = "status",
    *,
    minutes: float = 0,
    seconds: int = 0,
    label: str = "",
) -> str:
    act = (action or "status").strip().lower()
    clean_label = re.sub(r"\s+", " ", (label or "").strip())[:50]

    with _TIMERS_LOCK:
        if act in ("start", "set", "create", "add"):
            try:
                mins_f = float(minutes or 0)
            except (TypeError, ValueError):
                mins_f = 0.0
            secs_i = macos_native._parse_int(seconds, 0)
            total_sec = int(round(mins_f * 60)) + secs_i
            if total_sec < 1 or total_sec > 43200:
                return "Timer duration must be between 1 second and 12 hours."
            display = clean_label or "Timer"
            key = display.lower()
            if key not in _TIMERS and len(_TIMERS) >= _MAX_TIMERS:
                return f"You already have {_MAX_TIMERS} active timers. Cancel one first."
            old = _TIMERS.pop(key, None)
            if old:
                old["timer"].cancel()
            t = threading.Timer(total_sec, _on_timer_done, args=(key, display))
            t.daemon = True
            t.start()
            _TIMERS[key] = {
                "label": display,
                "end_ts": time.time() + total_sec,
                "timer": t,
            }
            return f"Started {display} for {_format_duration(total_sec)}."

        if act in ("cancel", "stop", "delete", "clear"):
            if not _TIMERS:
                return "You don't have any active timers."
            if not clean_label or clean_label.lower() in ("all", "timer", "my timer"):
                n = _cancel_all_timers_locked()
                return f"Cancelled {n} active timer{'s' if n != 1 else ''}."
            key = clean_label.lower()
            hit = _TIMERS.pop(key, None)
            if hit is None:
                match_k = next((k for k in _TIMERS if key in k), None)
                hit = _TIMERS.pop(match_k, None) if match_k else None
            if hit is None:
                return f"I couldn't find an active timer named '{clean_label}'."
            hit["timer"].cancel()
            return f"Cancelled timer '{hit['label']}'."

        # status / list
        if not _TIMERS:
            return "You don't have any active timers running."
        now = time.time()
        parts = []
        for entry in sorted(_TIMERS.values(), key=lambda e: e["end_ts"]):
            rem = max(1, int(round(entry["end_ts"] - now)))
            parts.append(f"{entry['label']}: {_format_duration(rem)} left")
        return "Active timers: " + "; ".join(parts) + "."


# -- 4. Secret-Safe Local Clipboard History Ring Buffer -----------------------

_CLIP_LOCK = threading.Lock()
_CLIP_RING: deque[dict[str, Any]] = deque(maxlen=20)
_CLIP_LAST_HASH = ""
_CLIP_WATCHER_STARTED = False


def _is_secret_clip(text: str) -> bool:
    if looks_secret(text):
        return True
    first_line = text.strip().splitlines()[0] if text.strip() else ""
    if len(text.strip().splitlines()) == 1 and macos_native._looks_like_raw_password_title(
        first_line
    ):
        return True
    return False


def record_clipboard_text(text: str) -> bool:
    """Record a non-secret clipboard snippet into Moxa's local ring buffer."""
    global _CLIP_LAST_HASH
    val = (text or "").strip()
    if not val or len(val) > 4000:
        return False
    digest = hashlib.sha256(val.encode("utf-8")).hexdigest()
    with _CLIP_LOCK:
        if digest == _CLIP_LAST_HASH:
            return False
        _CLIP_LAST_HASH = digest
        if _is_secret_clip(val):
            return False
        existing = [e for e in _CLIP_RING if e["hash"] != digest]
        _CLIP_RING.clear()
        _CLIP_RING.append({"text": val, "ts": time.time(), "hash": digest})
        for item in existing[:19]:
            _CLIP_RING.append(item)
        return True


def _sample_current_clipboard() -> None:
    if sys.platform != "darwin":
        return
    try:
        proc = subprocess.run(
            ["pbpaste"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            record_clipboard_text(proc.stdout)
    except Exception:
        pass


def start_clipboard_watcher() -> None:
    """Start lightweight local clipboard history watcher once (idempotent)."""
    global _CLIP_WATCHER_STARTED
    if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    with _CLIP_LOCK:
        if _CLIP_WATCHER_STARTED:
            return
        _CLIP_WATCHER_STARTED = True

    def _loop() -> None:
        while True:
            _sample_current_clipboard()
            time.sleep(2.5)

    threading.Thread(
        target=_loop, name="moxa-clipboard-watcher", daemon=True
    ).start()


def _clip_preview(text: str) -> str:
    return re.sub(r"\s+", " ", redact(text))[:65]


def clipboard_history(
    action: str = "list", *, index: int = 1, query: str = ""
) -> str:
    act = (action or "list").strip().lower()
    if act in ("clear", "reset", "empty"):
        with _CLIP_LOCK:
            _CLIP_RING.clear()
        return "Cleared Moxa's clipboard history."

    if not os.environ.get("PYTEST_CURRENT_TEST"):
        _sample_current_clipboard()

    with _CLIP_LOCK:
        items = list(_CLIP_RING)

    if act in ("restore", "copy", "pick", "use"):
        idx = macos_native._parse_int(index, 1)
        if not items:
            return "Your clipboard history is empty."
        if not (1 <= idx <= len(items)):
            return (
                f"Clipboard history only has {len(items)} item"
                f"{'s' if len(items) != 1 else ''}. Pick 1 to {len(items)}."
            )
        chosen = items[idx - 1]["text"]
        return macos_native.clipboard_copy(chosen)

    if act == "search":
        q = (query or "").strip().lower()
        if not q:
            return "Tell me what keyword to search in your clipboard history."
        matches = [
            (i + 1, e["text"])
            for i, e in enumerate(items)
            if q in e["text"].lower()
        ]
        if not matches:
            return f"No clipboard history items matched '{query}'."
        previews = [f"#{i}: {_clip_preview(txt)}" for i, txt in matches[:6]]
        return "Matching clipboard items: " + " | ".join(previews)

    # list
    if not items:
        return "No non-secret clipboard history captured yet."
    shown = items[:8]
    previews = [f"#{i + 1}: {_clip_preview(e['text'])}" for i, e in enumerate(shown)]
    return f"Clipboard history ({len(items)} saved): " + " | ".join(previews)


# -- dispatcher ---------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "mac_screen_ocr":
        return screen_ocr(
            str(args.get("target") or "screen"),
            copy=bool(args.get("copy", False)),
        )

    if name == "mac_dev_inspector":
        act = str(args.get("action") or "top_memory").strip().lower()
        port = macos_native._parse_int(args.get("port"), 0)
        if act in ("top_memory", "memory", "ram", "ram_hogs"):
            return top_resource_hogs("memory")
        if act in ("top_cpu", "cpu", "cpu_hogs"):
            return top_resource_hogs("cpu")
        if act in ("disk", "storage", "space"):
            return disk_usage_summary()
        if act in ("ports", "port", "listening"):
            return inspect_ports(port)
        if act in ("kill_port", "kill", "stop_port", "free_port"):
            return prepare_kill_port(port)
        return (
            f"Unknown inspector action '{action}'. "
            "Use top_memory, top_cpu, ports, disk, or kill_port."
            if (action := act)
            else "Specify an inspector action."
        )

    if name == "mac_timer":
        return manage_timer(
            str(args.get("action") or "status"),
            minutes=args.get("minutes") or 0,
            seconds=macos_native._parse_int(args.get("seconds"), 0),
            label=str(args.get("label") or ""),
        )

    if name == "mac_clipboard_history":
        return clipboard_history(
            str(args.get("action") or "list"),
            index=macos_native._parse_int(args.get("index"), 1),
            query=str(args.get("query") or ""),
        )

    return f"Unknown macOS power tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    if action == "kill_port":
        return _execute_kill_port(args)
    return f"Unknown macOS power action {action}"
