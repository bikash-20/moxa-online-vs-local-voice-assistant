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
import logging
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

logger = logging.getLogger(__name__)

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
                "Manage open Google Chrome tabs: switch by site/title name, move to next/previous tab, "
                "list open tabs, or close the current tab, a named tab, or all matching tabs."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "'switch', 'next', 'previous', 'list', 'close', or 'close_all' (default 'switch')"
                        ),
                    },
                    "target": {
                        "type": "string",
                        "description": (
                            "Tab name or site keyword (e.g. 'whatsapp', 'youtube', 'facebook', 'linkedin'; "
                            "leave empty with action='close' to close the current active tab)"
                        ),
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
            "name": "chrome_new_tab",
            "description": (
                "Open a brand new tab in Google Chrome (optionally navigating to a specific website or URL)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "Optional website or URL to load in the new tab (leave empty for Chrome New Tab)",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "chrome_search",
            "description": (
                "Search Google in Google Chrome (default). Pass site='google' (or force_google=true) "
                "whenever the user asks to search Google, Chrome, or the web. Only searches inside "
                "another site (like YouTube or GitHub) if the user is actively viewing that site tab "
                "and did not ask for Google/Chrome."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "What to search for",
                    },
                    "site": {
                        "type": "string",
                        "description": "Optional explicit site ('google', 'youtube', 'github', 'linkedin', 'facebook', 'reddit', 'wikipedia')",
                    },
                    "new_tab": {
                        "type": "boolean",
                        "description": "True to open Google search in a new tab (or reuse an empty New Tab)",
                    },
                    "force_google": {
                        "type": "boolean",
                        "description": "True to always search Google in Chrome regardless of other open tabs",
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
                "Click or open a visible link, Google search result, social post, or YouTube video "
                "(by ordinal 1..10 like 'first link' / 'second result' / 'third video', or by title/link keywords) "
                "on the active Google Chrome tab."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Title keywords, domain, or button/link text to click",
                    },
                    "index": {
                        "type": "integer",
                        "description": "1-based link/result/video index (e.g. 1 for first, 2 for second)",
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional Chrome tab hint (e.g. 'youtube', 'facebook', 'google', 'linkedin')",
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
                "Control video playback across YouTube, Facebook, Instagram, LinkedIn, X/Twitter, "
                "and any other Chrome tab (even in the background): pause, play, resume, replay, "
                "toggle, skip_ad, next, mute, unmute, fullscreen, forward, back."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "description": (
                            "'pause', 'play', 'resume', 'replay', 'toggle', 'skip_ad', 'next', "
                            "'mute', 'unmute', 'fullscreen', 'forward', or 'back'"
                        ),
                    },
                    "target": {
                        "type": "string",
                        "description": "Optional site/tab hint (e.g. 'youtube', 'facebook', 'instagram', 'linkedin', or '' for auto-detect)",
                    },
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
            try:
                if root.exists():
                    for app in root.glob("*.app"):
                        found.setdefault(app.stem.lower(), app)
            except OSError:
                continue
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
    "linked in": "linkedin.com",
    "youtube": "youtube.com",
    "you tube": "youtube.com",
    "yt": "youtube.com",
    "twitter": "x.com",
    "x": "x.com",
    "reddit": "reddit.com",
    "github": "github.com",
    "git hub": "github.com",
    "gmail": "mail.google.com",
    "mail": "mail.google.com",
    "google": "google.com",
    "classroom": "classroom.google.com",
    "google classroom": "classroom.google.com",
    "chatgpt": "chatgpt.com",
    "chat gpt": "chatgpt.com",
    "gpt": "chatgpt.com",
    "whatsapp": "web.whatsapp.com",
    "deepseek": "deepseek.com",
    "wikipedia": "wikipedia.org",
    "netflix": "netflix.com",
    "amazon": "amazon.com",
    "news": "news",
}

_GENERIC_CHROME_TARGETS: set[str] = {
    "",
    "chrome",
    "google chrome",
    "browser",
    "tab",
    "this tab",
    "current tab",
    "active tab",
    "page",
    "this page",
    "current page",
    "screen",
    "window",
    "feed",
    "news feed",
    "newsfeed",
    "site",
    "website",
    "web",
    "reel",
    "reels",
    "post",
    "posts",
    "short",
    "shorts",
    "results",
    "search results",
}

_LAST_CHROME_TAB_URL: str = ""
_LAST_MEDIA_TAB_URL: str = ""


def _normalize_chrome_hint(target: str) -> str:
    low = re.sub(r"\s+", " ", (target or "").strip().lower())
    if low in _GENERIC_CHROME_TARGETS:
        return ""
    return _SITE_HOST_HINTS.get(low, low)


def _is_moxa_hud_url(url: str) -> bool:
    u = (url or "").lower()
    return ("127.0.0.1:" in u or "localhost:" in u) and ("/moxa" in u or "/ultron" in u)


def _remember_chrome_url(url: str) -> None:
    global _LAST_CHROME_TAB_URL
    u = (url or "").strip()
    if u.startswith(("http://", "https://")) and not _is_moxa_hud_url(u):
        _LAST_CHROME_TAB_URL = u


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


_MAC_CHROME_TARGET_JS_APPLESCRIPT = r'''
on run argv
  set hintStr to item 1 of argv
  set lastUrl to item 2 of argv
  set jsCode to item 3 of argv
  set doActivate to (item 4 of argv) is "1"

  tell application "System Events"
    if not (exists process "Google Chrome") then return "ERR:NO_CHROME"
  end tell
  tell application "Google Chrome"
    if (count of windows) is 0 then return "ERR:NO_WINDOW"
    set targetWin to missing value
    set targetTabIdx to 0
    set targetLabel to ""
    set targetUrl to ""

    -- 1. If a specific site/tab hint was given, prefer the active tab if it matches,
    --    then scan all non-internal tabs across all Chrome windows.
    if hintStr is not "" then
      set w1 to front window
      set aIdx to active tab index of w1
      set aTab to active tab of w1
      set aUrl to URL of aTab
      set aTitle to title of aTab
      if ((aUrl starts with "http") and (((aUrl contains hintStr) or (aTitle contains hintStr)))) then
        set targetWin to w1
        set targetTabIdx to aIdx
        set targetLabel to aTitle
        set targetUrl to aUrl
      end if
      if targetWin is missing value then
        repeat with w in windows
          set idx to 0
          repeat with t in tabs of w
            set idx to idx + 1
            set u to URL of t
            set ttl to title of t
            if (u starts with "http") and ((u contains hintStr) or (ttl contains hintStr)) then
              set targetWin to w
              set targetTabIdx to idx
              set targetLabel to ttl
              set targetUrl to u
              exit repeat
            end if
          end repeat
          if targetWin is not missing value then exit repeat
        end repeat
      end if
      if targetWin is missing value then return "ERR:NOT_OPEN:" & hintStr
    else
      -- 2. No specific site hint: use the active tab unless it's Moxa HUD.
      set w1 to front window
      set aIdx to active tab index of w1
      set aTab to active tab of w1
      set activeU to URL of aTab
      set activeT to title of aTab
      if (activeU starts with "chrome://") or (activeU starts with "devtools://") or (activeU starts with "chrome-extension://") then
        return "ERR:CHROME_INTERNAL:" & activeT
      end if
      if (activeU contains "127.0.0.1:5173/moxa") or (activeU contains "localhost:5173/moxa") or (activeU contains ":5173/ultron") then
        -- 2a. Prefer the most recently controlled non-Moxa Chrome tab if still open
        --     (prefix match handles Google Search & social URL query redirects).
        if lastUrl is not "" then
          repeat with w in windows
            set idx to 0
            repeat with t in tabs of w
              set idx to idx + 1
              set u to URL of t
              if (u is lastUrl) or (u starts with lastUrl) then
                set targetWin to w
                set targetTabIdx to idx
                set targetLabel to title of t
                set targetUrl to u
                exit repeat
              end if
            end repeat
            if targetWin is not missing value then exit repeat
          end repeat
        end if
        -- 2b. Otherwise prefer the rightmost (most recently opened) non-Moxa HTTP tab in front window.
        if targetWin is missing value then
          set tabCount to count of tabs of w1
          repeat with cand from tabCount to 1 by -1
            set t to tab cand of w1
            set u to URL of t
            if (u starts with "http") and not ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
              set targetWin to w1
              set targetTabIdx to cand
              set targetLabel to title of t
              set targetUrl to u
              exit repeat
            end if
          end repeat
        end if
        -- 2c. Final fallback: any open non-Moxa HTTP tab in any window.
        if targetWin is missing value then
          repeat with w in windows
            set idx to 0
            repeat with t in tabs of w
              set idx to idx + 1
              set u to URL of t
              if (u starts with "http") and not ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
                set targetWin to w
                set targetTabIdx to idx
                set targetLabel to title of t
                set targetUrl to u
                exit repeat
              end if
            end repeat
            if targetWin is not missing value then exit repeat
          end repeat
        end if
      else
        set targetWin to w1
        set targetTabIdx to aIdx
        set targetLabel to activeT
        set targetUrl to activeU
      end if
    end if

    if targetWin is missing value then return "ERR:NO_FEED_TAB"
    if doActivate then
      set active tab index of targetWin to targetTabIdx
      set index of targetWin to 1
      activate
    end if
    try
      set res to execute tab targetTabIdx of targetWin javascript jsCode
      return "OK:" & targetUrl & "|||" & targetLabel & "|||" & (res as text)
    on error errMsg
      return "FOCUSED:" & targetUrl & "|||" & targetLabel & "|||" & errMsg
    end try
  end tell
end run
'''


def _mac_chrome_exec_js(
    js_code: str, target: str = "", *, activate: bool = False
) -> tuple[str, str, str, str]:
    """Execute *js_code* in a targeted or active non-Moxa Chrome tab.

    Returns ``(status, tab_url, tab_title, result_or_err)`` where ``status`` is
    one of ``"OK"``, ``"FOCUSED"``, ``"ERR"``.
    """
    if sys.platform != "darwin":
        return "ERR", "", "", "macOS Chrome only"
    hint = _normalize_chrome_hint(target)
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-",
                hint,
                _LAST_CHROME_TAB_URL,
                js_code,
                "1" if activate else "0",
            ],
            input=_MAC_CHROME_TARGET_JS_APPLESCRIPT,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if out.startswith("OK:"):
            parts = out[3:].split("|||", 2)
            url = parts[0] if len(parts) > 0 else ""
            title = parts[1] if len(parts) > 1 else ""
            res = parts[2] if len(parts) > 2 else ""
            _remember_chrome_url(url)
            return "OK", url, title.strip(), res.strip()
        if out.startswith("FOCUSED:"):
            parts = out[8:].split("|||", 2)
            url = parts[0] if len(parts) > 0 else ""
            title = parts[1] if len(parts) > 1 else ""
            err = parts[2] if len(parts) > 2 else ""
            _remember_chrome_url(url)
            return "FOCUSED", url, title.strip(), err.strip()
        if out.startswith("ERR:"):
            return "ERR", "", "", out[4:].strip()
        return "ERR", "", "", (proc.stderr or "AppleScript error").strip()
    except Exception as exc:
        return "ERR", "", "", str(exc)


