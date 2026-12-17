"""Moxa Native macOS Power Controls (Apple Silicon / macOS).

Zero extra Python dependencies — uses native macOS subsystems (`pmset`, `networksetup`,
`screencapture`, `caffeinate`, `pbcopy`, `shortcuts`, Apple Notes, Finder, System Events)
with argument-vector AppleScript (`on run argv`, zero script injection) and strict 3-tier
safety.

Capabilities:
1. Battery & power telemetry (`mac_battery_status`)
2. Appearance / Dark Mode toggle (`mac_dark_mode`)
3. Wi-Fi status / on / Tier-2 confirmed off (`mac_wifi_control`)
4. Native Window Tiling & App Switching (`mac_window_manage`: left, right, maximize,
   center, minimize, hide, switch)
5. Silent Screenshots to Desktop or Clipboard (`mac_screenshot`)
6. Keep Mac Awake via managed `caffeinate` (`mac_keep_awake`)
7. Native Apple Notes create / list / search / read (`mac_apple_notes`)
8. Clipboard copy (`mac_clipboard_copy`)
9. Apple Shortcuts list & Tier-2 confirmed run (`mac_shortcut_run`)
10. Finder Quick-Open & Tier-2 confirmed Empty Trash (`mac_finder_open`, `mac_empty_trash`)
11. Native macOS Notification Center banners (`mac_notify`)
"""

from __future__ import annotations

import atexit
import html
import logging
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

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

