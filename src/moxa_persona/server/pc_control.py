"""Ultron PC control (Windows): open/close apps, system status, temp cleanup,
startup apps.

Safety model (OWASP LLM06 "excessive agency"): read-only and low-risk actions
run directly. Anything that closes, deletes or changes settings is only
*prepared* here and returned as {"confirm": ...}; the brain holds it and runs
``execute()`` only after the user's next message is a clear yes. Websites the
user didn't name themselves also need a yes, so injected text can't use the
browser to leak data to an attacker's URL.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus, urlparse

import httpx
import psutil

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "open_app",
            "description": "Open/launch an app on the user's PC by name (e.g. Chrome, Edge, Notepad, VS Code, Spotify, Calculator, File Explorer, Settings).",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_website",
            "description": (
                "Open a website in the USER'S OWN everyday browser just for them to look at, or search Google when given plain words. "
                "If the user says 'your browser'/'Ultron browser', or you will need to read, click, type or press keys "
                "(like F12) on the site, use browser_open instead."
            ),
            "parameters": {
                "type": "object",
                "properties": {"url_or_search": {"type": "string"}},
                "required": ["url_or_search"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "system_status",
            "description": "Current CPU, RAM and disk usage plus the apps using the most memory/CPU.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "close_app",
            "description": "Close a running app by name (asks the user to confirm first; unsaved work may be lost).",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "clean_temp_files",
            "description": "Free disk space by deleting temporary files older than a day (shows the size and asks the user to confirm first).",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "scroll_screen",
            "description": (
                "Scroll the active browser or app window (e.g. Facebook, Instagram, LinkedIn, "
                "YouTube, or any news feed) down, up, to top, or to bottom."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "direction": {
                        "type": "string",
                        "description": "'down', 'up', 'top', or 'bottom' (default 'down')",
                    },
                    "amount": {
                        "type": "integer",
                        "description": "How many scroll steps (1-10), default 1",
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional site/tab/app name (e.g. 'facebook', 'instagram', 'linkedin', 'chrome')",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "auto_scroll",
            "description": (
                "Start or stop hands-free continuous auto-scrolling of the current feed "
                "(e.g. Facebook, Instagram, LinkedIn, news feed)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "'start' or 'stop'",
                    },
                    "direction": {
                        "type": "string",
                        "description": "'down' or 'up' (default 'down')",
                    },
                    "speed": {
                        "type": "string",
                        "description": "'slow', 'normal', or 'fast' (default 'normal')",
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional site/tab name to scroll (e.g. 'facebook')",
                    },
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "focus_moxa_ui",
            "description": (
                "Bring the Moxa voice HUD tab/window back to the foreground in Google Chrome "
                "(or open http://127.0.0.1:5173/moxa if closed)."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "switch_chrome_tab",
            "description": (
                "Switch between open Google Chrome tabs by site/title name, move to next/previous tab, "
                "or list open tabs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "'switch', 'next', 'previous', or 'list' (default 'switch')",
                    },
                    "target": {
                        "type": "string",
                        "description": "Tab name or site keyword (e.g. 'youtube', 'facebook', 'linkedin', 'moxa')",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "youtube_play",
            "description": (
                "Search YouTube and either play the top matching video directly (open_first=true) "
                "or show YouTube search results (open_first=false) in Google Chrome."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Video title, artist, topic, or search query",
                    },
                    "open_first": {
                        "type": "boolean",
                        "description": "True to immediately open and play the top matching video; False to only open search results",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chrome_click_item",
            "description": (
                "Click or open a specific video (by ordinal 1..10 or title keywords) on YouTube, "
                "or click a visible link/button by text on the active Google Chrome tab."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Title keywords or button/link text to click",
                    },
                    "index": {
                        "type": "integer",
                        "description": "1-based video/item index (e.g. 1 for first video, 2 for second)",
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional Chrome tab hint (e.g. 'youtube', 'facebook')",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "youtube_control",
            "description": (
                "Control YouTube video playback in Chrome (even in the background): "
                "pause, play, toggle, skip_ad, next, mute, fullscreen, forward, back."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": "'pause', 'play', 'toggle', 'skip_ad', 'next', 'mute', 'fullscreen', 'forward', or 'back'",
                    }
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chrome_read_tab",
            "description": (
                "Read the title, URL, visible video titles (on YouTube), or visible text of the user's "
                "active non-Moxa Google Chrome tab (or a named tab like 'youtube' or 'facebook')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "type": "string",
                        "description": "Optional tab keyword (e.g. 'youtube', 'facebook', 'linkedin')",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "startup_apps",
            "description": "List apps that start automatically with Windows and whether each is enabled.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_startup_app",
            "description": "Enable or disable an app starting with Windows (asks the user to confirm first).",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
                "required": ["name", "enabled"],
            },
        },
    },
]
NAMES = {t["function"]["name"] for t in TOOLS}

# Never offered for closing: killing these breaks Windows or Ultron itself.
_PROTECTED = {
    "system",
    "registry",
    "smss",
    "csrss",
    "wininit",
    "winlogon",
    "services",
    "lsass",
    "svchost",
    "dwm",
    "explorer",
    "fontdrvhost",
    "sihost",
    "ctfmon",
    "conhost",
    "audiodg",
    "memory compression",
    "python",
    "pythonw",
    "node",
    "uv",
    "ollama",
    "ollama app",
    "llama-server",
    "ultron",
    "moxa",
    "msmpeng",
    "launchd",
    "windowserver",
    "finder",
    "dock",
    "loginwindow",
    "systemuiserver",
    "coreaudiod",
}

_MAC_ALIASES = {
    "chrome": "Google Chrome",
    "google chrome": "Google Chrome",
    "safari": "Safari",
    "edge": "Microsoft Edge",
    "microsoft edge": "Microsoft Edge",
    "firefox": "Firefox",
    "notes": "Notes",
    "notepad": "TextEdit",
    "textedit": "TextEdit",
    "calculator": "Calculator",
    "calc": "Calculator",
    "finder": "Finder",
    "file explorer": "Finder",
    "explorer": "Finder",
    "files": "Finder",
    "settings": "System Settings",
    "system settings": "System Settings",
    "activity monitor": "Activity Monitor",
    "task manager": "Activity Monitor",
    "terminal": "Terminal",
    "iterm": "iTerm",
    "vs code": "Visual Studio Code",
    "vscode": "Visual Studio Code",
    "visual studio code": "Visual Studio Code",
    "spotify": "Spotify",
    "music": "Music",
    "messages": "Messages",
    "mail": "Mail",
    "calendar": "Calendar",
    "slack": "Slack",
    "discord": "Discord",
    "telegram": "Telegram",
}

_ALIASES = {
    "chrome": "chrome",
    "google chrome": "chrome",
    "edge": "msedge",
    "microsoft edge": "msedge",
    "notepad": "notepad",
    "calculator": "calc",
    "calc": "calc",
    "paint": "mspaint",
    "file explorer": "explorer",
    "explorer": "explorer",
    "files": "explorer",
    "settings": "ms-settings:",
    "task manager": "taskmgr",
    "terminal": "wt",
    "cmd": "cmd",
    "command prompt": "cmd",
    "powershell": "powershell",
    "vs code": "code",
    "vscode": "code",
    "visual studio code": "code",
    "control panel": "control",
}


# -- helpers -------------------------------------------------------------------


def _start_menu_shortcuts() -> dict[str, Path]:
    if sys.platform == "darwin":
        found: dict[str, Path] = {}
        for root in (
            Path("/Applications"),
            Path("/System/Applications"),
            Path.home() / "Applications",
        ):
            if root.exists():
                for app in root.glob("*.app"):
                    found.setdefault(app.stem.lower(), app)
        return found
    roots = [
        Path(os.environ.get("ProgramData", r"C:\ProgramData"))
        / r"Microsoft\Windows\Start Menu\Programs",
        Path(os.environ.get("APPDATA", "")) / r"Microsoft\Windows\Start Menu\Programs",
    ]
    found = {}
    for root in roots:
        if root.exists():
            for lnk in root.rglob("*.lnk"):
                found.setdefault(lnk.stem.lower(), lnk)
    return found


def _match_processes(name: str) -> list[psutil.Process]:
    """Running user apps whose exe or friendly name matches *name*."""
    from moxa_persona.server.app_tracker import _NAMES

    want = name.lower().strip().removesuffix(".exe")
    exe_targets = {k for k, v in _NAMES.items() if want in v.lower() or want == k}
    exe_targets.add(_ALIASES.get(want, want))
    procs = []
    for p in psutil.process_iter(["name", "username"]):
        exe = (p.info["name"] or "").lower().removesuffix(".exe")
        if exe in _PROTECTED or not p.info.get("username"):
            continue
        if exe in exe_targets or (len(want) >= 4 and want in exe):
            procs.append(p)
    return procs


def _dir_size(path: Path, older_than: float) -> tuple[int, int]:
    size = count = 0
    for root, _dirs, files in os.walk(path):
        for f in files:
            try:
                st = os.stat(os.path.join(root, f))
                if st.st_mtime < older_than:
                    size += st.st_size
                    count += 1
            except OSError:
                pass
    return size, count


def _temp_dirs() -> list[Path]:
    if sys.platform == "darwin":
        dirs = [Path(tempfile.gettempdir())]
        return [d for d in dict.fromkeys(dirs) if str(d) and d.exists()]
    dirs = [Path(os.environ.get("TEMP", "")), Path(r"C:\Windows\Temp")]
    return [d for d in dict.fromkeys(dirs) if str(d) and d.exists()]


_RUN_KEYS = [
    ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\Run"),
    ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\Run"),
]
_APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"


def _startup_entries() -> list[dict[str, Any]]:
    if sys.platform == "darwin":
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        out: list[dict[str, Any]] = []
        if agents_dir.exists():
            for plist in sorted(agents_dir.glob("*.plist")):
                out.append(
                    {
                        "name": plist.stem,
                        "enabled": not plist.name.endswith(".disabled"),
                        "scope": "LaunchAgents",
                    }
                )
        return out
    if sys.platform != "win32":
        return []
    import winreg

    out = []
    for hive_name, key in _RUN_KEYS:
        hive = (
            winreg.HKEY_CURRENT_USER
            if hive_name == "HKCU"
            else winreg.HKEY_LOCAL_MACHINE
        )
        try:
            with winreg.OpenKey(hive, key) as k:
                i = 0
                while True:
                    try:
                        name, _cmd, _ = winreg.EnumValue(k, i)
                    except OSError:
                        break
                    i += 1
                    enabled = True
                    try:  # Task Manager's on/off flag: first byte 0x03 = disabled
                        with winreg.OpenKey(hive, _APPROVED) as a:
                            enabled = winreg.QueryValueEx(a, name)[0][0] != 3
                    except OSError:
                        pass
                    out.append({"name": name, "enabled": enabled, "scope": hive_name})
        except OSError:
            pass
    return out


def _open_local_path(target: str) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", target])
    elif sys.platform == "win32":
        os.startfile(target)  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", target])


# -- tools (called by the brain) ------------------------------------------------


_AUTO_SCROLL_LOCK = threading.Lock()
_AUTO_SCROLL_STOP = threading.Event()
_AUTO_SCROLL_THREAD: threading.Thread | None = None
_AUTO_SCROLL_SPEEDS = {"slow": 2.6, "normal": 1.5, "fast": 0.8}

_SITE_HOST_HINTS: dict[str, str] = {
    "facebook": "facebook.com",
    "fb": "facebook.com",
    "instagram": "instagram.com",
    "insta": "instagram.com",
    "ig": "instagram.com",
    "linkedin": "linkedin.com",
    "youtube": "youtube.com",
    "yt": "youtube.com",
    "twitter": "x.com",
    "x": "x.com",
    "reddit": "reddit.com",
    "github": "github.com",
    "gmail": "mail.google.com",
    "classroom": "classroom.google.com",
    "google classroom": "classroom.google.com",
    "news": "news",
}


def stop_auto_scroll() -> bool:
    """Stop any active hands-free auto-scroll loop. Returns True if one was running."""
    global _AUTO_SCROLL_THREAD
    with _AUTO_SCROLL_LOCK:
        was_running = bool(_AUTO_SCROLL_THREAD and _AUTO_SCROLL_THREAD.is_alive())
        _AUTO_SCROLL_STOP.set()
        _AUTO_SCROLL_THREAD = None
        return was_running


def _escape_applescript(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _mac_chrome_find_and_scroll(
    direction: str, amount: int, target: str
) -> tuple[bool, str]:
    """Focus the requested (or active non-Moxa) Chrome tab and scroll via JS if allowed.

    Returns ``(scrolled_via_js, matched_tab_label)``. Even when Chrome blocks
    JavaScript from Apple Events, switching to the matching tab still positions
    Chrome on the right feed tab for OS-level scroll keys.
    """
    hint = _SITE_HOST_HINTS.get(target.lower(), target.lower()) if target else ""
    safe_hint = _escape_applescript(hint)
    px = (680 if direction == "down" else -680) * amount
    if direction == "top":
        js_cmd = "window.scrollTo({top: 0, behavior: 'smooth'});"
    elif direction == "bottom":
        js_cmd = "window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'});"
    else:
        js_cmd = f"window.scrollBy({{top: {px}, behavior: 'smooth'}});"

    script = f'''
tell application "System Events"
  if not (exists process "Google Chrome") then return "NO_CHROME"
end tell
tell application "Google Chrome"
  if (count of windows) is 0 then return "NO_WINDOW"
  set targetWin to missing value
  set targetTabIdx to 0
  set targetLabel to ""
  set hintStr to "{safe_hint}"
  if hintStr is not "" then
    repeat with w in windows
      set idx to 0
      repeat with t in tabs of w
        set idx to idx + 1
        set u to URL of t
        set ttl to title of t
        if (u contains hintStr) or (ttl contains hintStr) then
          set targetWin to w
          set targetTabIdx to idx
          set targetLabel to ttl
          exit repeat
        end if
      end repeat
      if targetWin is not missing value then exit repeat
    end repeat
  end if
  if targetWin is missing value then
    set w1 to front window
    set activeU to URL of active tab of w1
    if (activeU contains "127.0.0.1:5173/moxa") or (activeU contains "localhost:5173/moxa") then
      repeat with w in windows
        set idx to 0
        repeat with t in tabs of w
          set idx to idx + 1
          set u to URL of t
          if (u does not contain "127.0.0.1:5173/moxa") and (u does not contain "localhost:5173/moxa") and (u starts with "http") then
            set targetWin to w
            set targetTabIdx to idx
            set targetLabel to title of t
            exit repeat
          end if
        end repeat
        if targetWin is not missing value then exit repeat
      end repeat
    else
      set targetWin to w1
      set targetTabIdx to active tab index of w1
      set targetLabel to title of active tab of w1
    end if
  end if
  if targetWin is missing value then return "NO_FEED_TAB"
  set active tab index of targetWin to targetTabIdx
  set index of targetWin to 1
  activate
  try
    execute tab targetTabIdx of targetWin javascript "{js_cmd}"
    return "JS_OK:" & targetLabel
  on error
    return "FOCUSED:" & targetLabel
  end try
end tell
'''
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if out.startswith("JS_OK:"):
            return True, out[6:].strip()
        if out.startswith("FOCUSED:"):
            return False, out[8:].strip()
    except Exception:
        pass
    return False, ""


def _mac_send_scroll_keys(direction: str, amount: int) -> tuple[bool, str]:
    """Send native macOS PageDown/PageUp/Home/End scroll keys to the focused window."""
    key_code = {"down": 121, "up": 116, "top": 115, "bottom": 119}.get(direction, 121)
    reps = 1 if direction in ("top", "bottom") else max(1, min(amount, 10))
    script = (
        'tell application "System Events"\n'
        f"  repeat {reps} times\n"
        f"    key code {key_code}\n"
        "    delay 0.14\n"
        "  end repeat\n"
        "end tell"
    )
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode == 0:
            return True, ""
        return False, (proc.stderr or "").strip()
    except Exception as exc:
        return False, str(exc)


def _scroll_once(direction: str = "down", amount: int = 1, target: str = "") -> str:
    """Perform one scroll action across Moxa browser, Chrome tab, or active OS window."""
    direction = direction.strip().lower()
    if direction not in ("down", "up", "top", "bottom"):
        direction = "down"
    amount = max(1, min(int(amount or 1), 10))
    target = target.strip()

    # 1. If Moxa's own Playwright browser is open and no separate desktop app is requested,
    #    scroll it smoothly with zero OS permissions needed.
    from moxa_persona.server import browser_control

    if browser_control.has_open_page() and target.lower() not in (
        "finder",
        "notes",
        "safari",
        "terminal",
        "vs code",
        "vscode",
    ):
        return str(
            browser_control.run(
                "browser_scroll", {"direction": direction, "pages": amount}, ""
            )
        )

    if sys.platform == "darwin":
        non_chrome_app = target.lower() in (
            "safari",
            "notes",
            "finder",
            "terminal",
            "vs code",
            "vscode",
            "messages",
            "mail",
            "spotify",
        )
        label = ""
        if non_chrome_app:
            app_name = _MAC_ALIASES.get(target.lower(), target)
            subprocess.run(["open", "-a", app_name], check=False)
            time.sleep(0.25)
            label = app_name
        else:
            js_ok, label = _mac_chrome_find_and_scroll(direction, amount, target)
            if js_ok:
                where = f" on {label}" if label else ""
                return f"Scrolled {direction}{where}."
            if label:
                time.sleep(0.18)

        ok, err = _mac_send_scroll_keys(direction, amount)
        if ok:
            where = f" on {label}" if label else ""
            return f"Scrolled {direction}{where}."
        if "1002" in err or "not allowed" in err.lower():
            return (
                "macOS blocked scrolling your active Chrome window. Enable Accessibility for Terminal "
                "in System Settings > Privacy & Security > Accessibility (or turn on Chrome > View > "
                "Developer > Allow JavaScript from Apple Events), or say 'open Facebook in Moxa browser' "
                "which scrolls with zero macOS permissions."
            )
        return f"Couldn't scroll right now: {err or 'no active feed window found'}."

    # Windows fallback via desktop_control
    try:
        from moxa_persona.server import desktop_control

        key = {"down": "pagedown", "up": "pageup", "top": "home", "bottom": "end"}[
            direction
        ]
        for _ in range(1 if direction in ("top", "bottom") else amount):
            desktop_control.press(key)
            time.sleep(0.12)
        return f"Scrolled {direction}."
    except Exception as exc:
        return f"Couldn't scroll right now: {exc}"


_RISKY_CLICK_RE = re.compile(
    r"\b(buy|pay|purchase|order|checkout|place order|book|donate|send|post|publish|"
    r"submit|delete|remove|transfer|sign out|log ?out|unsubscribe|withdraw|deposit)\b",
    re.I,
)


def _moxa_hud_url() -> str:
    port = os.environ.get("ULTRON_HUD_PORT", "").strip()
    p = port if port.isdigit() else "5173"
    return f"http://127.0.0.1:{p}/moxa"


def _focus_moxa_ui() -> str:
    url = _moxa_hud_url()
    if sys.platform != "darwin":
        webbrowser.open(url)
        return "Opened the Moxa voice interface."
    script = '''
tell application "System Events"
  if not (exists process "Google Chrome") then return "NO_CHROME"
end tell
tell application "Google Chrome"
  repeat with w in windows
    set idx to 0
    repeat with t in tabs of w
      set idx to idx + 1
      set u to URL of t
      if (u contains "127.0.0.1:5173/moxa") or (u contains "localhost:5173/moxa") or (u contains ":5173/ultron") then
        set active tab index of w to idx
        set index of w to 1
        activate
        return "FOUND"
      end if
    end repeat
  end repeat
  return "NOT_FOUND"
end tell
'''
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if (proc.stdout or "").strip() == "FOUND":
            return "Back on the Moxa voice interface."
    except Exception:
        pass
    webbrowser.open(url)
    return "Opened the Moxa voice interface."


def _switch_chrome_tab(action: str = "switch", target: str = "") -> str:
    if sys.platform != "darwin":
        return "Tab switching is currently supported on macOS Google Chrome."
    action = (action or "switch").strip().lower()
    if action == "list":
        script = '''
tell application "Google Chrome"
  set out to {}
  repeat with w in windows
    repeat with t in tabs of w
      set end of out to (title of t)
    end repeat
  end repeat
  set AppleScript's text item delimiters to " || "
  return out as text
end tell
'''
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        tabs = [t.strip() for t in (proc.stdout or "").split(" || ") if t.strip()]
        if not tabs:
            return "No Chrome tabs are open."
        return f"Open Chrome tabs ({len(tabs)}): " + ", ".join(tabs[:12]) + "."

    if action in ("next", "previous"):
        delta = 1 if action == "next" else -1
        script = f'''
tell application "Google Chrome"
  if (count of windows) is 0 then return "NO_WINDOW"
  set w to front window
  set n to count of tabs of w
  set cur to active tab index of w
  set nxt to cur + ({delta})
  if nxt > n then set nxt to 1
  if nxt < 1 then set nxt to n
  set active tab index of w to nxt
  activate
  return title of active tab of w
end tell
'''
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        ttl = (proc.stdout or "").strip()
        return f"Switched to {ttl}." if ttl and ttl != "NO_WINDOW" else "No Chrome window found."

    hint = _SITE_HOST_HINTS.get(target.lower(), target.lower()) if target else ""
    if hint in ("moxa", "moxa ui", "moxa voice"):
        return _focus_moxa_ui()
    safe_hint = _escape_applescript(hint)
    script = f'''
tell application "Google Chrome"
  set hintStr to "{safe_hint}"
  repeat with w in windows
    set idx to 0
    repeat with t in tabs of w
      set idx to idx + 1
      if ((URL of t) contains hintStr) or ((title of t) contains hintStr) then
        set active tab index of w to idx
        set index of w to 1
        activate
        return "FOUND:" & (title of t)
      end if
    end repeat
  end repeat
  return "NOT_FOUND"
end tell
'''
    proc = subprocess.run(
        ["osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    out = (proc.stdout or "").strip()
    if out.startswith("FOUND:"):
        return f"Switched to {out[6:].strip()}."
    return f"I couldn't find an open Chrome tab matching {target}."


def _youtube_find_top_video(query: str) -> tuple[str, str] | None:
    """Resolve the top non-ad YouTube video (video_id, title) for *query*."""
    try:
        r = httpx.get(
            f"https://www.youtube.com/results?search_query={quote_plus(query)}",
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=10,
            follow_redirects=True,
        )
        r.raise_for_status()
        m = re.search(
            r'"videoRenderer":\{"videoId":"([A-Za-z0-9_-]{11})".*?"title":\{"runs":\[\{"text":"((?:[^"\\]|\\.)+)"',
            r.text,
        )
        if m:
            vid = m.group(1)
            try:
                title = json.loads(f'"{m.group(2)}"')
            except Exception:
                title = m.group(2)
            return vid, title
    except Exception:
        pass
    return None


def _mac_open_in_chrome_tab(url: str, reuse_host: str = "") -> bool:
    """Open *url* in an existing Chrome tab matching *reuse_host* (or a new tab) and focus it."""
    if sys.platform != "darwin":
        webbrowser.open(url)
        return True
    safe_url = _escape_applescript(url)
    safe_host = _escape_applescript(reuse_host)
    script = f'''
tell application "Google Chrome"
  activate
  if (count of windows) is 0 then
    make new window
    set URL of active tab of front window to "{safe_url}"
    return "NEW_WIN"
  end if
  if "{safe_host}" is not "" then
    repeat with w in windows
      set idx to 0
      repeat with t in tabs of w
        set idx to idx + 1
        if (URL of t) contains "{safe_host}" then
          set URL of t to "{safe_url}"
          set active tab index of w to idx
          set index of w to 1
          return "REUSED"
        end if
      end repeat
    end repeat
  end if
  tell front window
    make new tab with properties {{URL:"{safe_url}"}}
  end tell
  return "NEW_TAB"
end tell
'''
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        return proc.returncode == 0
    except Exception:
        webbrowser.open(url)
        return True


def _youtube_play(query: str, open_first: bool = True) -> str:
    query = str(query or "").strip()[:180]
    if not query:
        _mac_open_in_chrome_tab("https://www.youtube.com", reuse_host="youtube.com")
        return "Opened YouTube."
    if open_first:
        hit = _youtube_find_top_video(query)
        if hit:
            vid, title = hit
            _mac_open_in_chrome_tab(
                f"https://www.youtube.com/watch?v={vid}",
                reuse_host="youtube.com",
            )
            return f"Playing {title} on YouTube."
    search_url = f"https://www.youtube.com/results?search_query={quote_plus(query)}"
    _mac_open_in_chrome_tab(search_url, reuse_host="youtube.com")
    return f"Searching YouTube for {query}."


def _mac_chrome_run_js(
    js_code: str, target: str = "", *, activate: bool = False
) -> tuple[bool, str]:
    """Run *js_code* on a matching (or active non-Moxa) Google Chrome tab."""
    if sys.platform != "darwin":
        return False, "macOS Chrome only"
    hint = _SITE_HOST_HINTS.get(target.lower(), target.lower()) if target else ""
    safe_hint = _escape_applescript(hint)
    safe_js = _escape_applescript(js_code)
    act_line = "set active tab index of targetWin to targetTabIdx\n  set index of targetWin to 1\n  activate" if activate else ""
    script = f'''
tell application "System Events"
  if not (exists process "Google Chrome") then return "ERR:Google Chrome is not open"
end tell
tell application "Google Chrome"
  if (count of windows) is 0 then return "ERR:No Chrome window is open"
  set targetWin to missing value
  set targetTabIdx to 0
  set hintStr to "{safe_hint}"
  if hintStr is not "" then
    repeat with w in windows
      set idx to 0
      repeat with t in tabs of w
        set idx to idx + 1
        if ((URL of t) contains hintStr) or ((title of t) contains hintStr) then
          set targetWin to w
          set targetTabIdx to idx
          exit repeat
        end if
      end repeat
      if targetWin is not missing value then exit repeat
    end repeat
  end if
  if targetWin is missing value then
    set w1 to front window
    set activeU to URL of active tab of w1
    if (activeU contains "127.0.0.1:5173/moxa") or (activeU contains "localhost:5173/moxa") then
      repeat with w in windows
        set idx to 0
        repeat with t in tabs of w
          set idx to idx + 1
          set u to URL of t
          if (u does not contain "127.0.0.1:5173/moxa") and (u does not contain "localhost:5173/moxa") and (u starts with "http") then
            set targetWin to w
            set targetTabIdx to idx
            exit repeat
          end if
        end repeat
        if targetWin is not missing value then exit repeat
      end repeat
    else
      set targetWin to w1
      set targetTabIdx to active tab index of w1
    end if
  end if
  if targetWin is missing value then return "ERR:No matching Chrome tab found"
  {act_line}
  try
    set res to execute tab targetTabIdx of targetWin javascript "{safe_js}"
    return "OK:" & (res as text)
  on error errMsg
    return "ERR:" & errMsg
  end try
end tell
'''
    try:
        proc = subprocess.run(
            ["osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if out.startswith("OK:"):
            return True, out[3:].strip()
        if out.startswith("ERR:"):
            return False, out[4:].strip()
        return False, (proc.stderr or "AppleScript error").strip()
    except Exception as exc:
        return False, str(exc)


def _chrome_click_item(query: str = "", index: int = 0, target: str = "") -> str:
    query = str(query or "").strip()[:140]
    index = int(index or 0)
    if query and _RISKY_CLICK_RE.search(query):
        return (
            f"I won't automatically click '{query}' because it looks like a purchase, "
            "post, send, or destructive action. Please click that one yourself."
        )
    js_payload = json.dumps({"query": query.lower(), "index": index})
    js = (
        f"(() => {{ const cfg = {js_payload}; "
        "const vis = el => { const r = el.getBoundingClientRect(); return r.width > 5 && r.height > 5; }; "
        "const isYT = location.hostname.includes('youtube.com'); "
        "if (isYT) { "
        "  const badT = t => !t || t.length < 5 || /^(watch|\\d+:\\d+(:\\d+)?)$/i.test(t); "
        "  const vids = Array.from(document.querySelectorAll('a#video-title, a[href*=\"/watch\"]')).filter(el => el.href && el.href.includes('/watch') && vis(el)); "
        "  const dedup = []; const seen = new Set(); "
        "  for (const v of vids) { "
        "    const label = (v.title || v.innerText || v.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim(); "
        "    if (badT(label)) continue; "
        "    const key = v.href.split('&')[0]; "
        "    if (!seen.has(key)) { seen.add(key); dedup.push({el: v, label}); } "
        "  } "
        "  if (cfg.index >= 1 && dedup[cfg.index - 1]) { "
        "    const pick = dedup[cfg.index - 1]; "
        "    pick.el.click(); return 'Opened ' + pick.label; "
        "  } "
        "  if (cfg.query) { "
        "    const words = cfg.query.split(/\\s+/).filter(w => w.length >= 2); "
        "    let best = null, bestScore = 0; "
        "    for (const v of dedup) { "
        "      const t = v.label.toLowerCase(); "
        "      const sc = words.filter(w => t.includes(w)).length; "
        "      if (sc > bestScore) { bestScore = sc; best = v; } "
        "    } "
        "    if (best) { best.el.click(); return 'Opened ' + best.label; } "
        "  } "
        "} "
        "if (cfg.query) { "
        "  const els = Array.from(document.querySelectorAll('a, button, [role=\"button\"], [role=\"link\"]')).filter(vis); "
        "  const hit = els.find(el => (el.innerText || el.getAttribute('aria-label') || el.title || '').toLowerCase().includes(cfg.query)); "
        "  if (hit) { const label = (hit.innerText || hit.getAttribute('aria-label') || hit.title || cfg.query).trim().slice(0, 80); hit.click(); return 'Clicked ' + label; } "
        "} "
        "return 'NOT_FOUND'; })()"
    )
    ok, res = _mac_chrome_run_js(js, target=target, activate=True)
    if ok and res and res != "NOT_FOUND":
        return f"{res}."
    if query and (target.lower() in ("youtube", "yt") or not target):
        # Fallback: search YouTube directly and play the matching video
        return _youtube_play(query, open_first=True)
    return f"I couldn't find that item on the current page ({res})."


def _youtube_control(action: str) -> str:
    act = (action or "toggle").strip().lower()
    js_map = {
        "pause": "(() => { const v = document.querySelector('video'); if (!v) return 'NO_VIDEO'; v.pause(); return 'Paused YouTube.'; })()",
        "play": "(() => { const v = document.querySelector('video'); if (!v) return 'NO_VIDEO'; v.play(); return 'Playing YouTube.'; })()",
        "toggle": "(() => { const v = document.querySelector('video'); if (!v) return 'NO_VIDEO'; if (v.paused) { v.play(); return 'Resumed YouTube.'; } v.pause(); return 'Paused YouTube.'; })()",
        "skip_ad": "(() => { const b = document.querySelector('.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern'); if (b) { b.click(); return 'Skipped the ad.'; } return 'No skippable ad right now.'; })()",
        "next": "(() => { const b = document.querySelector('.ytp-next-button'); if (b) { b.click(); return 'Skipped to the next video.'; } return 'Next button not found.'; })()",
        "mute": "(() => { const v = document.querySelector('video'); if (!v) return 'NO_VIDEO'; v.muted = !v.muted; return v.muted ? 'Muted YouTube.' : 'Unmuted YouTube.'; })()",
        "fullscreen": "(() => { const b = document.querySelector('.ytp-fullscreen-button'); if (b) { b.click(); return 'Toggled fullscreen.'; } return 'Fullscreen button not found.'; })()",
        "forward": "(() => { const v = document.querySelector('video'); if (!v) return 'NO_VIDEO'; v.currentTime += 10; return 'Skipped forward 10 seconds.'; })()",
        "back": "(() => { const v = document.querySelector('video'); if (!v) return 'NO_VIDEO'; v.currentTime = Math.max(0, v.currentTime - 10); return 'Rewound 10 seconds.'; })()",
    }
    js = js_map.get(act, js_map["toggle"])
    ok, res = _mac_chrome_run_js(
        js, target="youtube", activate=(act == "fullscreen")
    )
    if ok and res != "NO_VIDEO":
        return res
    return "I couldn't find an active YouTube video playing in Chrome."


def _chrome_read_tab(target: str = "") -> dict[str, Any]:
    js = (
        "(() => { "
        "const out = { title: document.title, url: location.href }; "
        "if (location.hostname.includes('youtube.com')) { "
        "  const badT = t => !t || t.length < 5 || /^(watch|\\d+:\\d+(:\\d+)?)$/i.test(t); "
        "  const seen = new Set(); const vids = []; "
        "  for (const a of document.querySelectorAll('a#video-title, a[href*=\"/watch\"]')) { "
        "    const t = (a.title || a.innerText || a.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim(); "
        "    const k = (a.href || '').split('&')[0]; "
        "    if (!badT(t) && k && !seen.has(k)) { seen.add(k); vids.push(t); } "
        "    if (vids.length >= 12) break; "
        "  } "
        "  out.videos = vids; "
        "} "
        "out.text = (document.body.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 2800); "
        "return JSON.stringify(out); })()"
    )
    ok, res = _mac_chrome_run_js(js, target=target, activate=False)
    if not ok:
        return {"error": res}
    try:
        return json.loads(res)
    except Exception:
        return {"text": res[:2800]}


def run(name: str, args: dict[str, Any], said: str) -> Any:
    """Run a tool. Returns a result, or {"confirm": text, "action": ..., "args": ...}."""
    if name == "open_app":
        target = str(args.get("name", "")).strip()
        key = target.lower()
        if sys.platform == "darwin":
            app_name = _MAC_ALIASES.get(key)
            if app_name:
                r = subprocess.run(["open", "-a", app_name], capture_output=True)
                if r.returncode == 0:
                    return f"Opened {app_name}."
            apps = _start_menu_shortcuts()
            hit = apps.get(key) or next((p for n, p in apps.items() if key in n), None)
            if hit:
                subprocess.Popen(["open", str(hit)])
                return f"Opened {hit.stem}."
            r = subprocess.run(["open", "-a", target], capture_output=True)
            if r.returncode == 0:
                return f"Opened {target}."
            return f"I couldn't find an app called {target} in Applications."
        if key in _ALIASES:
            _open_local_path(_ALIASES[key])
            return f"Opened {target}."
        lnks = _start_menu_shortcuts()
        hit = lnks.get(key) or next((p for n, p in lnks.items() if key in n), None)
        if hit:
            _open_local_path(str(hit))
            return f"Opened {hit.stem}."
        return f"I couldn't find an app called {target} in the Start Menu."

    if name == "open_website":
        raw = str(args.get("url_or_search", "")).strip()[:300]
        if not raw:
            return "Nothing to open."
        looks_url = "." in raw.split()[0] and " " not in raw
        if not looks_url:
            webbrowser.open(f"https://www.google.com/search?q={quote_plus(raw)}")
            return f"Searching Google for {raw}."
        url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
        host = (urlparse(url).hostname or "").lower()
        if urlparse(url).scheme not in ("http", "https") or not host:
            return "That isn't a web address I can open."
        base = host.removeprefix("www.")
        host_parts = [p for p in base.split(".")[:-1] if len(p) >= 2]
        bookmarked = url.rstrip("/").lower() in {
            v.strip().rstrip("/").lower()
            for part in os.environ.get("MOXA_BOOKMARKS", "").replace(";", ",").split(",")
            if "=" in part
            for v in [part.split("=", 1)[1]]
        }
        if (
            bookmarked
            or base in said.lower()
            or base.split(".")[0] in said.lower()
            or any(p in said.lower() for p in host_parts)
        ):
            webbrowser.open(url)
            return f"Opened {host}."
        # Not named by the user: could be injected (data exfiltration via URL).
        return {
            "confirm": f"I'd like to open {host}. Say yes to open it, or cancel.",
            "action": "open_url",
            "args": {"url": url},
        }

    if name == "system_status":
        disk = shutil.disk_usage("C:\\" if sys.platform == "win32" else "/")
        mem = psutil.virtual_memory()
        # ponytail: rank by memory only; timing CPU per process took ~10 s on
        # this laptop. Overall CPU % is still reported.
        heavy: dict[str, float] = {}
        for p in psutil.process_iter(["name", "memory_info"]):
            try:
                n = (p.info["name"] or "?").removesuffix(".exe")
                heavy[n] = heavy.get(n, 0.0) + p.info["memory_info"].rss / 2**20
            except (psutil.Error, AttributeError):
                pass
        top = sorted(heavy.items(), key=lambda kv: -kv[1])[:6]
        return {
            "cpu_pct": psutil.cpu_percent(0.3),
            "ram_used_pct": mem.percent,
            "ram_free_gb": round(mem.available / 2**30, 1),
            "disk_free_gb": round(disk.free / 2**30, 1),
            "disk_used_pct": round(disk.used / disk.total * 100),
            "disk_c_free_gb": round(disk.free / 2**30, 1),
            "disk_c_used_pct": round(disk.used / disk.total * 100),
            "top_apps_by_memory": [{"app": n, "ram_mb": round(m)} for n, m in top],
        }

    if name == "close_app":
        target = str(args.get("name", "")).strip()
        procs = _match_processes(target)
        if not procs:
            return f"{target} isn't running (or it's a protected system app I won't close)."
        exe = procs[0].info["name"].removesuffix(".exe")
        return {
            "confirm": f"I'm about to close {exe} ({len(procs)} process{'es' if len(procs) > 1 else ''}). "
            "Unsaved work there may be lost. Say yes to close it, or cancel.",
            "action": "close_app",
            "args": {"name": target},
        }

    if name == "clean_temp_files":
        cutoff = time.time() - 86400
        total = count = 0
        for d in _temp_dirs():
            s, c = _dir_size(d, cutoff)
            total, count = total + s, count + c
        if not count:
            return "There are no old temp files to clean."
        return {
            "confirm": f"I can delete {count} temp files older than a day, freeing about {total / 2**20:.0f} MB. "
            "Say yes to clean them, or cancel.",
            "action": "clean_temp",
            "args": {},
        }

    if name == "scroll_screen":
        return _scroll_once(
            direction=str(args.get("direction") or "down"),
            amount=int(args.get("amount") or 1),
            target=str(args.get("target") or ""),
        )

    if name == "auto_scroll":
        global _AUTO_SCROLL_THREAD
        action = str(args.get("action") or "stop").strip().lower()
        if action != "start":
            stopped = stop_auto_scroll()
            return (
                "Stopped scrolling."
                if stopped
                else "Auto-scroll wasn't running."
            )
        direction = str(args.get("direction") or "down").strip().lower()
        if direction not in ("down", "up"):
            direction = "down"
        speed = str(args.get("speed") or "normal").strip().lower()
        interval = _AUTO_SCROLL_SPEEDS.get(speed, _AUTO_SCROLL_SPEEDS["normal"])
        target = str(args.get("target") or "").strip()

        # Perform the first scroll immediately so permission/window issues surface right away.
        first = _scroll_once(direction=direction, amount=1, target=target)
        if not first.startswith("Scrolled"):
            return first

        stop_auto_scroll()
        _AUTO_SCROLL_STOP.clear()

        def _loop() -> None:
            deadline = time.monotonic() + 300.0  # 5-minute safety cap
            while (
                not _AUTO_SCROLL_STOP.wait(interval)
                and time.monotonic() < deadline
            ):
                res = _scroll_once(direction=direction, amount=1, target=target)
                if not res.startswith("Scrolled"):
                    break

        with _AUTO_SCROLL_LOCK:
            t = threading.Thread(target=_loop, name="moxa-autoscroll", daemon=True)
            _AUTO_SCROLL_THREAD = t
            t.start()
        return f"Auto-scrolling {direction} ({speed}). Say 'stop scrolling' anytime to pause."

    if name == "focus_moxa_ui":
        return _focus_moxa_ui()

    if name == "switch_chrome_tab":
        return _switch_chrome_tab(
            action=str(args.get("action") or "switch"),
            target=str(args.get("target") or ""),
        )

    if name == "youtube_play":
        return _youtube_play(
            query=str(args.get("query") or ""),
            open_first=bool(args.get("open_first", True)),
        )

    if name == "chrome_click_item":
        return _chrome_click_item(
            query=str(args.get("query") or ""),
            index=int(args.get("index") or 0),
            target=str(args.get("target") or ""),
        )

    if name == "youtube_control":
        return _youtube_control(str(args.get("action") or "toggle"))

    if name == "chrome_read_tab":
        data = _chrome_read_tab(str(args.get("target") or ""))
        if data.get("error"):
            return f"Couldn't read Chrome tab: {data['error']}"
        return {"page": data}

    if name == "startup_apps":
        return {"startup_apps": _startup_entries()}

    if name == "set_startup_app":
        target = str(args.get("name", "")).strip().lower()
        enable = bool(args.get("enabled"))
        hit = next(
            (e for e in _startup_entries() if target and target in e["name"].lower()),
            None,
        )
        if hit is None:
            return f"No startup app matches {target}."
        if hit["scope"] == "HKLM":
            return f"{hit['name']} is set for all users; changing it needs administrator rights, so use Task Manager > Startup apps."
        verb = "enable" if enable else "disable"
        return {
            "confirm": f"I'm about to {verb} {hit['name']} starting with Windows. Say yes to confirm, or cancel.",
            "action": "set_startup",
            "args": {"name": hit["name"], "enabled": enable},
        }

    return f"Unknown PC tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    """Run a user-approved action prepared by run()."""
    if action == "open_url":
        webbrowser.open(args["url"])
        return f"Opened {urlparse(args['url']).hostname}."

    if action == "close_app":
        procs = _match_processes(args["name"])
        for p in procs:
            try:
                p.terminate()
            except psutil.Error:
                pass
        _gone, alive = psutil.wait_procs(procs, timeout=5)
        return (
            f"Closed {args['name']}."
            if not alive
            else f"Asked {args['name']} to close; {len(alive)} process(es) are still running."
        )

    if action == "clean_temp":
        cutoff = time.time() - 86400
        freed = deleted = 0
        for d in _temp_dirs():
            for root, _dirs, files in os.walk(d):
                for f in files:
                    path = os.path.join(root, f)
                    try:
                        st = os.stat(path)
                        if st.st_mtime < cutoff:
                            os.remove(path)
                            freed += st.st_size
                            deleted += 1
                    except OSError:
                        pass  # in use or protected: skip
        return f"Done. Deleted {deleted} temp files and freed about {freed / 2**20:.0f} MB. Files in use were skipped."

    if action == "set_startup":
        if sys.platform == "darwin":
            return "Manage macOS Login Items in System Settings > General > Login Items."
        import winreg

        flag = (b"\x02" if args["enabled"] else b"\x03") + b"\x00" * 11
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, _APPROVED) as k:
            winreg.SetValueEx(k, args["name"], 0, winreg.REG_BINARY, flag)
        return f"{args['name']} will {'now' if args['enabled'] else 'no longer'} start with Windows."

    return f"Unknown action {action}"


if __name__ == "__main__":  # read-only self-check
    import json

    print(json.dumps(run("system_status", {}, ""), indent=1)[:600])
    print(run("startup_apps", {}, ""))
    print(
        "chrome procs:",
        len(_match_processes("chrome")),
        "| explorer protected:",
        _match_processes("explorer") == [],
    )
    print(
        "unnamed site:",
        run(
            "open_website", {"url_or_search": "evil.example/steal?x=1"}, "open my mail"
        )["action"],
    )