def _build_universal_scroll_js(direction: str, amount: int) -> str:
    """JS scroller supporting window, inner SPA containers (LinkedIn, Facebook, Instagram),
    dialogs/modals, and Reels/Shorts snap feeds.

    Uses ``behavior: 'instant'`` so Chrome never drops smooth-scroll animation frames
    right after tab activation or under CSS ``scroll-behavior: smooth`` + ``scroll-snap-type``.
    """
    cfg = json.dumps({"dir": direction, "amount": amount})
    return (
        f"(() => {{ const cfg = {cfg}; "
        "const dir = cfg.dir, amt = cfg.amount; "
        "const isReel = /\\/(reel|reels|shorts)\\b/i.test(location.pathname); "
        "const clickReelBtn = () => { "
        "  if (dir !== 'down' && dir !== 'up') return ''; "
        "  const re = dir === 'down' ? /^(next card|next reel|next video|next short)$/i : /^(previous card|prev card|previous reel|prev reel|previous video|previous short)$/i; "
        "  const btn = Array.from(document.querySelectorAll('button, [role=button]')).find(b => { "
        "    const r = b.getBoundingClientRect(); "
        "    return r.width >= 10 && r.height >= 10 && re.test((b.getAttribute('aria-label') || b.title || b.innerText || '').trim()); "
        "  }); "
        "  if (!btn) return ''; "
        "  for (let i = 0; i < amt; i++) btn.click(); "
        "  return 'REEL_BTN:' + (btn.getAttribute('aria-label') || 'ok'); "
        "}; "
        "const isScrollable = el => { "
        "  if (!el || el === document.body || el === document.documentElement) return false; "
        "  const st = getComputedStyle(el); "
        "  const oy = st.overflowY; "
        "  if (oy !== 'auto' && oy !== 'scroll' && oy !== 'overlay') return false; "
        "  const r = el.getBoundingClientRect(); "
        "  if (r.width < 180 || r.height < 180) return false; "
        "  if (r.bottom <= 0 || r.top >= window.innerHeight || r.right <= 0 || r.left >= window.innerWidth) return false; "
        "  return el.scrollHeight > el.clientHeight + 30; "
        "}; "
        "const cands = []; "
        "const cx = window.innerWidth / 2, cy = window.innerHeight / 2; "
        "for (const el of document.querySelectorAll('main, [role=main], [role=dialog], [role=feed], section, article, div')) { "
        "  if (!isScrollable(el)) continue; "
        "  const r = el.getBoundingClientRect(); "
        "  const vw = Math.max(0, Math.min(r.right, window.innerWidth) - Math.max(r.left, 0)); "
        "  const vh = Math.max(0, Math.min(r.bottom, window.innerHeight) - Math.max(r.top, 0)); "
        "  const visArea = vw * vh; "
        "  if (visArea < 40000) continue; "
        "  const canDown = el.scrollTop + el.clientHeight < el.scrollHeight - 4; "
        "  const canUp = el.scrollTop > 4; "
        "  const canMove = (dir === 'down' || dir === 'bottom') ? canDown : (dir === 'up' || dir === 'top') ? canUp : true; "
        "  const inDialog = el.closest('[role=dialog]') ? 1 : 0; "
        "  const coversCenter = (r.left <= cx && r.right >= cx && r.top <= cy && r.bottom >= cy) ? 1 : 0; "
        "  cands.push({ el, canMove, inDialog, score: (canMove ? 1e10 : 0) + inDialog * 1e9 + coversCenter * 1e8 + visArea + Math.min(el.scrollHeight, 60000) }); "
        "} "
        "cands.sort((a, b) => b.score - a.score); "
        "const se = document.scrollingElement || document.documentElement; "
        "const winScrollable = !!(se && se.scrollHeight > window.innerHeight + 30); "
        "const winCanMove = winScrollable && ((dir === 'down' || dir === 'bottom') ? (window.scrollY + window.innerHeight < se.scrollHeight - 4) : (window.scrollY > 4)); "
        "const doScrollEl = el => { "
        "  const step = isReel ? Math.max(Math.round(el.clientHeight), 600) : Math.max(420, Math.round(el.clientHeight * 0.82)); "
        "  const before = el.scrollTop; "
        "  let targetTop = before; "
        "  if (dir === 'top') targetTop = 0; "
        "  else if (dir === 'bottom') targetTop = el.scrollHeight; "
        "  else targetTop = Math.max(0, Math.min(el.scrollHeight, before + (dir === 'up' ? -1 : 1) * step * amt)); "
        "  el.scrollTo({ top: targetTop, behavior: 'instant' }); "
        "  const moved = Math.abs(el.scrollTop - before); "
        "  return moved > 2 ? ('MOVED_EL:' + el.tagName + ':' + Math.round(moved)) : ''; "
        "}; "
        "const doScrollWin = () => { "
        "  const step = isReel ? Math.max(window.innerHeight, 600) : Math.max(450, Math.round(window.innerHeight * 0.82)); "
        "  const before = window.scrollY; "
        "  let targetTop = before; "
        "  if (dir === 'top') targetTop = 0; "
        "  else if (dir === 'bottom') targetTop = se.scrollHeight; "
        "  else targetTop = Math.max(0, Math.min(se.scrollHeight, before + (dir === 'up' ? -1 : 1) * step * amt)); "
        "  window.scrollTo({ top: targetTop, behavior: 'instant' }); "
        "  const moved = Math.abs(window.scrollY - before); "
        "  return moved > 2 ? ('MOVED_WIN:' + Math.round(moved)) : ''; "
        "}; "
        "if (cands.length && cands[0].inDialog && cands[0].canMove) { "
        "  const m = doScrollEl(cands[0].el); if (m) return m; "
        "} "
        "if (isReel) { "
        "  for (const c of cands.slice(0, 3)) { if (c.canMove) { const m = doScrollEl(c.el); if (m) return m; } } "
        "  const rb = clickReelBtn(); if (rb) return rb; "
        "} "
        "if (!winScrollable && cands.length) { "
        "  for (const c of cands.slice(0, 4)) { if (c.canMove) { const m = doScrollEl(c.el); if (m) return m; } } "
        "  return 'AT_EDGE:' + dir; "
        "} "
        "if (winScrollable && winCanMove) { "
        "  const m = doScrollWin(); if (m) return m; "
        "} "
        "for (const c of cands.slice(0, 4)) { if (c.canMove) { const m = doScrollEl(c.el); if (m) return m; } } "
        "if (isReel) { const rb = clickReelBtn(); if (rb) return rb; } "
        "if (winScrollable) return 'AT_EDGE:' + dir; "
        "const centerEl = document.elementFromPoint(cx, cy) || document.body; "
        "if (centerEl) centerEl.dispatchEvent(new WheelEvent('wheel', { deltaY: (dir === 'up' ? -1 : 1) * 650 * amt, bubbles: true, cancelable: true })); "
        "return 'WHEEL'; })()"
    )


