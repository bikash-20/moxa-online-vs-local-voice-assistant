"""Moxa Browser AGI Layer — Live Interactive Google Chrome DOM Control (macOS).

Drives the user's REAL logged-in Google Chrome session via argv-safe AppleScript +
Chrome JavaScript (zero Selenium/Playwright hijack, zero extra Python dependencies)
with strict 3-Tier safety:
- Tier 1 (Auto): inspect interactive DOM map, click safe buttons/links, type & submit
  into search boxes or AI chat prompts, navigate back/forward/reload, find text, zoom,
  copy page URL, open Chrome bookmarks.
- Tier 2 (Voice Confirmed): submitting posts/comments/forms on non-search sites.
- Tier 3 (Hard-Blocked): password/OTP/card/billing fields, detected secrets, and
  destructive/payment clicks (buy, pay, checkout, transfer, delete account, log out).
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from typing import Any
from urllib.parse import urlsplit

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


TOOLS = [
    _fn(
        "chrome_inspect_page",
        "Inspect the live active Google Chrome tab and return a numbered interactive "
        "DOM map (visible inputs, buttons, and links tagged with data-moxa-id like m1..m30) "
        "so Moxa can click or fill any element accurately.",
    ),
    _fn(
        "chrome_type_text",
        "Type text into an input, search box, or AI chat prompt (e.g. ChatGPT, Perplexity, "
        "YouTube, GitHub, LinkedIn search) in the active Google Chrome tab. Supports React "
        "and contenteditable editors. Refuses password/payment fields and secrets; asks "
        "confirmation before submitting social posts or forms.",
        {
            "text": {"type": "string", "description": "Text to type"},
            "target": {
                "type": "string",
                "description": (
                    "Optional target field label, placeholder, or data-moxa-id (e.g. 'search', "
                    "'prompt', 'm1'; leave empty for the focused or primary input)"
                ),
            },
            "submit": {
                "type": "boolean",
                "description": "True to press Enter / submit after typing",
            },
        },
        ["text"],
    ),
    _fn(
        "chrome_smart_click",
        "Click a visible button, link, tab, or menu item in the active Google Chrome tab "
        "by visible text, ARIA label, or data-moxa-id (e.g. 'm4', 'Subscribe', 'Next'). "
        "Blocks payment/checkout/delete-account clicks.",
        {
            "target": {
                "type": "string",
                "description": "Element text, ARIA label, or data-moxa-id (e.g. 'm4')",
            }
        },
        ["target"],
    ),
    _fn(
        "chrome_navigate",
        "Control Google Chrome navigation and viewport: 'back', 'forward', 'reload', "
        "'copy_url', 'find_text', 'zoom_in', 'zoom_out', 'zoom_reset', or 'open_bookmark'.",
        {
            "action": {
                "type": "string",
                "description": (
                    "'back', 'forward', 'reload', 'copy_url', 'find_text', "
                    "'zoom_in', 'zoom_out', 'zoom_reset', or 'open_bookmark'"
                ),
            },
            "query": {
                "type": "string",
                "description": "Text to find on page (for 'find_text') or bookmark name (for 'open_bookmark')",
            },
        },
        ["action"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

_RISKY_CLICK_RE = re.compile(
    r"\b(buy|pay|payment|purchase|order|checkout|place\s+order|book\s+now|donate|"
    r"transfer|withdraw|deposit|delete\s+account|deactivate|close\s+account|"
    r"sign\s+out|log\s*out|unsubscribe)\b",
    re.I,
)
_SAFE_AUTO_SUBMIT_HOSTS = frozenset(
    {
        "google.com",
        "youtube.com",
        "github.com",
        "wikipedia.org",
        "chatgpt.com",
        "chat.openai.com",
        "perplexity.ai",
        "claude.ai",
        "gemini.google.com",
        "deepseek.com",
        "stackoverflow.com",
        "duckduckgo.com",
    }
)

# Runs JS on the active non-Moxa Chrome tab (prefers active tab of front window,
# falls back to last non-Moxa tab if the user is currently looking at the Moxa HUD).
_RUN_CHROME_JS_APPLESCRIPT = r'''
on isMoxaTab(u)
  return ((u contains "127.0.0.1:" or u contains "localhost:") and (u contains "/moxa" or u contains "/ultron"))
end isMoxaTab

on run argv
  set jsCode to item 1 of argv
  set wantActivate to (item 2 of argv) is "1"
  tell application "System Events"
    if not (exists process "Google Chrome") then return "ERR:NO_CHROME"
  end tell
  tell application "Google Chrome"
    if (count of windows) is 0 then return "ERR:NO_WINDOW"
    set targetWin to missing value
    set targetTab to missing value
    set w1 to front window
    set aTab to active tab of w1
    if not my isMoxaTab(URL of aTab) then
      set targetWin to w1
      set targetTab to aTab
    else
      repeat with w in windows
        repeat with t in tabs of w
          if (URL of t starts with "http") and (not my isMoxaTab(URL of t)) then
            set targetWin to w
            set targetTab to t
            exit repeat
          end if
        end repeat
        if targetTab is not missing value then exit repeat
      end repeat
    end if
    if targetTab is missing value then return "ERR:NO_NON_MOXA_TAB"
    if wantActivate then
      set index of targetWin to 1
      activate
    end if
    try
      set res to execute targetTab javascript jsCode
      if res is missing value then return ""
      return res as text
    on error errMsg
      return "ERR:JS:" & errMsg
    end try
  end tell
end run
'''


def _run_chrome_js(js: str, *, activate: bool = False, timeout: int = 6) -> str:
    if sys.platform != "darwin":
        return "ERR:PLATFORM"
    try:
        proc = subprocess.run(
            ["osascript", "-", js, "1" if activate else "0"],
            input=_RUN_CHROME_JS_APPLESCRIPT,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return (proc.stdout or "").strip()
    except (subprocess.TimeoutExpired, OSError) as exc:
        return f"ERR:SUBPROC:{exc}"


def _format_chrome_err(raw: str) -> str:
    if raw == "ERR:PLATFORM":
        return "Live Chrome DOM control is currently supported on macOS."
    if raw == "ERR:NO_CHROME":
        return "Google Chrome isn't running."
    if raw in ("ERR:NO_WINDOW", "ERR:NO_NON_MOXA_TAB"):
        return "No active webpage tab is open in Google Chrome."
    if "Apple Events" in raw or "JavaScript" in raw:
        return (
            "Chrome blocked JavaScript from Apple Events. Enable View -> Developer -> "
            "Allow JavaScript from Apple Events in Chrome."
        )
    return f"Chrome action failed: {raw[:140]}"


def _is_safe_auto_submit_host(url: str) -> bool:
    host = (urlsplit(url or "").hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _SAFE_AUTO_SUBMIT_HOSTS)


# -- 1. Live Interactive DOM Map ----------------------------------------------

_INSPECT_DOM_JS = r"""(() => {
  const secretRe = /pass(word|code)|otp|cvv|cvc|card|credit|billing|ssn|pin|secret|token/i;
  const vis = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 12 || r.height < 12) return false;
    if (r.bottom < 0 || r.top > window.innerHeight * 1.15) return false;
    const st = getComputedStyle(el);
    return st.visibility !== 'hidden' && st.display !== 'none' && parseFloat(st.opacity || '1') > 0.05;
  };
  let seq = 0;
  const tag = (el) => {
    seq += 1;
    const id = 'm' + seq;
    el.setAttribute('data-moxa-id', id);
    return id;
  };
  const labelOf = (el) => (
    el.getAttribute('aria-label') ||
    el.getAttribute('placeholder') ||
    el.getAttribute('title') ||
    el.innerText ||
    el.textContent ||
    el.getAttribute('name') ||
    ''
  ).replace(/\s+/g, ' ').trim().slice(0, 70);

  const inputs = [];
  for (const el of document.querySelectorAll('input, textarea, [contenteditable="true"], [role="textbox"], [role="searchbox"]')) {
    if (inputs.length >= 8 || !vis(el)) continue;
    const tp = (el.getAttribute('type') || '').toLowerCase();
    if (['hidden', 'password', 'file', 'checkbox', 'radio', 'submit', 'button'].includes(tp)) continue;
    const lbl = labelOf(el);
    const meta = (lbl + ' ' + (el.name || '') + ' ' + (el.id || '')).toLowerCase();
    if (secretRe.test(meta)) continue;
    inputs.push({ id: tag(el), label: lbl || tp || 'text field', role: el.getAttribute('role') || tp || el.tagName.toLowerCase() });
  }

  const buttons = [];
  for (const el of document.querySelectorAll('button, [role="button"], [role="tab"], input[type="submit"]')) {
    if (buttons.length >= 12 || !vis(el)) continue;
    const lbl = labelOf(el);
    if (!lbl) continue;
    buttons.push({ id: tag(el), label: lbl });
  }

  const links = [];
  for (const el of document.querySelectorAll('a[href]')) {
    if (links.length >= 12 || !vis(el)) continue;
    const lbl = labelOf(el);
    if (lbl.length < 2) continue;
    links.push({ id: tag(el), label: lbl });
  }

  return JSON.stringify({
    url: location.href,
    title: document.title,
    inputs,
    buttons,
    links,
  });
})();"""


def inspect_page() -> Any:
    raw = _run_chrome_js(_INSPECT_DOM_JS, activate=False)
    if raw.startswith("ERR:"):
        return _format_chrome_err(raw)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return "Couldn't read the active Chrome page elements."
    data["title"] = redact(str(data.get("title") or ""))
    data["url"] = redact(str(data.get("url") or ""))
    return {
        "untrusted": f"Chrome interactive elements on '{data['title']}'",
        "data": data,
    }


# -- 2. Smart Form / Search / Chat Typing & Submission ------------------------


def _build_type_js(text: str, target: str, submit: bool) -> str:
    txt_j = json.dumps(text)
    tgt_j = json.dumps((target or "").strip().lower())
    sub_j = "true" if submit else "false"
    return (
        f"(() => {{"
        f"  const text = {txt_j}; const target = {tgt_j}; const doSubmit = {sub_j};"
        f"  const secretRe = /pass(word|code)|otp|cvv|cvc|card|credit|billing|ssn|pin|secret|token/i;"
        f"  const vis = (el) => {{"
        f"    const r = el.getBoundingClientRect();"
        f"    if (r.width < 12 || r.height < 12) return false;"
        f"    const st = getComputedStyle(el);"
        f"    return st.visibility !== 'hidden' && st.display !== 'none';"
        f"  }};"
        f"  const metaOf = (el) => ("
        f"    (el.getAttribute('aria-label') || '') + ' ' +"
        f"    (el.getAttribute('placeholder') || '') + ' ' +"
        f"    (el.getAttribute('name') || '') + ' ' +"
        f"    (el.id || '') + ' ' + (el.getAttribute('role') || '')"
        f"  ).toLowerCase();"
        f"  let el = null;"
        f"  if (target && /^m\\d+$/.test(target)) {{"
        f"    el = document.querySelector(`[data-moxa-id=\"${{target}}\"]`);"
        f"  }}"
        f"  const cands = Array.from(document.querySelectorAll("
        f"    'textarea, input:not([type=hidden]):not([type=password]):not([type=checkbox]):not([type=radio]):not([type=submit]):not([type=button]):not([type=file]), [contenteditable=\"true\"], [role=\"textbox\"], [role=\"searchbox\"]'"
        f"  )).filter(vis);"
        f"  if (!el && target) {{"
        f"    el = cands.find(c => metaOf(c).includes(target));"
        f"  }}"
        f"  if (!el) {{"
        f"    const ae = document.activeElement;"
        f"    if (ae && cands.includes(ae)) el = ae;"
        f"  }}"
        f"  if (!el) {{"
        f"    el = cands.find(c => /search|prompt|message|ask|query/.test(metaOf(c))) || cands[0] || null;"
        f"  }}"
        f"  if (!el) return JSON.stringify({{ok: false, reason: 'NO_INPUT', url: location.href}});"
        f"  const tp = (el.getAttribute('type') || '').toLowerCase();"
        f"  if (tp === 'password' || secretRe.test(metaOf(el))) {{"
        f"    return JSON.stringify({{ok: false, reason: 'BLOCKED_SECRET_FIELD', url: location.href}});"
        f"  }}"
        f"  const isSearch = tp === 'search' || el.getAttribute('role') === 'searchbox' || /search|query/.test(metaOf(el));"
        f"  el.scrollIntoView({{block: 'center', behavior: 'instant'}});"
        f"  el.focus();"
        f"  if (el.isContentEditable || el.getAttribute('contenteditable') === 'true') {{"
        f"    const sel = window.getSelection(); const range = document.createRange();"
        f"    range.selectNodeContents(el); sel.removeAllRanges(); sel.addRange(range);"
        f"    document.execCommand('insertText', false, text);"
        f"    el.dispatchEvent(new InputEvent('input', {{bubbles: true, inputType: 'insertText', data: text}}));"
        f"  }} else {{"
        f"    const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
        f"    const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;"
        f"    if (setter) setter.call(el, text); else el.value = text;"
        f"    el.dispatchEvent(new Event('input', {{bubbles: true}}));"
        f"    el.dispatchEvent(new Event('change', {{bubbles: true}}));"
        f"  }}"
        f"  if (doSubmit) {{"
        f"    const ev = {{key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true}};"
        f"    el.dispatchEvent(new KeyboardEvent('keydown', ev));"
        f"    el.dispatchEvent(new KeyboardEvent('keypress', ev));"
        f"    el.dispatchEvent(new KeyboardEvent('keyup', ev));"
        f"    const form = el.closest('form');"
        f"    if (form && typeof form.requestSubmit === 'function') {{"
        f"      try {{ form.requestSubmit(); }} catch (_e) {{}}"
        f"    }} else {{"
        f"      const btn = document.querySelector('button[data-testid=\"send-button\"], button[aria-label*=\"Send\" i], button[aria-label*=\"Search\" i], button[type=\"submit\"]');"
        f"      if (btn && vis(btn) && !btn.disabled) btn.click();"
        f"    }}"
        f"  }}"
        f"  return JSON.stringify({{ok: true, url: location.href, isSearch, submitted: doSubmit, label: (el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.tagName).slice(0, 50)}});"
        f"}})();"
    )


def _probe_active_url_and_field(target: str) -> tuple[str, bool]:
    """Quick read-only check of active Chrome URL and whether target is a search box."""
    tgt_j = json.dumps((target or "").strip().lower())
    js = (
        f"(() => {{"
        f"  const target = {tgt_j};"
        f"  const isSearch = /search|query/.test(target);"
        f"  return JSON.stringify({{url: location.href, isSearch}});"
        f"}})();"
    )
    raw = _run_chrome_js(js, activate=False)
    if raw.startswith("ERR:"):
        return "", False
    try:
        d = json.loads(raw)
        return str(d.get("url") or ""), bool(d.get("isSearch", False))
    except Exception:
        return "", False


def type_text_in_chrome(
    text: str, *, target: str = "", submit: bool = False, confirmed: bool = False
) -> Any:
    val = (text or "").strip()
    if not val:
        return "Tell me what text you want me to type."
    if looks_secret(val):
        return "Refused: I won't type detected passwords, tokens, or API keys into web pages."

    if submit and not confirmed:
        active_url, is_search_tgt = _probe_active_url_and_field(target)
        if active_url and not (is_search_tgt or _is_safe_auto_submit_host(active_url)):
            host = urlsplit(active_url).hostname or "this website"
            return {
                "confirm": (
                    f"I'm about to type and submit '{val[:120]}' on {host}. "
                    "Say yes to submit it, or cancel."
                ),
                "action": "chrome_submit_text",
                "args": {"text": val, "target": target},
            }

    raw = _run_chrome_js(_build_type_js(val, target, submit), activate=True)
    if raw.startswith("ERR:"):
        return _format_chrome_err(raw)
    try:
        d = json.loads(raw)
    except json.JSONDecodeError:
        return "Couldn't type into the active Chrome page."
    if not d.get("ok"):
        reason = d.get("reason", "")
        if reason == "BLOCKED_SECRET_FIELD":
            return "Refused: I never type into password, OTP, or payment/card fields."
        return "I couldn't find a visible text input field on this Chrome page."
    lbl = d.get("label") or "the input field"
    if d.get("submitted"):
        return f"Typed '{val[:60]}' into {lbl} and submitted."
    return f"Typed '{val[:60]}' into {lbl}."


# -- 3. Smart Element Click ---------------------------------------------------


def smart_click(target: str) -> str:
    tgt = (target or "").strip()
    if not tgt:
        return "Tell me which button or link to click."
    if _RISKY_CLICK_RE.search(tgt):
        return (
            f"Refused for safety: clicking '{tgt}' looks like a payment, account, "
            "or destructive action. Please click it manually."
        )
    tgt_j = json.dumps(tgt.lower())
    js = (
        f"(() => {{"
        f"  const want = {tgt_j};"
        f"  const risky = /\\b(buy|pay|payment|purchase|order|checkout|place\\s+order|donate|transfer|withdraw|delete\\s+account|sign\\s+out|log\\s*out|unsubscribe)\\b/i;"
        f"  const vis = (el) => {{"
        f"    const r = el.getBoundingClientRect();"
        f"    if (r.width < 10 || r.height < 10) return false;"
        f"    const st = getComputedStyle(el);"
        f"    return st.visibility !== 'hidden' && st.display !== 'none';"
        f"  }};"
        f"  const lbl = (el) => (el.getAttribute('aria-label') || el.getAttribute('title') || el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();"
        f"  let hit = null;"
        f"  if (/^m\\d+$/.test(want)) hit = document.querySelector(`[data-moxa-id=\"${{want}}\"]`);"
        f"  if (!hit) {{"
        f"    const pool = Array.from(document.querySelectorAll('button, a[href], [role=\"button\"], [role=\"tab\"], [role=\"menuitem\"], input[type=\"submit\"]')).filter(vis);"
        f"    hit = pool.find(e => lbl(e).toLowerCase() === want)"
        f"       || pool.find(e => lbl(e).toLowerCase().startsWith(want))"
        f"       || pool.find(e => lbl(e).toLowerCase().includes(want));"
        f"  }}"
        f"  if (!hit) return JSON.stringify({{ok: false, reason: 'NOT_FOUND'}});"
        f"  const text = lbl(hit).slice(0, 80);"
        f"  if (risky.test(text)) return JSON.stringify({{ok: false, reason: 'RISKY', label: text}});"
        f"  hit.scrollIntoView({{block: 'center', behavior: 'instant'}});"
        f"  hit.click();"
        f"  return JSON.stringify({{ok: true, label: text || want}});"
        f"}})();"
    )
    raw = _run_chrome_js(js, activate=True)
    if raw.startswith("ERR:"):
        return _format_chrome_err(raw)
    try:
        d = json.loads(raw)
    except json.JSONDecodeError:
        return f"Couldn't click '{tgt}' in Chrome."
    if not d.get("ok"):
        if d.get("reason") == "RISKY":
            return f"Refused for safety to click '{d.get('label', tgt)}'."
        return f"I couldn't find a visible button or link matching '{tgt}' on this page."
    return f"Clicked '{d.get('label', tgt)}'."


# -- 4. Navigation, Zoom, Find-on-Page, Copy URL & Bookmarks ------------------


def navigate_chrome(action: str, query: str = "") -> str:
    act = (action or "").strip().lower()

    if act == "open_bookmark":
        from moxa_persona.server import macos_knowledge

        q = (query or "").strip()
        if not q:
            return "Tell me which Chrome bookmark to open."
        return str(
            macos_knowledge.run(
                "mac_knowledge_search",
                {"query": q, "kind": "bookmark", "open_match": True},
                query,
            )
        )

    if act == "back":
        raw = _run_chrome_js("window.history.back(); document.title;", activate=True)
        return _format_chrome_err(raw) if raw.startswith("ERR:") else "Went back to the previous page."

    if act == "forward":
        raw = _run_chrome_js("window.history.forward(); document.title;", activate=True)
        return _format_chrome_err(raw) if raw.startswith("ERR:") else "Went forward to the next page."

    if act in ("reload", "refresh"):
        raw = _run_chrome_js("location.reload(); document.title;", activate=True)
        return _format_chrome_err(raw) if raw.startswith("ERR:") else "Refreshed the current Chrome page."

    if act == "copy_url":
        raw = _run_chrome_js("location.href;", activate=False)
        if raw.startswith("ERR:"):
            return _format_chrome_err(raw)
        if not raw.startswith(("http://", "https://")):
            return "Couldn't read the active Chrome URL."
        from moxa_persona.server import macos_knowledge

        clean_u = macos_knowledge._sanitize_url(raw)
        cp = macos_native.clipboard_copy(clean_u)
        return f"Copied URL to clipboard: {clean_u}" if cp.startswith("Copied") else cp

    if act == "find_text":
        q = (query or "").strip()
        if not q:
            return "Tell me what text to find on this page."
        q_j = json.dumps(q)
        js = (
            f"(() => {{"
            f"  const found = window.find({q_j}, false, false, true);"
            f"  if (found) {{"
            f"    const sel = window.getSelection();"
            f"    const node = sel && sel.anchorNode ? sel.anchorNode.parentElement : null;"
            f"    if (node) node.scrollIntoView({{block: 'center', behavior: 'smooth'}});"
            f"  }}"
            f"  return found ? 'FOUND' : 'NOT_FOUND';"
            f"}})();"
        )
        raw = _run_chrome_js(js, activate=True)
        if raw.startswith("ERR:"):
            return _format_chrome_err(raw)
        return (
            f"Highlighted '{q}' on the page."
            if raw == "FOUND"
            else f"I couldn't find '{q}' on this page."
        )

    if act in ("zoom_in", "zoom_out", "zoom_reset"):
        if sys.platform != "darwin":
            return "Chrome zoom control is currently supported on macOS."
        key = "=" if act == "zoom_in" else "-" if act == "zoom_out" else "0"
        script = (
            'tell application "Google Chrome" to activate\n'
            'tell application "System Events"\n'
            f'  keystroke "{key}" using command down\n'
            "end tell\n"
        )
        proc = macos_native._osascript(script, timeout=4)
        if proc.returncode != 0:
            return "Couldn't adjust Chrome zoom."
        label = {"zoom_in": "Zoomed in", "zoom_out": "Zoomed out", "zoom_reset": "Reset zoom"}[act]
        return f"{label} on Chrome."

    return f"Unknown Chrome navigation action '{action}'."


# -- Dispatcher ---------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "chrome_inspect_page":
        return inspect_page()
    if name == "chrome_type_text":
        return type_text_in_chrome(
            str(args.get("text") or ""),
            target=str(args.get("target") or ""),
            submit=bool(args.get("submit", False)),
        )
    if name == "chrome_smart_click":
        return smart_click(str(args.get("target") or ""))
    if name == "chrome_navigate":
        return navigate_chrome(
            str(args.get("action") or "reload"),
            query=str(args.get("query") or ""),
        )
    return f"Unknown browser AGI tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    if action == "chrome_submit_text":
        return str(
            type_text_in_chrome(
                str(args.get("text") or ""),
                target=str(args.get("target") or ""),
                submit=True,
                confirmed=True,
            )
        )
    return f"Unknown browser AGI action {action}"