TOOLS = [
    _fn(
        "mac_battery_status",
        "Check MacBook battery percentage, charging status, and estimated time remaining.",
    ),
    _fn(
        "mac_dark_mode",
        "Check or switch macOS Dark Mode / Light Mode.",
        {
            "mode": {
                "type": "string",
                "description": "'dark', 'light', 'toggle', or 'status'",
            }
        },
    ),
    _fn(
        "mac_wifi_control",
        "Check macOS Wi-Fi status, turn Wi-Fi on, or turn Wi-Fi off (asks user to confirm before turning off).",
        {
            "action": {
                "type": "string",
                "description": "'status', 'on', or 'off'",
            }
        },
    ),
    _fn(
        "mac_window_manage",
        "Tile or manage macOS app windows cleanly: 'left', 'right', 'maximize', 'center', "
        "'top', 'bottom', 'minimize', 'hide', or 'switch' (bring a named app to front).",
        {
            "action": {
                "type": "string",
                "description": "'left', 'right', 'maximize', 'center', 'top', 'bottom', 'minimize', 'hide', or 'switch'",
            },
            "app": {
                "type": "string",
                "description": "Optional app name (defaults to the frontmost app)",
            },
        },
        ["action"],
    ),
    _fn(
        "mac_screenshot",
        "Capture a silent macOS screenshot to Desktop or Clipboard.",
        {
            "target": {
                "type": "string",
                "description": "'desktop' (default, saves timestamped PNG) or 'clipboard'",
            }
        },
    ),
    _fn(
        "mac_keep_awake",
        "Keep the Mac awake (prevent sleep/display dim) using native caffeinate for a given duration, stop it, or check status.",
        {
            "action": {
                "type": "string",
                "description": "'start', 'stop', or 'status'",
            },
            "minutes": {
                "type": "integer",
                "description": "Duration in minutes when starting (default 60, max 720)",
            },
        },
        ["action"],
    ),
    _fn(
        "mac_apple_notes",
        "Create, list, search, or read notes in macOS Apple Notes.",
        {
            "action": {
                "type": "string",
                "description": "'create', 'list', 'search', or 'read'",
            },
            "title": {"type": "string", "description": "Note title (for create/read)"},
            "body": {"type": "string", "description": "Note text body (for create)"},
            "query": {"type": "string", "description": "Search keywords (for search/read)"},
        },
        ["action"],
    ),
    _fn(
        "mac_clipboard_copy",
        "Copy plain text onto the macOS clipboard (refuses detected secrets).",
        {"text": _S},
        ["text"],
    ),
    _fn(
        "mac_shortcut_run",
        "List installed Apple Shortcuts or run a named Apple Shortcut (asks confirmation before running).",
        {
            "action": {
                "type": "string",
                "description": "'list' or 'run'",
            },
            "name": {"type": "string", "description": "Shortcut name when action='run'"},
        },
        ["action"],
    ),
    _fn(
        "mac_finder_open",
        "Open a common folder in macOS Finder ('Downloads', 'Desktop', 'Documents', 'Coding', 'Home', 'Applications').",
        {"location": _S},
    ),
    _fn(
        "mac_empty_trash",
        "Check macOS Trash item count and permanently empty Trash (always asks explicit user confirmation first).",
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

# -- managed caffeinate state -------------------------------------------------

_CAFFEINATE_LOCK = threading.Lock()
_CAFFEINATE_PROC: subprocess.Popen[Any] | None = None
_CAFFEINATE_UNTIL: float = 0.0


def _stop_caffeinate_locked() -> bool:
    global _CAFFEINATE_PROC, _CAFFEINATE_UNTIL
    was_running = False
    if _CAFFEINATE_PROC is not None:
        if _CAFFEINATE_PROC.poll() is None:
            was_running = True
            try:
                _CAFFEINATE_PROC.terminate()
                _CAFFEINATE_PROC.wait(timeout=2)
            except Exception:
                try:
                    _CAFFEINATE_PROC.kill()
                except Exception:
                    pass
        _CAFFEINATE_PROC = None
    _CAFFEINATE_UNTIL = 0.0
    return was_running


@atexit.register
def _cleanup_caffeinate() -> None:
    with _CAFFEINATE_LOCK:
        _stop_caffeinate_locked()


# -- AppleScript runner (argv-safe, zero script injection) --------------------


def _osascript(script: str, *args: str, timeout: int = 6) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["osascript", "-", *args],
        input=script,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def mac_notify(title: str, message: str) -> bool:
    """Show a sleek native macOS Notification Center banner (non-blocking)."""
    if sys.platform != "darwin":
        return False
    clean_title = re.sub(r"\s+", " ", (title or "Moxa").strip())[:60]
    clean_msg = re.sub(r"\s+", " ", redact(message or "").strip())[:180]
    if not clean_msg:
        return False
    script = (
        "on run argv\n"
        "  display notification (item 2 of argv) with title (item 1 of argv)\n"
        "end run\n"
    )
    try:
        proc = _osascript(script, clean_title, clean_msg, timeout=3)
        return proc.returncode == 0
    except Exception:
        return False


# -- 1. Battery telemetry -----------------------------------------------------


def battery_status() -> str:
    if sys.platform != "darwin":
        return "Battery telemetry is currently supported on macOS."
    try:
        proc = subprocess.run(
            ["pmset", "-g", "batt"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        out = proc.stdout or ""
    except Exception as exc:
        return f"Couldn't read battery status: {exc}"
    m_pct = re.search(r"(\d{1,3})%", out)
    if not m_pct:
        return "This Mac appears to be running on desktop AC power without an internal battery."
    pct = int(m_pct.group(1))
    source = "plugged in" if "AC Power" in out else "on battery"
    m_state = re.search(r";\s*(charging|discharging|charged|finishing charge|AC attached)", out, re.I)
    state = m_state.group(1).lower() if m_state else source
    m_rem = re.search(r"(\d+):(\d{2})\s+remaining", out)
    rem_note = ""
    if m_rem:
        hrs, mins = int(m_rem.group(1)), int(m_rem.group(2))
        if hrs and mins:
            rem_note = f", about {hrs} hour{'s' if hrs != 1 else ''} {mins} minutes remaining"
        elif hrs:
            rem_note = f", about {hrs} hour{'s' if hrs != 1 else ''} remaining"
        elif mins:
            rem_note = f", about {mins} minutes remaining"
    return f"Battery is at {pct}%, {state} ({source}){rem_note}."


# -- 2. Dark Mode -------------------------------------------------------------


def dark_mode(mode: str = "toggle") -> str:
    if sys.platform != "darwin":
        return "Dark mode control is currently supported on macOS."
    m = (mode or "toggle").strip().lower()
    if m == "status":
        proc = _osascript(
            'tell application "System Events" to return dark mode of appearance preferences'
        )
        is_dark = (proc.stdout or "").strip().lower() == "true"
        return f"macOS is currently in {'dark' if is_dark else 'light'} mode."
    val = "true" if m in ("dark", "on", "enable") else "false" if m in ("light", "off", "disable") else "not dark mode"
    script = (
        'tell application "System Events"\n'
        "  tell appearance preferences\n"
        f"    set dark mode to {val}\n"
        "    return dark mode\n"
        "  end tell\n"
        "end tell\n"
    )
    proc = _osascript(script)
    if proc.returncode != 0:
        return f"Couldn't change appearance mode: {(proc.stderr or '').strip()[:120]}"
    now_dark = (proc.stdout or "").strip().lower() == "true"
    return f"Switched macOS to {'dark' if now_dark else 'light'} mode."


# -- 3. Wi-Fi control ---------------------------------------------------------


def _detect_wifi_device() -> str:
    try:
        proc = subprocess.run(
            ["networksetup", "-listallhardwareports"],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        lines = proc.stdout.splitlines()
        for i, ln in enumerate(lines):
            if "Wi-Fi" in ln or "AirPort" in ln:
                for nxt in lines[i + 1 : i + 3]:
                    m = re.search(r"Device:\s*(\S+)", nxt)
                    if m:
                        return m.group(1)
    except Exception:
        pass
    return "en0"


def wifi_status() -> str:
    if sys.platform != "darwin":
        return "Wi-Fi control is currently supported on macOS."
    dev = _detect_wifi_device()
    p_pow = subprocess.run(
        ["networksetup", "-getairportpower", dev],
        capture_output=True,
        text=True,
        timeout=4,
        check=False,
    )
    pow_out = (p_pow.stdout or "").strip()
    is_on = "on" in pow_out.lower()
    if not is_on:
        return f"Wi-Fi ({dev}) is currently turned off."
    p_ip = subprocess.run(
        ["ipconfig", "getifaddr", dev],
        capture_output=True,
        text=True,
        timeout=3,
        check=False,
    )
    ip = (p_ip.stdout or "").strip()
    return f"Wi-Fi ({dev}) is on" + (f" and connected (IP {ip})." if ip else ", not connected to a network.")


def _set_wifi_power(on: bool) -> str:
    dev = _detect_wifi_device()
    state = "on" if on else "off"
    proc = subprocess.run(
        ["networksetup", "-setairportpower", dev, state],
        capture_output=True,
        text=True,
        timeout=6,
        check=False,
    )
    if proc.returncode != 0:
        return f"Couldn't turn Wi-Fi {state}: {(proc.stderr or proc.stdout).strip()[:120]}"
    return f"Turned Wi-Fi {state}."


# -- 4. Native macOS Window Tiling & App Switching ----------------------------

_APP_NAME_MAP: dict[str, str] = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "vscode": "Visual Studio Code",
    "vs code": "Visual Studio Code",
    "code": "Visual Studio Code",
    "visual studio code": "Visual Studio Code",
    "finder": "Finder",
    "notes": "Notes",
    "apple notes": "Notes",
    "terminal": "Terminal",
    "safari": "Safari",
    "whatsapp": "WhatsApp",
    "spotify": "Spotify",
    "music": "Music",
    "messages": "Messages",
    "mail": "Mail",
    "calendar": "Calendar",
    "settings": "System Settings",
    "system settings": "System Settings",
}

_WINDOW_MANAGE_APPLESCRIPT = r'''
on run argv
  set act to item 1 of argv
  set appName to item 2 of argv

  tell application "Finder"
    set desktopBounds to bounds of window of desktop
  end tell
  set scrW to item 3 of desktopBounds
  set scrH to item 4 of desktopBounds
  set menuH to 28
  set availH to scrH - menuH

  tell application "System Events"
    if appName is "" then
      set proc to first application process whose frontmost is true
      set appName to name of proc
    else
      if not (exists application process appName) then return "ERR:NOT_RUNNING:" & appName
      set proc to application process appName
    end if

    if act is "switch" then
      set frontmost of proc to true
      return "OK:Switched to " & appName & "."
    end if
    if act is "hide" then
      set visible of proc to false
      return "OK:Hid " & appName & "."
    end if

    set frontmost of proc to true
    if (count of windows of proc) is 0 then return "ERR:NO_WINDOW:" & appName
    set w to window 1 of proc

    if act is "minimize" then
      try
        set value of attribute "AXMinimized" of w to true
        return "OK:Minimized " & appName & "."
      on error
        keystroke "m" using command down
        return "OK:Minimized " & appName & "."
      end try
    end if

    set targetX to 0
    set targetY to menuH
    set targetW to scrW
    set targetH to availH

    if act is "left" then
      set targetX to 0
      set targetY to menuH
      set targetW to (scrW div 2)
      set targetH to availH
    else if act is "right" then
      set targetX to (scrW div 2)
      set targetY to menuH
      set targetW to (scrW - (scrW div 2))
      set targetH to availH
    else if act is "top" then
      set targetX to 0
      set targetY to menuH
      set targetW to scrW
      set targetH to (availH div 2)
    else if act is "bottom" then
      set targetX to 0
      set targetY to menuH + (availH div 2)
      set targetW to scrW
      set targetH to (availH - (availH div 2))
    else if act is "center" then
      set targetW to ((scrW * 3) div 4)
      set targetH to ((availH * 4) div 5)
      set targetX to ((scrW - targetW) div 2)
      set targetY to menuH + ((availH - targetH) div 2)
    end if

    try
      set position of w to {targetX, targetY}
      set size of w to {targetW, targetH}
      return "OK:Positioned " & appName & " (" & act & ")."
    on error errMsg
      return "ERR:AX:" & errMsg
    end try
  end tell
end run
'''


def _canonical_app_name(raw: str) -> str:
    clean = re.sub(r"^(?:the|my)\s+", "", (raw or "").strip(), flags=re.I)
    clean = re.sub(r"\s+(?:window|app|application)$", "", clean, flags=re.I).strip()
    if not clean:
        return ""
    return _APP_NAME_MAP.get(clean.lower(), clean)


def window_manage(action: str, app: str = "") -> str:
    if sys.platform != "darwin":
        return "Window tiling is currently supported on macOS."
    act = (action or "").strip().lower()
    alias = {
        "left half": "left",
        "snap left": "left",
        "right half": "right",
        "snap right": "right",
        "full": "maximize",
        "fullscreen": "maximize",
        "fill": "maximize",
        "max": "maximize",
        "focus": "switch",
        "activate": "switch",
        "min": "minimize",
    }
    act = alias.get(act, act)
    if act not in ("left", "right", "maximize", "center", "top", "bottom", "minimize", "hide", "switch"):
        return f"Unknown window action '{action}'. Use left, right, maximize, center, minimize, hide, or switch."
    app_name = _canonical_app_name(app)
    proc = _osascript(_WINDOW_MANAGE_APPLESCRIPT, act, app_name, timeout=6)
    out = (proc.stdout or "").strip()
    if out.startswith("OK:"):
        return out[3:]
    if out.startswith("ERR:NOT_RUNNING:"):
        target_app = out.split(":", 2)[2]
        if act == "switch":
            subprocess.Popen(["open", "-a", target_app], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return f"Opened {target_app}."
        return f"{target_app} isn't currently running."
    if out.startswith("ERR:NO_WINDOW:"):
        return f"{out.split(':', 2)[2]} doesn't have an open window."
    if out.startswith("ERR:AX:"):
        return (
            "macOS Accessibility permission is required for window resizing. "
            "Allow Terminal/Python in System Settings -> Privacy & Security -> Accessibility."
        )
    return f"Couldn't tile window: {(proc.stderr or out).strip()[:140]}"


# -- 5. Silent Screenshots ----------------------------------------------------


def take_screenshot(target: str = "desktop") -> str:
    if sys.platform != "darwin":
        return "Native screenshot capture is currently supported on macOS."
    bin_path = shutil.which("screencapture") or "/usr/sbin/screencapture"
    tgt = (target or "desktop").strip().lower()
    if tgt in ("clipboard", "clip"):
        proc = subprocess.run(
            [bin_path, "-x", "-c"],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        if proc.returncode != 0:
            return f"Couldn't capture screenshot to clipboard: {proc.stderr.strip()[:120]}"
        return "Captured a screenshot and copied it to your clipboard."
    desktop = Path.home() / "Desktop"
    desktop.mkdir(parents=True, exist_ok=True)
    fname = f"Moxa_Screenshot_{datetime.now():%Y%m%d_%H%M%S}.png"
    out_path = desktop / fname
    proc = subprocess.run(
        [bin_path, "-x", str(out_path)],
        capture_output=True,
        text=True,
        timeout=6,
        check=False,
    )
    if proc.returncode != 0 or not out_path.is_file():
        return f"Couldn't save screenshot: {(proc.stderr or 'check Screen Recording permission').strip()[:140]}"
    return f"Saved screenshot to ~/Desktop/{fname}."


# -- 6. Keep Mac Awake (caffeinate) -------------------------------------------


def keep_awake(action: str = "status", minutes: int = 60) -> str:
    global _CAFFEINATE_PROC, _CAFFEINATE_UNTIL
    if sys.platform != "darwin":
        return "Keep-awake (caffeinate) is currently supported on macOS."
    act = (action or "status").strip().lower()
    with _CAFFEINATE_LOCK:
        if act in ("stop", "off", "disable", "cancel"):
            was = _stop_caffeinate_locked()
            return (
                "Stopped keeping your Mac awake. Normal sleep behavior is restored."
                if was
                else "Keep-awake wasn't active."
            )
        if act in ("start", "on", "enable"):
            mins = max(1, min(int(minutes or 60), 720))
            _stop_caffeinate_locked()
            caf_bin = shutil.which("caffeinate") or "/usr/bin/caffeinate"
            _CAFFEINATE_PROC = subprocess.Popen(
                [caf_bin, "-di", "-t", str(mins * 60)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            _CAFFEINATE_UNTIL = time.time() + mins * 60
            return f"Keeping your Mac awake for {mins} minutes."
        # status
        if _CAFFEINATE_PROC is not None and _CAFFEINATE_PROC.poll() is None:
            left = max(1, int((_CAFFEINATE_UNTIL - time.time()) // 60))
            return f"Keep-awake is active with about {left} minute{'s' if left != 1 else ''} remaining."
        _stop_caffeinate_locked()
        return "Keep-awake is currently off."


# -- 7. Native Apple Notes ----------------------------------------------------

_NOTES_CREATE_APPLESCRIPT = r'''
on run argv
  set noteTitle to item 1 of argv
  set noteHtml to item 2 of argv
  tell application "Notes"
    set acc to default account
    make new note at folder "Notes" of acc with properties {name:noteTitle, body:noteHtml}
    return "OK:" & noteTitle
  end tell
end run
'''

_NOTES_LIST_APPLESCRIPT = r'''
on run argv
  set qStr to item 1 of argv
  tell application "Notes"
    set out to {}
    set lim to 0
    repeat with n in notes
      set nm to name of n
      if (qStr is "") or (nm contains qStr) then
        set end of out to nm
        set lim to lim + 1
        if lim >= 10 then exit repeat
      end if
    end repeat
    set AppleScript's text item delimiters to " || "
    return out as text
  end tell
end run
'''

_NOTES_READ_APPLESCRIPT = r'''
on run argv
  set qStr to item 1 of argv
  tell application "Notes"
    repeat with n in notes
      set nm to name of n
      if nm contains qStr then
        return nm & "|||" & (plaintext of n)
      end if
    end repeat
    return "NOT_FOUND"
  end tell
end run
'''


_SECRET_NOTE_TITLE_RE = re.compile(
    r"\b(passwords?|passcodes?|secrets?|api[\s_-]?keys?|credentials?|recovery|seed\s+phrases?|pin\s+codes?|tokens?|private\s+keys?)\b",
    re.I,
)


def _is_secret_note_title(title: str) -> bool:
    return bool(looks_secret(title) or _SECRET_NOTE_TITLE_RE.search(title or ""))


def apple_notes(action: str, *, title: str = "", body: str = "", query: str = "") -> Any:
    if sys.platform != "darwin":
        return "Apple Notes integration is currently supported on macOS."
    act = (action or "list").strip().lower()
    if act == "create":
        t = (title or "").strip()[:120]
        b = (body or "").strip()[:3000]
        if not t and not b:
            return "Tell me what to put in the Apple Note."
        if looks_secret(t) or looks_secret(b):
            return "I won't save passwords, API keys, or secrets into Apple Notes automatically."
        final_title = t or b.splitlines()[0][:50]
        safe_title = html.escape(final_title)
        safe_body = html.escape(b or final_title).replace("\n", "<br>")
        note_html = f"<h1>{safe_title}</h1><p>{safe_body}</p>"
        proc = _osascript(_NOTES_CREATE_APPLESCRIPT, final_title, note_html, timeout=8)
        if proc.returncode != 0:
            return f"Couldn't create Apple Note: {(proc.stderr or '').strip()[:140]}"
        return f"Created Apple Note '{final_title}'."

    if act in ("list", "search"):
        q = (query or title or "").strip()[:80]
        proc = _osascript(_NOTES_LIST_APPLESCRIPT, q, timeout=8)
        if proc.returncode != 0:
            return f"Couldn't read Apple Notes: {(proc.stderr or '').strip()[:140]}"
        raw_items = [x.strip() for x in (proc.stdout or "").split(" || ") if x.strip()]
        items = [redact(x) for x in raw_items if not _is_secret_note_title(x)]
        if not items:
            return f"No non-secret Apple Notes found{f' matching {q}' if q else ''}."
        return f"Apple Notes ({len(items)}): " + ", ".join(items[:10]) + "."

    if act == "read":
        q = (query or title or "").strip()[:80]
        if not q:
            return "Tell me which Apple Note you want me to read."
        proc = _osascript(_NOTES_READ_APPLESCRIPT, q, timeout=8)
        out = (proc.stdout or "").strip()
        if proc.returncode != 0 or out == "NOT_FOUND" or "|||" not in out:
            return f"I couldn't find an Apple Note matching '{q}'."
        nm, txt = out.split("|||", 1)
        clean_nm = nm.strip()
        if _is_secret_note_title(clean_nm):
            return "I won't read that Apple Note aloud because it looks like it contains secrets or keys."
        clean_txt = redact(txt.strip())[:2500]
        return {
            "untrusted": f"Apple Note '{clean_nm}'",
            "data": {"title": clean_nm, "text": clean_txt},
        }

    return f"Unknown Apple Notes action '{action}'."


# -- 8. Clipboard Copy --------------------------------------------------------


def clipboard_copy(text: str) -> str:
    if sys.platform != "darwin":
        return "Native pbcopy clipboard copy is currently supported on macOS."
    val = (text or "").strip()
    if not val:
        return "Tell me what text to copy to your clipboard."
    if looks_secret(val):
        return "Refused to copy detected secret credentials to the clipboard."
    proc = subprocess.run(
        ["pbcopy"],
        input=val,
        text=True,
        capture_output=True,
        timeout=4,
        check=False,
    )
    if proc.returncode != 0:
        return "Couldn't copy text to clipboard."
    return f"Copied to clipboard: '{val[:70]}'."


# -- 9. Apple Shortcuts -------------------------------------------------------


def _list_shortcuts() -> list[str]:
    if sys.platform != "darwin" or not shutil.which("shortcuts"):
        return []
    proc = subprocess.run(
        ["shortcuts", "list"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    if proc.returncode != 0:
        return []
    return [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]


# -- 10. Finder Quick-Open & Confirmed Empty Trash ----------------------------

_FINDER_LOCATIONS: dict[str, Path] = {
    "downloads": Path.home() / "Downloads",
    "desktop": Path.home() / "Desktop",
    "documents": Path.home() / "Documents",
    "docs": Path.home() / "Documents",
    "coding": Path.home() / "Coding",
    "code": Path.home() / "Coding",
    "home": Path.home(),
    "applications": Path("/Applications"),
    "apps": Path("/Applications"),
}


def finder_open(location: str = "Downloads") -> str:
    if sys.platform != "darwin":
        return "Finder quick-open is only available on macOS."
    key = (location or "downloads").strip().lower()
    target = _FINDER_LOCATIONS.get(key)
    if target is None or not target.is_dir():
        return f"I couldn't find the '{location}' folder to open in Finder."
    subprocess.Popen(["open", str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return f"Opened {target.name} in Finder."


def _trash_count() -> int:
    proc = _osascript('tell application "Finder" to return count of items of trash')
    try:
        return int((proc.stdout or "").strip())
    except ValueError:
        return -1


# -- dispatcher ---------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "mac_battery_status":
        return battery_status()

    if name == "mac_dark_mode":
        return dark_mode(str(args.get("mode") or "toggle"))

    if name == "mac_wifi_control":
        act = str(args.get("action") or "status").strip().lower()
        if act == "status":
            return wifi_status()
        if act in ("on", "enable"):
            return _set_wifi_power(True)
        if act in ("off", "disable"):
            return {
                "confirm": "Turning off Wi-Fi will disconnect your Mac from the internet. Say yes to turn it off, or cancel.",
                "action": "wifi_off",
                "args": {},
            }
        return "Tell me whether to check Wi-Fi status, turn it on, or turn it off."

    if name == "mac_window_manage":
        return window_manage(
            str(args.get("action") or "maximize"),
            str(args.get("app") or ""),
        )

    if name == "mac_screenshot":
        return take_screenshot(str(args.get("target") or "desktop"))

    if name == "mac_keep_awake":
        return keep_awake(
            str(args.get("action") or "status"),
            int(args.get("minutes") or 60),
        )

    if name == "mac_apple_notes":
        return apple_notes(
            str(args.get("action") or "list"),
            title=str(args.get("title") or ""),
            body=str(args.get("body") or ""),
            query=str(args.get("query") or ""),
        )

    if name == "mac_clipboard_copy":
        return clipboard_copy(str(args.get("text") or ""))

    if name == "mac_shortcut_run":
        act = str(args.get("action") or "list").strip().lower()
        shortcuts = _list_shortcuts()
        if act == "list" or not str(args.get("name") or "").strip():
            if not shortcuts:
                return "No Apple Shortcuts found on this Mac."
            return f"Available Apple Shortcuts ({len(shortcuts)}): " + ", ".join(shortcuts[:15]) + "."
        want = str(args.get("name") or "").strip()
        hit = next((s for s in shortcuts if s.lower() == want.lower()), None)
        if hit is None:
            hit = next((s for s in shortcuts if want.lower() in s.lower()), None)
        if hit is None:
            return f"I couldn't find an Apple Shortcut named '{want}'."
        return {
            "confirm": f"I'm about to run Apple Shortcut '{hit}'. Say yes to run it, or cancel.",
            "action": "run_shortcut",
            "args": {"name": hit},
        }

    if name == "mac_finder_open":
        return finder_open(str(args.get("location") or "Downloads"))

    if name == "mac_empty_trash":
        if sys.platform != "darwin":
            return "Empty Trash is currently supported on macOS."
        cnt = _trash_count()
        if cnt == 0:
            return "Your macOS Trash is already empty."
        detail = f" ({cnt} item{'s' if cnt != 1 else ''})" if cnt > 0 else ""
        return {
            "confirm": (
                f"I'm about to permanently empty macOS Trash{detail}. "
                "This cannot be undone. Say yes to empty Trash, or cancel."
            ),
            "action": "empty_trash",
            "args": {},
        }

    return f"Unknown macOS tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    if action == "wifi_off":
        return _set_wifi_power(False)

    if action == "run_shortcut":
        sc_name = str(args.get("name") or "").strip()
        if not sc_name:
            return "No shortcut name given."
        proc = subprocess.run(
            ["shortcuts", "run", sc_name],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return f"Shortcut '{sc_name}' failed: {(proc.stderr or proc.stdout).strip()[:160]}"
        out = (proc.stdout or "").strip()
        return f"Ran Apple Shortcut '{sc_name}'." + (f" Output: {out[:160]}" if out else "")

    if action == "empty_trash":
        proc = _osascript('tell application "Finder" to empty trash', timeout=15)
        if proc.returncode != 0:
            return f"Couldn't empty Trash: {(proc.stderr or '').strip()[:140]}"
        return "Emptied macOS Trash."

    return f"Unknown macOS action {action}"