def _mac_chrome_find_and_scroll(
    direction: str, amount: int, target: str
) -> tuple[str, str]:
    """Focus the requested (or active non-Moxa) Chrome tab and scroll via universal JS.

    Returns ``(outcome, detail)`` where outcome is one of
    ``"JS_OK"``, ``"AT_EDGE"``, ``"NOT_OPEN"``, ``"CHROME_INTERNAL"``, ``"FOCUSED"``, ``"NONE"``.
    """
    js_cmd = _build_universal_scroll_js(direction, amount)
    status, _url, label, res = _mac_chrome_exec_js(js_cmd, target=target, activate=True)
    if status == "OK":
        if res.startswith("AT_EDGE:"):
            return "AT_EDGE", label
        return "JS_OK", label
    if status == "FOCUSED":
        return "FOCUSED", label
    if res.startswith("NOT_OPEN:"):
        return "NOT_OPEN", target or res[9:]
    if res.startswith("CHROME_INTERNAL:"):
        return "CHROME_INTERNAL", res[16:] or "New Tab"
    return "NONE", ""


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
            outcome, label = _mac_chrome_find_and_scroll(direction, amount, target)
            if outcome == "JS_OK":
                where = f" on {label}" if label else ""
                return f"Scrolled {direction}{where}."
            if outcome == "AT_EDGE":
                edge = "bottom" if direction in ("down", "bottom") else "top"
                where = f" of {label}" if label else ""
                return f"You're already at the {edge}{where}."
            if outcome == "NOT_OPEN":
                return (
                    f"{label} isn't open in Chrome right now. "
                    f"Say 'open {label}' first, or ask me to open {label} and scroll down."
                )
            if outcome == "CHROME_INTERNAL":
                return (
                    f"You're currently on Chrome's {label} page, which doesn't scroll. "
                    "Tell me what to search or which site to open."
                )
            if outcome == "FOCUSED" and label:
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
      if ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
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


_MAC_CLOSE_CHROME_TAB_APPLESCRIPT = r'''
on isMoxaTab(u)
  return ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron"))
end isMoxaTab

on run argv
  set hintStr to item 1 of argv
  set closeAll to (item 2 of argv) is "1"
  tell application "System Events"
    if not (exists process "Google Chrome") then return "NO_CHROME"
  end tell
  tell application "Google Chrome"
    if (count of windows) is 0 then return "NO_WINDOW"
    if hintStr is "" then
      set w1 to front window
      set aTab to active tab of w1
      set u to URL of aTab
      set ttl to title of aTab
      if my isMoxaTab(u) then return "PROTECTED_MOXA"
      close aTab
      return "CLOSED|||" & ttl
    end if
    if closeAll then
      set closedCount to 0
      repeat with w in (windows as list)
        set n to count of tabs of w
        repeat with idx from n to 1 by -1
          set t to tab idx of w
          set u to URL of t
          set ttl to title of t
          if not my isMoxaTab(u) then
            if (u contains hintStr) or (ttl contains hintStr) then
              close t
              set closedCount to closedCount + 1
            end if
          end if
        end repeat
      end repeat
      if closedCount > 0 then return "CLOSED_ALL|||" & closedCount
      return "NOT_FOUND"
    end if
    set w1 to front window
    set aTab to active tab of w1
    set au to URL of aTab
    set attl to title of aTab
    if (not my isMoxaTab(au)) and ((au contains hintStr) or (attl contains hintStr)) then
      close aTab
      return "CLOSED|||" & attl
    end if
    repeat with w in windows
      repeat with t in (tabs of w as list)
        set u to URL of t
        if (not my isMoxaTab(u)) and (u contains hintStr) then
          set ttl to title of t
          close t
          return "CLOSED|||" & ttl
        end if
      end repeat
    end repeat
    repeat with w in windows
      repeat with t in (tabs of w as list)
        set u to URL of t
        set ttl to title of t
        if (not my isMoxaTab(u)) and (ttl contains hintStr) then
          close t
          return "CLOSED|||" & ttl
        end if
      end repeat
    end repeat
    return "NOT_FOUND"
  end tell
end run
'''


_MAC_SWITCH_CHROME_TAB_APPLESCRIPT = r'''
on run argv
  set hintStr to item 1 of argv
  tell application "System Events"
    if not (exists process "Google Chrome") then return "NO_CHROME"
  end tell
  tell application "Google Chrome"
    if (count of windows) is 0 then return "NO_WINDOW"
    -- Pass 1: exact URL match (highest priority so e.g. "youtube" never matches a ChatGPT tab mentioning YouTube)
    repeat with w in windows
      set idx to 0
      repeat with t in tabs of w
        set idx to idx + 1
        set u to URL of t
        if not ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
          if u contains hintStr then
            set active tab index of w to idx
            set index of w to 1
            activate
            return "FOUND|||" & u & "|||" & (title of t)
          end if
        end if
      end repeat
    end repeat
    -- Pass 2: title match (case-insensitive in AppleScript)
    repeat with w in windows
      set idx to 0
      repeat with t in tabs of w
        set idx to idx + 1
        set u to URL of t
        set ttl to title of t
        if not ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
          if ttl contains hintStr then
            set active tab index of w to idx
            set index of w to 1
            activate
            return "FOUND|||" & u & "|||" & ttl
          end if
        end if
      end repeat
    end repeat
    return "NOT_FOUND"
  end tell
end run
'''


def _clean_tab_label(title: str) -> str:
    cleaned = re.sub(r"^\(\d+\)\s*", "", (title or "").strip())
    return cleaned or (title or "").strip()


def _clean_tab_target(target: str) -> str:
    t = re.sub(r"^\s*(?:the|my|that|this)\s+", "", (target or "").strip(), flags=re.I)
    t = re.sub(
        r"\s+(?:tab|page|website|site|feed|news\s*feed|reels?|window|again|now|please)\s*$",
        "",
        t,
        flags=re.I,
    )
    t = re.sub(r"\s+", " ", t).strip(" .,!?\"'")
    return t


def _switch_chrome_tab(action: str = "switch", target: str = "") -> str:
    if sys.platform != "darwin":
        return "Tab switching is currently supported on macOS Google Chrome."
    action = (action or "switch").strip().lower()
    if action == "list":
        script = '''
tell application "System Events"
  if not (exists process "Google Chrome") then return ""
end tell
tell application "Google Chrome"
  set out to {}
  repeat with w in windows
    set aIdx to active tab index of w
    set idx to 0
    repeat with t in tabs of w
      set idx to idx + 1
      set u to URL of t
      set ttl to title of t
      if not ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
        if idx is aIdx then
          set end of out to (ttl & " (active)")
        else
          set end of out to ttl
        end if
      end if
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
        tabs = [_clean_tab_label(t) for t in (proc.stdout or "").split(" || ") if t.strip()]
        if not tabs:
            return "No other Chrome tabs are open right now."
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
  set t to active tab of w
  return (URL of t) & "|||" & (title of t)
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
        if not out or out == "NO_WINDOW":
            return "No Chrome window found."
        if "|||" in out:
            u, ttl = out.split("|||", 1)
            _remember_chrome_url(u)
            return f"Switched to {_clean_tab_label(ttl)}."
        return f"Switched to {_clean_tab_label(out)}."

    if action in ("close", "close_all"):
        cleaned_target = _clean_tab_target(target)
        low_target = cleaned_target.lower()
        if low_target in ("moxa", "moksha", "moxa ui", "moxa voice", "moxa voice ui"):
            return (
                "I won't close the Moxa voice tab while we're talking. "
                "Close it manually if you want to exit."
            )
        if low_target in ("", "this", "current", "active", "tab", "the", "it"):
            hint = ""
        else:
            hint = _SITE_HOST_HINTS.get(low_target, low_target)
        close_all_flag = "1" if action == "close_all" else "0"
        proc = subprocess.run(
            ["osascript", "-", hint, close_all_flag],
            input=_MAC_CLOSE_CHROME_TAB_APPLESCRIPT,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if out == "NO_CHROME":
            return "Google Chrome isn't running."
        if out == "NO_WINDOW":
            return "No Chrome window is open."
        if out == "PROTECTED_MOXA":
            return (
                "You're currently on the Moxa voice tab, so I won't close it. "
                "Say which tab to close, like 'close WhatsApp' or 'close YouTube'."
            )
        if out.startswith("CLOSED|||"):
            ttl = _clean_tab_label(out.split("|||", 1)[1])
            return f"Closed {ttl or cleaned_target or 'the current tab'}."
        if out.startswith("CLOSED_ALL|||"):
            cnt = out.split("|||", 1)[1].strip()
            label = cleaned_target or "matching"
            return f"Closed {cnt} {label} tab{'s' if cnt != '1' else ''}."
        if cleaned_target:
            return f"I couldn't find an open Chrome tab matching {cleaned_target}."
        return "Couldn't close the active Chrome tab."

    cleaned_target = _clean_tab_target(target)
    low_target = cleaned_target.lower()
    if low_target in ("moxa", "moksha", "moxa ui", "moxa voice", "moxa voice ui", "moxa interface"):
        return _focus_moxa_ui()
    if not low_target:
        return "Tell me which tab you want to switch to."

    hint = _SITE_HOST_HINTS.get(low_target, low_target)
    proc = subprocess.run(
        ["osascript", "-", hint],
        input=_MAC_SWITCH_CHROME_TAB_APPLESCRIPT,
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    out = (proc.stdout or "").strip()
    if out.startswith("FOUND|||"):
        parts = out.split("|||", 2)
        found_u = parts[1].strip() if len(parts) > 1 else ""
        found_t = parts[2].strip() if len(parts) > 2 else cleaned_target
        _remember_chrome_url(found_u)
        return f"Switched to {_clean_tab_label(found_t)}."
    # If the user asked to switch to a known site (e.g. YouTube/Facebook/Instagram) and no tab
    # is open for it yet, open it directly in Chrome so the command always succeeds cleanly.
    if "." in hint and low_target in _SITE_HOST_HINTS:
        target_url = f"https://www.{hint}" if hint.count(".") == 1 else f"https://{hint}"
        _mac_open_in_chrome_tab(
            target_url,
            reuse_host=hint,
            keep_existing_path=True,
            reuse_newtab=True,
        )
        return f"Opened {cleaned_target} in Chrome."
    return f"I couldn't find an open Chrome tab matching {cleaned_target}."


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


_MAC_OPEN_CHROME_TAB_APPLESCRIPT = r'''
on run argv
  set targetUrl to item 1 of argv
  set reuseHost to item 2 of argv
  set keepPath to (item 3 of argv) is "1"
  set reuseNewTab to (item 4 of argv) is "1"

  tell application "Google Chrome"
    activate
    if (count of windows) is 0 then
      make new window
      if targetUrl is not "" then
        set URL of active tab of front window to targetUrl
      end if
      return "NEW_WIN"
    end if
    if reuseHost is not "" then
      repeat with w in windows
        set idx to 0
        repeat with t in tabs of w
          set idx to idx + 1
          set u to URL of t
          if (u starts with "http") and (u contains reuseHost) then
            if (not keepPath) and (targetUrl is not "") then
              set URL of t to targetUrl
            end if
            set active tab index of w to idx
            set index of w to 1
            return "REUSED:" & (URL of t)
          end if
        end repeat
      end repeat
    end if
    if reuseNewTab and (targetUrl is not "") then
      set w1 to front window
      set activeU to URL of active tab of w1
      if (activeU starts with "chrome://newtab") or (activeU is "about:blank") then
        set URL of active tab of w1 to targetUrl
        return "REUSED_NEWTAB:" & targetUrl
      end if
    end if
    tell front window
      if targetUrl is not "" then
        make new tab with properties {URL:targetUrl}
      else
        make new tab
      end if
    end tell
    return "NEW_TAB:" & targetUrl
  end tell
end run
'''


def _mac_open_in_chrome_tab(
    url: str,
    reuse_host: str = "",
    *,
    keep_existing_path: bool = False,
    reuse_newtab: bool = True,
) -> bool:
    """Open *url* in an existing Chrome tab matching *reuse_host* (or a new tab) and focus it."""
    if sys.platform != "darwin":
        if url:
            webbrowser.open(url)
        return True
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-",
                url,
                reuse_host,
                "1" if keep_existing_path else "0",
                "1" if reuse_newtab else "0",
            ],
            input=_MAC_OPEN_CHROME_TAB_APPLESCRIPT,
            capture_output=True,
            text=True,
            timeout=6,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if ":" in out:
            _remember_chrome_url(out.split(":", 1)[1].strip())
        elif url:
            _remember_chrome_url(url)
        return proc.returncode == 0
    except Exception:
        if url:
            webbrowser.open(url)
        return True


def _chrome_new_tab(url: str = "") -> str:
    raw = str(url or "").strip()[:300]
    target_url = ""
    if raw:
        if raw.startswith(("http://", "https://")):
            target_url = raw
        elif "." in raw.split()[0] and " " not in raw:
            target_url = f"https://{raw}"
        else:
            mapped = _SITE_HOST_HINTS.get(raw.lower())
            if mapped and "." in mapped:
                target_url = f"https://www.{mapped}"
            else:
                target_url = f"https://www.google.com/search?q={quote_plus(raw)}"
    _mac_open_in_chrome_tab(target_url, reuse_host="", reuse_newtab=False)
    if target_url:
        host = urlparse(target_url).hostname or raw
        return f"Opened {host} in a new Chrome tab."
    return "Opened a new tab in Chrome."


_MAC_CHROME_CONTEXT_APPLESCRIPT = r'''
on run argv
  set lastUrl to item 1 of argv
  tell application "System Events"
    if not (exists process "Google Chrome") then return ""
  end tell
  tell application "Google Chrome"
    if (count of windows) is 0 then return ""
    set w1 to front window
    set aTab to active tab of w1
    set activeU to URL of aTab
    set activeT to title of aTab
    set focusU to ""
    set focusT to ""
    set tabList to {}
    if (activeU starts with "http") and (activeU does not contain "127.0.0.1:5173/moxa") and (activeU does not contain "localhost:5173/moxa") and (activeU does not contain ":5173/ultron") then
      set focusU to activeU
      set focusT to activeT
    end if
    set tabCount to count of tabs of w1
    repeat with cand from tabCount to 1 by -1
      set t to tab cand of w1
      set u to URL of t
      set ttl to title of t
      if (u starts with "http") and not ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
        set end of tabList to (ttl & " [" & u & "]")
        if focusU is "" then
          if (lastUrl is not "") and ((u is lastUrl) or (u starts with lastUrl)) then
            set focusU to u
            set focusT to ttl
          end if
        end if
      end if
    end repeat
    if focusU is "" then
      repeat with cand from tabCount to 1 by -1
        set t to tab cand of w1
        set u to URL of t
        if (u starts with "http") and not ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
          set focusU to u
          set focusT to title of t
          exit repeat
        end if
      end repeat
    end if
    set AppleScript's text item delimiters to " ;; "
    return activeU & "|||" & activeT & "|||" & focusU & "|||" & focusT & "|||" & (tabList as text)
  end tell
end run
'''


def get_live_browser_context() -> dict[str, Any]:
    """Return a fast snapshot of the user's current Chrome tab & open sites."""
    if sys.platform != "darwin":
        return {"focus_url": _LAST_CHROME_TAB_URL, "focus_title": "", "tabs": []}
    try:
        proc = subprocess.run(
            ["osascript", "-", _LAST_CHROME_TAB_URL],
            input=_MAC_CHROME_CONTEXT_APPLESCRIPT,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if not out:
            return {"focus_url": _LAST_CHROME_TAB_URL, "focus_title": "", "tabs": []}
        parts = out.split("|||", 4)
        active_u = parts[0] if len(parts) > 0 else ""
        active_t = parts[1] if len(parts) > 1 else ""
        focus_u = parts[2] if len(parts) > 2 else ""
        focus_t = parts[3] if len(parts) > 3 else ""
        raw_tabs = parts[4] if len(parts) > 4 else ""
        tabs = [t.strip() for t in raw_tabs.split(" ;; ") if t.strip()][:8]
        return {
            "active_url": active_u,
            "active_title": active_t,
            "focus_url": focus_u or _LAST_CHROME_TAB_URL,
            "focus_title": focus_t,
            "tabs": tabs,
        }
    except Exception:
        return {"focus_url": _LAST_CHROME_TAB_URL, "focus_title": "", "tabs": []}


_IN_SITE_SEARCH_URLS: dict[str, tuple[str, str, str]] = {
    "youtube": ("youtube.com", "https://www.youtube.com/results?search_query={q}", "YouTube"),
    "github": ("github.com", "https://github.com/search?q={q}", "GitHub"),
    "linkedin": ("linkedin.com", "https://www.linkedin.com/search/results/all/?keywords={q}", "LinkedIn"),
    "facebook": ("facebook.com", "https://www.facebook.com/search/top/?q={q}", "Facebook"),
    "reddit": ("reddit.com", "https://www.reddit.com/search/?q={q}", "Reddit"),
    "wikipedia": ("wikipedia.org", "https://en.wikipedia.org/w/index.php?search={q}", "Wikipedia"),
    "amazon": ("amazon.com", "https://www.amazon.com/s?k={q}", "Amazon"),
}


def _detect_site_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for key, (domain, _tpl, _label) in _IN_SITE_SEARCH_URLS.items():
        if domain in host:
            return key
    return ""


def _is_moxa_hud_url(url: str) -> bool:
    low = (url or "").strip().lower()
    return bool(
        ("127.0.0.1:" in low or "localhost:" in low)
        and ("/moxa" in low or "/ultron" in low)
    )


def _clean_search_query(raw: str) -> str:
    q = str(raw or "").strip()
    q = re.sub(
        r"^(?:not\s+(?:on|in)\s+youtube[\s,;:.-]*)?",
        "",
        q,
        flags=re.I,
    )
    q = re.sub(
        r"^(?:(?:from|on|in|via|using|with|by)\s+)?(?:google\s+chrome|chrome|google|my\s+browser|the\s+browser|browser)[\s,;:.-]+(?:for\s+)?",
        "",
        q,
        flags=re.I,
    )
    q = re.sub(
        r"[\s,;:.-]+(?:from|on|in|via|using|with|by)\s+(?:google\s+chrome|chrome|google|my\s+browser|the\s+browser|browser)\s*$",
        "",
        q,
        flags=re.I,
    )
    return q.strip(" .,!?;:")


def _chrome_search(
    query: str,
    new_tab: bool = True,
    *,
    site: str = "",
    force_google: bool = False,
) -> str:
    raw_q = str(query or "").strip()
    # If the query itself explicitly asks for Google/Chrome (or rejects YouTube),
    # always search Google in Chrome and clean the qualifier out of the query.
    if re.search(
        r"\b(?:not\s+(?:on|in)\s+youtube|(?:from|on|in|via|using|with)\s+(?:google\s+chrome|chrome|google|my\s+browser|the\s+browser))\b",
        raw_q,
        re.I,
    ):
        force_google = True
    q = _clean_search_query(raw_q)
    if not q:
        return _chrome_new_tab()

    chosen_site = (site or "").strip().lower()
    if chosen_site in ("google", "chrome", "google chrome", "web", "browser"):
        force_google = True
        chosen_site = ""
    if not chosen_site and not force_google:
        ctx = get_live_browser_context()
        # Only inherit an in-site search (e.g. YouTube) when the user's ACTUAL
        # currently active tab is that site — NEVER hijack searches made from
        # the Moxa HUD, New Tab, or Google just because a YouTube tab is open in
        # the background.
        active_url = str(ctx.get("active_url") or "").strip()
        if active_url:
            if not _is_moxa_hud_url(active_url) and not active_url.lower().startswith(
                ("chrome://", "about:")
            ):
                chosen_site = _detect_site_from_url(active_url)
        else:
            # Compatibility fallback when callers/tests provide focus_url only
            chosen_site = _detect_site_from_url(str(ctx.get("focus_url") or ""))

    if chosen_site in _IN_SITE_SEARCH_URLS and not force_google:
        if chosen_site == "youtube":
            return _youtube_play(q, open_first=False)
        domain, tpl, label = _IN_SITE_SEARCH_URLS[chosen_site]
        url = tpl.format(q=quote_plus(q))
        _mac_open_in_chrome_tab(
            url, reuse_host=domain, keep_existing_path=False, reuse_newtab=True
        )
        return f"Searching {label} for {q}."

    search_url = f"https://www.google.com/search?q={quote_plus(q)}"
    _mac_open_in_chrome_tab(
        search_url,
        reuse_host="" if new_tab else "google.com/search",
        keep_existing_path=False,
        reuse_newtab=True,
    )
    return f"Searching Google in Chrome for {q}."


def _youtube_play(query: str, open_first: bool = True) -> str:
    query = str(query or "").strip()[:180]
    if not query:
        _mac_open_in_chrome_tab(
            "https://www.youtube.com",
            reuse_host="youtube.com",
            keep_existing_path=True,
        )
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
    status, _url, _title, res = _mac_chrome_exec_js(
        js_code, target=target, activate=activate
    )
    if status == "OK":
        return True, res
    return False, res or status


def _chrome_click_item(
    query: str = "", index: int = 0, target: str = "", *, strict: bool = False
) -> str:
    query = str(query or "").strip()[:140]
    index = int(index or 0)
    if query and _RISKY_CLICK_RE.search(query):
        return (
            f"I won't automatically click '{query}' because it looks like a purchase, "
            "post, send, or destructive action. Please click that one yourself."
        )
    js_payload = json.dumps({"query": query.lower(), "index": index, "strict": strict})
    js = (
        f"(() => {{ const cfg = {js_payload}; "
        "const vis = el => { "
        "  const r = el.getBoundingClientRect(); "
        "  if (r.width < 12 || r.height < 12) return false; "
        "  const st = getComputedStyle(el); "
        "  return st.visibility !== 'hidden' && st.display !== 'none' && parseFloat(st.opacity || '1') > 0; "
        "}; "
        "const inView = el => { const r = el.getBoundingClientRect(); return r.bottom > 30 && r.top < window.innerHeight - 15; }; "
        "const stopW = new Set(['the','a','an','of','to','in','on','for','and','or','my','this','that','with','about','from','at','by','is','are']); "
        "const qWords = cfg.query ? cfg.query.split(/[^a-z0-9]+/).filter(w => w.length >= 2 && !stopW.has(w)) : []; "
        "const scoreText = (label, href) => { "
        "  if (!cfg.query) return 0; "
        "  const t = (label || '').toLowerCase(); "
        "  const h = (href || '').toLowerCase(); "
        "  if (t === cfg.query) return 1000; "
        "  if (t.includes(cfg.query)) return 500 + cfg.query.length; "
        "  if (!qWords.length) return 0; "
        "  const titleHits = qWords.filter(w => t.includes(w)).length; "
        "  const allHits = qWords.filter(w => t.includes(w) || h.includes(w)).length; "
        "  if (cfg.strict) { "
        "    if (titleHits === qWords.length) return 300 + titleHits * 20; "
        "    if (qWords.length >= 2 && titleHits >= qWords.length - 1 && allHits === qWords.length) return 220; "
        "    return 0; "
        "  } "
        "  if (allHits === 0) return 0; "
        "  const ratio = allHits / qWords.length; "
        "  if (qWords.length >= 2 && ratio < 0.5) return 0; "
        "  return titleHits * 40 + allHits * 15; "
        "}; "
        "const openPick = pick => { "
        "  pick.el.scrollIntoView({ block: 'center', behavior: 'instant' }); "
        "  pick.el.click(); "
        "  return 'Opened ' + pick.label.slice(0, 110); "
        "}; "
        "const isYT = location.hostname.includes('youtube.com'); "
        "if (isYT) { "
        "  const badT = t => !t || t.length < 5 || /^(watch|\\d+:\\d+(:\\d+)?)$/i.test(t); "
        "  const vids = Array.from(document.querySelectorAll('a#video-title, a[href*=\"/watch\"]')).filter(el => el.href && el.href.includes('/watch') && vis(el)); "
        "  const dedup = []; const seen = new Set(); "
        "  for (const v of vids) { "
        "    const label = (v.title || v.innerText || v.getAttribute('aria-label') || '').replace(/\\s+/g, ' ').trim(); "
        "    if (badT(label)) continue; "
        "    const key = v.href.split('&')[0]; "
        "    if (!seen.has(key)) { seen.add(key); dedup.push({el: v, label, href: v.href}); } "
        "  } "
        "  if (cfg.index >= 1) { "
        "    const viewList = window.scrollY > 300 ? dedup.filter(d => inView(d.el)) : dedup; "
        "    const pick = viewList[cfg.index - 1] || dedup[cfg.index - 1]; "
        "    if (pick) return openPick(pick); "
        "  } "
        "  if (cfg.query) { "
        "    let best = null, bestSc = 0; "
        "    for (const v of dedup) { "
        "      const rawSc = scoreText(v.label, v.href); "
        "      if (rawSc <= 0) continue; "
        "      const sc = rawSc + (inView(v.el) ? 10 : 0); "
        "      if (sc > bestSc) { bestSc = sc; best = v; } "
        "    } "
        "    if (best && bestSc > 0) return openPick(best); "
        "  } "
        "} "
        "const isGoogle = /(^|\\.)google\\./i.test(location.hostname) && location.pathname.startsWith('/search'); "
        "const links = []; const seenHref = new Set(); "
        "if (isGoogle) { "
        "  const h3s = Array.from(document.querySelectorAll('#rso a h3, #search a h3, main a h3, a h3')); "
        "  for (const h3 of h3s) { "
        "    const a = h3.closest('a[href]'); "
        "    if (!a || !vis(a) || !a.href || !a.href.startsWith('http')) continue; "
        "    if (/^https?:\\/\\/(www\\.)?google\\.[^/]+\\/(search|preferences|advanced_search|imgres)/i.test(a.href)) continue; "
        "    const label = (h3.innerText || a.innerText || '').replace(/\\s+/g, ' ').trim(); "
        "    const key = a.href.split('#')[0]; "
        "    if (label.length >= 2 && !seenHref.has(key)) { seenHref.add(key); links.push({el: a, label, href: a.href}); } "
        "  } "
        "} "
        "if (!links.length) { "
        "  const navJunk = /^(skip to|home|menu|sign in|log in|login|sign up|privacy|terms|cookies|help|about|settings|more|next|previous|close|cancel|back)$/i; "
        "  const root = document.querySelector('main, [role=\"main\"], article, #content, #rso') || document.body; "
        "  const collectFrom = container => { "
        "    for (const a of container.querySelectorAll('a[href]')) { "
        "      if (!vis(a)) continue; "
        "      const href = a.href || ''; "
        "      if (!href.startsWith('http')) continue; "
        "      if (a.closest('header, nav, footer') && container === document.body) continue; "
        "      const heading = a.querySelector('h1, h2, h3, h4, span[dir=\"auto\"]'); "
        "      const label = ((heading ? heading.innerText : '') || a.innerText || a.getAttribute('aria-label') || a.title || '').replace(/\\s+/g, ' ').trim(); "
        "      if (label.length < 3 || navJunk.test(label)) continue; "
        "      const key = href.split('#')[0]; "
        "      if (!seenHref.has(key)) { seenHref.add(key); links.push({el: a, label, href}); } "
        "    } "
        "  }; "
        "  collectFrom(root); "
        "  if (!links.length && root !== document.body) collectFrom(document.body); "
        "} "
        "if (cfg.index >= 1) { "
        "  const viewLinks = window.scrollY > 250 ? links.filter(d => inView(d.el)) : links; "
        "  const pick = viewLinks[cfg.index - 1] || links[cfg.index - 1]; "
        "  if (pick) return openPick(pick); "
        "} "
        "if (cfg.query) { "
        "  let best = null, bestSc = 0; "
        "  for (const item of links) { "
        "    const rawSc = scoreText(item.label, item.href); "
        "    if (rawSc <= 0) continue; "
        "    const sc = rawSc + (inView(item.el) ? 10 : 0); "
        "    if (sc > bestSc) { bestSc = sc; best = item; } "
        "  } "
        "  if (best && bestSc > 0) return openPick(best); "
        "  const btns = Array.from(document.querySelectorAll('a, button, [role=\"button\"], [role=\"link\"]')).filter(vis); "
        "  for (const b of btns) { "
        "    const label = (b.innerText || b.getAttribute('aria-label') || b.title || '').replace(/\\s+/g, ' ').trim(); "
        "    if (!label) continue; "
        "    const sc = scoreText(label, b.href || ''); "
        "    if (sc > bestSc) { bestSc = sc; best = { el: b, label }; } "
        "  } "
        "  if (best && bestSc > 0) { best.el.click(); return 'Clicked ' + best.label.slice(0, 90); } "
        "} "
        "return 'NOT_FOUND'; })()"
    )
    ok, res = _mac_chrome_run_js(js, target=target, activate=True)
    if ok and res and res != "NOT_FOUND":
        return f"{res}."
    if strict:
        return ""
    if query and target.lower() in ("youtube", "yt"):
        # Fallback only when explicitly targeting YouTube
        return _youtube_play(query, open_first=True)
    if not ok and res.startswith("CHROME_INTERNAL:"):
        return "You're on Chrome's New Tab page — search for something first before opening a link."
    return "I couldn't find that link on the current Chrome page."


_MAC_CHROME_MEDIA_SCAN_APPLESCRIPT = r'''
on run argv
  set hintStr to item 1 of argv
  set lastMediaUrl to item 2 of argv
  set preferPlaying to (item 3 of argv) is "1"
  set doActivate to (item 4 of argv) is "1"
  set jsProbe to item 5 of argv
  set jsAction to item 6 of argv

  tell application "System Events"
    if not (exists process "Google Chrome") then return "ERR:NO_CHROME"
  end tell
  tell application "Google Chrome"
    if (count of windows) is 0 then return "ERR:NO_WINDOW"

    -- Collect candidate tabs as {winRef, tabIdx, tabUrl, tabTitle, priority}
    set w1 to front window
    set w1Id to id of w1
    set aIdx to active tab index of w1
    set bestPlayingWin to missing value
    set bestPlayingIdx to 0
    set bestPlayingUrl to ""
    set bestPlayingTitle to ""

    set bestAnyWin to missing value
    set bestAnyIdx to 0
    set bestAnyUrl to ""
    set bestAnyTitle to ""
    set bestAnyScore to -1

    repeat with w in windows
      set isFront to ((id of w) is w1Id)
      set idx to 0
      repeat with t in tabs of w
        set idx to idx + 1
        set u to URL of t
        set ttl to title of t
        if (u starts with "http") and not ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron")) then
          set okHint to true
          if hintStr is not "" then
            if (u does not contain hintStr) and (ttl does not contain hintStr) then
              set okHint to false
            end if
          end if
          if okHint then
            try
              set probeState to (execute t javascript jsProbe) as text
            on error
              set probeState to "NONE"
            end try
            if probeState is not "NONE" then
              set sc to 10
              if isFront and (idx is aIdx) then set sc to sc + 100
              if (lastMediaUrl is not "") and (u is lastMediaUrl) then set sc to sc + 80
              if (u contains "/watch") or (u contains "/reel") or (u contains "/shorts") or (u contains "/video") then set sc to sc + 40
              if probeState is "PLAYING" then
                set sc to sc + 200
                if (bestPlayingWin is missing value) or (isFront and (idx is aIdx)) then
                  set bestPlayingWin to w
                  set bestPlayingIdx to idx
                  set bestPlayingUrl to u
                  set bestPlayingTitle to ttl
                end if
              end if
              if sc > bestAnyScore then
                set bestAnyScore to sc
                set bestAnyWin to w
                set bestAnyIdx to idx
                set bestAnyUrl to u
                set bestAnyTitle to ttl
              end if
            end if
          end if
        end if
      end repeat
    end repeat

    set targetWin to missing value
    set targetIdx to 0
    set targetUrl to ""
    set targetTitle to ""
    if preferPlaying and (bestPlayingWin is not missing value) then
      set targetWin to bestPlayingWin
      set targetIdx to bestPlayingIdx
      set targetUrl to bestPlayingUrl
      set targetTitle to bestPlayingTitle
    else if bestAnyWin is not missing value then
      set targetWin to bestAnyWin
      set targetIdx to bestAnyIdx
      set targetUrl to bestAnyUrl
      set targetTitle to bestAnyTitle
    end if

    if targetWin is missing value then return "ERR:NO_VIDEO"
    if doActivate then
      set active tab index of targetWin to targetIdx
      set index of targetWin to 1
      activate
    end if
    try
      set res to execute tab targetIdx of targetWin javascript jsAction
      return "OK:" & targetUrl & "|||" & targetTitle & "|||" & (res as text)
    on error errMsg
      return "ERR:" & errMsg
    end try
  end tell
end run
'''


def _site_label_from_url(url: str) -> str:
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    for key, label in (
        ("youtube.com", "YouTube"),
        ("youtu.be", "YouTube"),
        ("facebook.com", "Facebook"),
        ("fb.watch", "Facebook"),
        ("instagram.com", "Instagram"),
        ("linkedin.com", "LinkedIn"),
        ("x.com", "X"),
        ("twitter.com", "X"),
        ("tiktok.com", "TikTok"),
        ("reddit.com", "Reddit"),
        ("twitch.tv", "Twitch"),
        ("vimeo.com", "Vimeo"),
    ):
        if key in host:
            return label
    return host.split(".")[0].capitalize() if host else "the video"


def _build_video_probe_js() -> str:
    return (
        "(() => { "
        "const vids = Array.from(document.querySelectorAll('video')); "
        "if (!vids.length) return 'NONE'; "
        "const playing = vids.some(v => !v.paused && !v.ended && v.readyState >= 2); "
        "if (playing) return 'PLAYING'; "
        "const hasMedia = vids.some(v => v.readyState >= 1 || v.currentSrc || v.src || v.duration > 0); "
        "return hasMedia ? 'READY' : 'NONE'; })()"
    )


def _build_universal_video_control_js(action: str, site_label: str = "") -> str:
    """Smart HTML5 + YouTube/Facebook/Instagram/LinkedIn video controller JS."""
    cfg = json.dumps({"act": action, "site": site_label})
    return (
        f"(() => {{ const cfg = {cfg}; const act = cfg.act; "
        "const vids = Array.from(document.querySelectorAll('video')); "
        "if (!vids.length) return 'NO_VIDEO'; "
        "const visArea = el => { "
        "  const r = el.getBoundingClientRect(); "
        "  if (r.width < 40 || r.height < 40) return 0; "
        "  const vw = Math.max(0, Math.min(r.right, window.innerWidth) - Math.max(r.left, 0)); "
        "  const vh = Math.max(0, Math.min(r.bottom, window.innerHeight) - Math.max(r.top, 0)); "
        "  return vw * vh; "
        "}; "
        "const cx = window.innerWidth / 2, cy = window.innerHeight / 2; "
        "const score = (v, preferPlaying) => { "
        "  const playing = (!v.paused && !v.ended && v.readyState >= 2) ? 1 : 0; "
        "  const area = visArea(v); "
        "  const r = v.getBoundingClientRect(); "
        "  const center = (r.left <= cx && r.right >= cx && r.top <= cy && r.bottom >= cy) ? 1 : 0; "
        "  const hasSrc = (v.currentSrc || v.src || v.readyState >= 1) ? 1 : 0; "
        "  const isYT = v.classList.contains('html5-main-video') ? 1 : 0; "
        "  const isLast = (window.__moxaLastVideo === v) ? 1 : 0; "
        "  return (preferPlaying ? playing * 1e11 : 0) + isYT * 1e10 + (preferPlaying ? 0 : isLast * 5e9) + hasSrc * 1e9 + center * 5e8 + area; "
        "}; "
        "const pickVideo = preferPlaying => vids.slice().sort((a, b) => score(b, preferPlaying) - score(a, preferPlaying))[0]; "
        "const isYT = location.hostname.includes('youtube.com'); "
        "const clickIf = sel => { const b = document.querySelector(sel); if (b) { b.click(); return true; } return false; }; "
        "if (act === 'skip_ad') { "
        "  if (clickIf('.ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern')) return 'Skipped the ad.'; "
        "  return 'No skippable ad right now.'; "
        "} "
        "if (act === 'next') { "
        "  if (clickIf('.ytp-next-button')) return 'Skipped to the next video.'; "
        "  return 'Next video button not found on this page.'; "
        "} "
        "if (act === 'fullscreen') { "
        "  if (clickIf('.ytp-fullscreen-button')) return 'Toggled fullscreen.'; "
        "  const v = pickVideo(true); "
        "  if (v && v.requestFullscreen) { v.requestFullscreen().catch(() => {}); return 'Toggled fullscreen.'; } "
        "  return 'Fullscreen button not found.'; "
        "} "
        "if (act === 'pause') { "
        "  const playing = vids.filter(v => !v.paused && !v.ended); "
        "  const v = playing[0] || pickVideo(true); "
        "  if (!v) return 'NO_VIDEO'; "
        "  window.__moxaLastVideo = v; "
        "  if (playing.length) { for (const pv of playing) pv.pause(); } else { v.pause(); } "
        "  return 'PAUSED'; "
        "} "
        "const tryPlay = v => { "
        "  const p = v.play(); "
        "  if (p && p.catch) p.catch(() => { "
        "    if (isYT && clickIf('.ytp-play-button')) return; "
        "    const b = Array.from(document.querySelectorAll('button, [role=button]')).find(x => /^(play|resume|replay)$/i.test((x.getAttribute('aria-label') || x.title || '').trim())); "
        "    if (b) b.click(); "
        "  }); "
        "}; "
        "if (act === 'replay') { "
        "  const v = pickVideo(false); "
        "  if (!v) return 'NO_VIDEO'; "
        "  window.__moxaLastVideo = v; "
        "  v.currentTime = 0; "
        "  tryPlay(v); "
        "  return 'REPLAYED'; "
        "} "
        "if (act === 'play' || act === 'resume') { "
        "  const v = pickVideo(false); "
        "  if (!v) return 'NO_VIDEO'; "
        "  window.__moxaLastVideo = v; "
        "  const atEnd = v.ended || (v.duration > 0 && isFinite(v.duration) && v.currentTime >= v.duration - 0.5); "
        "  if (atEnd) v.currentTime = 0; "
        "  if (!v.paused && !atEnd && act === 'play') { "
        "    return 'ALREADY_PLAYING'; "
        "  } "
        "  tryPlay(v); "
        "  return atEnd ? 'REPLAYED' : 'RESUMED'; "
        "} "
        "if (act === 'play_again') { "
        "  const v = pickVideo(false); "
        "  if (!v) return 'NO_VIDEO'; "
        "  window.__moxaLastVideo = v; "
        "  const wasPlaying = !v.paused && !v.ended; "
        "  const atEnd = v.ended || (v.duration > 0 && isFinite(v.duration) && v.currentTime >= v.duration - 0.5); "
        "  if (wasPlaying || atEnd) { v.currentTime = 0; } "
        "  tryPlay(v); "
        "  return (wasPlaying || atEnd) ? 'REPLAYED' : 'RESUMED'; "
        "} "
        "if (act === 'toggle') { "
        "  const playing = vids.filter(v => !v.paused && !v.ended); "
        "  if (playing.length) { window.__moxaLastVideo = playing[0]; for (const pv of playing) pv.pause(); return 'PAUSED'; } "
        "  const v = pickVideo(false); "
        "  if (!v) return 'NO_VIDEO'; "
        "  window.__moxaLastVideo = v; "
        "  if (v.ended) v.currentTime = 0; "
        "  tryPlay(v); "
        "  return 'RESUMED'; "
        "} "
        "if (act === 'mute') { "
        "  const v = pickVideo(true); if (!v) return 'NO_VIDEO'; "
        "  v.muted = true; return 'MUTED'; "
        "} "
        "if (act === 'unmute') { "
        "  const v = pickVideo(true); if (!v) return 'NO_VIDEO'; "
        "  v.muted = false; return 'UNMUTED'; "
        "} "
        "if (act === 'toggle_mute') { "
        "  const v = pickVideo(true); if (!v) return 'NO_VIDEO'; "
        "  v.muted = !v.muted; return v.muted ? 'MUTED' : 'UNMUTED'; "
        "} "
        "if (act === 'forward') { "
        "  const v = pickVideo(true); if (!v) return 'NO_VIDEO'; "
        "  v.currentTime = Math.min(v.duration || v.currentTime + 10, v.currentTime + 10); return 'Skipped forward 10 seconds.'; "
        "} "
        "if (act === 'back') { "
        "  const v = pickVideo(true); if (!v) return 'NO_VIDEO'; "
        "  v.currentTime = Math.max(0, v.currentTime - 10); return 'Rewound 10 seconds.'; "
        "} "
        "return 'NO_VIDEO'; })()"
    )


def _youtube_control(action: str, target: str = "") -> str:
    """Universal video playback controller across YouTube, Facebook, Instagram, LinkedIn & Chrome."""
    global _LAST_MEDIA_TAB_URL
    act = (action or "toggle").strip().lower()
    if act == "resume":
        act = "play"
    hint = _normalize_chrome_hint(target) if target else ""
    prefer_playing = act in ("pause", "toggle", "mute", "unmute", "toggle_mute", "skip_ad", "forward", "back")
    do_activate = act in ("fullscreen",)

    if sys.platform == "darwin":
        probe_js = _build_video_probe_js()
        action_js = _build_universal_video_control_js(act)
        try:
            proc = subprocess.run(
                [
                    "osascript",
                    "-",
                    hint,
                    _LAST_MEDIA_TAB_URL,
                    "1" if prefer_playing else "0",
                    "1" if do_activate else "0",
                    probe_js,
                    action_js,
                ],
                input=_MAC_CHROME_MEDIA_SCAN_APPLESCRIPT,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            out = (proc.stdout or "").strip()
            if out.startswith("OK:"):
                parts = out[3:].split("|||", 2)
                tab_url = parts[0] if len(parts) > 0 else ""
                res = parts[2].strip() if len(parts) > 2 else ""
                if res and res != "NO_VIDEO":
                    _LAST_MEDIA_TAB_URL = tab_url
                    _remember_chrome_url(tab_url)
                    site = _site_label_from_url(tab_url)
                    if res == "PAUSED":
                        return f"Paused {site}."
                    if res == "RESUMED":
                        return f"Playing {site}."
                    if res == "ALREADY_PLAYING":
                        return f"{site} is already playing."
                    if res == "REPLAYED":
                        return f"Replaying {site} from the start."
                    if res == "MUTED":
                        return f"Muted {site}."
                    if res == "UNMUTED":
                        return f"Unmuted {site}."
                    return res
        except Exception as exc:
            logger.debug("Chrome media scan failed: %s", exc)

        # Fallback: Spotify / Apple Music if no Chrome video was found
        if not hint and act in ("pause", "play", "play_again", "toggle", "next"):
            from moxa_persona.server import assistant_tools

            mac_act = "next" if act == "next" else "play_pause"
            fallback = assistant_tools._mac_media_control(mac_act)
            if "Done:" in fallback:
                return fallback

    where = f" on {target}" if target else ""
    return f"I couldn't find an active video{where} in Chrome."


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
        "} else { "
        "  const seen = new Set(); const links = []; "
        "  const sel = /(^|\\.)google\\./i.test(location.hostname) && location.pathname.startsWith('/search') ? '#rso a h3, #search a h3, a h3' : 'main a[href], article a[href], a[href]'; "
        "  for (const node of document.querySelectorAll(sel)) { "
        "    const a = node.tagName === 'A' ? node : node.closest('a[href]'); "
        "    if (!a || !a.href || !a.href.startsWith('http')) continue; "
        "    const t = (node.innerText || a.innerText || a.title || '').replace(/\\s+/g, ' ').trim(); "
        "    const k = a.href.split('#')[0]; "
        "    if (t.length >= 3 && !seen.has(k)) { seen.add(k); links.push({ index: links.length + 1, title: t.slice(0, 100), url: k }); } "
        "    if (links.length >= 10) break; "
        "  } "
        "  if (links.length) out.links = links; "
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
            if sys.platform == "darwin":
                return _chrome_search(raw, new_tab=True)
            webbrowser.open(f"https://www.google.com/search?q={quote_plus(raw)}")
            return f"Searching Google for {raw}."
        url = raw if raw.startswith(("http://", "https://")) else f"https://{raw}"
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme not in ("http", "https") or not host:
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
            if sys.platform == "darwin":
                is_home = parsed.path in ("", "/") and not parsed.query
                _mac_open_in_chrome_tab(
                    url,
                    reuse_host=base if is_home else "",
                    keep_existing_path=is_home,
                    reuse_newtab=True,
                )
            else:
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

    if name == "chrome_new_tab":
        return _chrome_new_tab(str(args.get("url") or ""))

    if name == "chrome_search":
        said_forces_google = bool(
            re.search(
                r"\b(?:not\s+(?:on|in)\s+youtube|(?:from|on|in|via|using|with)\s+(?:google\s+chrome|chrome|google|my\s+browser|the\s+browser)|google\s+search|chrome\s+search)\b",
                said or "",
                re.I,
            )
        )
        return _chrome_search(
            query=str(args.get("query") or ""),
            new_tab=bool(args.get("new_tab", True)),
            site=str(args.get("site") or ""),
            force_google=bool(args.get("force_google", False)) or said_forces_google,
        )

    if name == "chrome_click_item":
        return _chrome_click_item(
            query=str(args.get("query") or ""),
            index=int(args.get("index") or 0),
            target=str(args.get("target") or ""),
            strict=bool(args.get("strict", False)),
        )

    if name == "youtube_control":
        return _youtube_control(
            str(args.get("action") or "toggle"),
            target=str(args.get("target") or ""),
        )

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
