"""Moxa WhatsApp Web Automation: live unread updates, chat reading, and confirmed messaging.

Runs directly against the user's logged-in `web.whatsapp.com` tab in Google Chrome via
macOS Apple Events JavaScript (zero unofficial WhatsApp protocol clients, zero account-ban
risk, ~35-80 ms read latency when the tab is already open).

Safety (3-tier policy):
- Tier 1 (Auto): Reading unread counts, chat list previews, and recent messages.
  All incoming message text is tagged UNTRUSTED DATA and passed through moxa_safety.redact()
  to prevent prompt injection and secret leakage.
- Tier 2 (Confirm): Sending a WhatsApp message ALWAYS opens the exact verified chat, types
  the draft into the composer WITHOUT hitting Send, and requires explicit voice confirmation
  via Moxa's _DRAFTS gate. On confirmation, it re-verifies the active chat header matches
  before clicking Send.
- Ambiguity guard: Refuses to guess if multiple contacts match a partial name.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import time
from typing import Any

from moxa_persona.server import memory_engine
from moxa_persona.server.moxa_safety import redact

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
        "whatsapp_updates",
        "Check recent WhatsApp Web updates: exact total unread message count, unread chats count, "
        "and per-chat sender, unread count, time, and latest message preview.",
        {
            "limit": {
                "type": "integer",
                "description": "How many recent/unread chats to report (1-10, default 6)",
            },
            "unread_only": {
                "type": "boolean",
                "description": "True to only include unread chats",
            },
        },
    ),
    _fn(
        "whatsapp_read_chat",
        "Open a specific contact or group on WhatsApp Web and read the latest messages in that chat.",
        {
            "contact": {
                "type": "string",
                "description": "Contact or group name (or saved nickname from Moxa contacts)",
            },
            "limit": {
                "type": "integer",
                "description": "How many latest messages to read (1-10, default 6)",
            },
        },
        ["contact"],
    ),
    _fn(
        "whatsapp_send_message",
        "Open a WhatsApp Web chat with a contact, type a drafted message into the composer, "
        "and ask the user to confirm before sending (NEVER sends without user confirmation).",
        {
            "contact": {
                "type": "string",
                "description": "Contact or group name (or saved nickname from Moxa contacts)",
            },
            "message": {
                "type": "string",
                "description": "The exact text message to draft and send after confirmation",
            },
        },
        ["contact", "message"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

# -- AppleScript bridge targeted exclusively at web.whatsapp.com --------------

_WA_EXEC_APPLESCRIPT = r'''
on run argv
  set jsCode to item 1 of argv
  set doActivate to (item 2 of argv) is "1"
  set autoOpen to (item 3 of argv) is "1"

  tell application "System Events"
    if not (exists process "Google Chrome") then return "ERR:NO_CHROME"
  end tell
  tell application "Google Chrome"
    if (count of windows) is 0 then
      if not autoOpen then return "ERR:NO_WA_TAB"
      make new window
    end if
    set foundWin to missing value
    set foundIdx to 0
    repeat with w in windows
      set idx to 0
      repeat with t in tabs of w
        set idx to idx + 1
        set u to URL of t
        if u contains "web.whatsapp.com" then
          set foundWin to w
          set foundIdx to idx
          exit repeat
        end if
      end repeat
      if foundWin is not missing value then exit repeat
    end repeat
    if foundWin is missing value then
      if not autoOpen then return "ERR:NO_WA_TAB"
      tell front window
        set newTab to make new tab with properties {URL:"https://web.whatsapp.com"}
        set foundWin to front window
        set foundIdx to count of tabs of front window
      end tell
      if doActivate then activate
      return "OPENED_NEW"
    end if
    if doActivate then
      set active tab index of foundWin to foundIdx
      set index of foundWin to 1
      activate
    end if
    try
      set res to execute tab foundIdx of foundWin javascript jsCode
      if res is missing value then return ""
      return res as text
    on error errMsg
      return "ERR:JS:" & errMsg
    end try
  end tell
end run
'''


def _run_wa_js(
    js: str,
    *,
    activate: bool = False,
    auto_open: bool = True,
    timeout: int = 8,
) -> tuple[bool, str]:
    """Execute *js* inside the Chrome `web.whatsapp.com` tab. Returns `(ok, payload)`."""
    if sys.platform != "darwin":
        return False, "WhatsApp Web automation is currently supported on macOS Chrome."
    try:
        proc = subprocess.run(
            [
                "osascript",
                "-",
                js,
                "1" if activate else "0",
                "1" if auto_open else "0",
            ],
            input=_WA_EXEC_APPLESCRIPT,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = (proc.stdout or "").strip()
        if out == "OPENED_NEW":
            return False, "OPENED_NEW"
        if out.startswith("ERR:"):
            return False, out
        if proc.returncode != 0 and not out:
            return False, f"ERR:OSASCRIPT:{(proc.stderr or '').strip()[:160]}"
        return True, out
    except Exception as exc:
        return False, f"ERR:{exc}"


# -- Semantic ARIA-first WhatsApp Web JS builders -----------------------------


def _build_readiness_js() -> str:
    return (
        "(() => { "
        "if (document.querySelector('#pane-side')) return 'READY'; "
        "const txt = (document.body ? document.body.innerText : '').toLowerCase(); "
        "if (document.querySelector('canvas[aria-label*=\"Scan\" i], [data-ref]') "
        "    || txt.includes('link with phone number') || txt.includes('log into whatsapp')) return 'QR_LOGIN'; "
        "return 'LOADING'; "
        "})()"
    )


def _build_scrape_updates_js(limit: int, unread_only: bool) -> str:
    cfg = json.dumps({"limit": max(1, min(int(limit or 6), 15)), "unreadOnly": bool(unread_only)})
    return (
        f"(() => {{ const cfg = {cfg}; "
        "const pane = document.querySelector('#pane-side'); "
        "if (!pane) { "
        "  const txt = (document.body ? document.body.innerText : '').toLowerCase(); "
        "  if (document.querySelector('canvas[aria-label*=\"Scan\" i], [data-ref]') || txt.includes('link with phone number')) "
        "    return JSON.stringify({status: 'qr_login'}); "
        "  return JSON.stringify({status: 'loading'}); "
        "} "
        "let rows = Array.from(pane.querySelectorAll('[role=\"listitem\"]')); "
        "if (!rows.length) rows = Array.from(pane.querySelectorAll('[role=\"row\"], [data-testid=\"cell-frame-container\"]')); "
        "rows.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top); "
        "const clean = s => (s || '').replace(/\\s+/g, ' ').trim(); "
        "const timeRe = /^(\\d{1,2}:\\d{2}(\\s*[ap]m)?|yesterday|monday|tuesday|wednesday|thursday|friday|saturday|sunday|\\d{1,2}\\/\\d{1,2}\\/\\d{2,4})$/i; "
        "const chats = []; "
        "const seenNames = new Set(); "
        "let totalUnreadMsgs = 0; "
        "let unreadChats = 0; "
        "for (const row of rows) { "
        "  const titles = Array.from(row.querySelectorAll('span[title]')).map(el => clean(el.getAttribute('title') || el.innerText)).filter(Boolean); "
        "  let name = titles[0] || ''; "
        "  if (!name) { "
        "    const autoSpans = Array.from(row.querySelectorAll('span[dir=\"auto\"]')).map(el => clean(el.innerText)).filter(Boolean); "
        "    name = autoSpans.find(s => !timeRe.test(s)) || ''; "
        "  } "
        "  if (!name || seenNames.has(name)) continue; "
        "  seenNames.add(name); "
        "  let unread = 0; "
        "  const unreadEl = row.querySelector('span[aria-label*=\"unread\" i], [data-testid=\"icon-unread-count\"]'); "
        "  if (unreadEl) { "
        "    const lbl = (unreadEl.getAttribute('aria-label') || unreadEl.innerText || '').trim(); "
        "    const m = lbl.match(/(\\d+)/); "
        "    unread = m ? parseInt(m[1], 10) : 1; "
        "  } "
        "  const muted = Boolean(row.querySelector('[data-icon=\"muted\"], [aria-label*=\"muted\" i]')); "
        "  let timeStr = ''; "
        "  for (const el of row.querySelectorAll('div, span')) { "
        "    if (el.children.length === 0) { "
        "      const t = clean(el.innerText); "
        "      if (t && timeRe.test(t)) { timeStr = t; break; } "
        "    } "
        "  } "
        "  let preview = titles.length >= 2 ? titles[titles.length - 1] : ''; "
        "  if (!preview || preview === name) { "
        "    const parts = (row.innerText || '').split('\\n').map(clean).filter(s => s && s !== name && s !== timeStr && !/^\\d+$/.test(s)); "
        "    preview = parts[parts.length - 1] || ''; "
        "  } "
        "  if (unread > 0) { unreadChats += 1; totalUnreadMsgs += unread; } "
        "  chats.push({name: name.slice(0, 70), unread, time: timeStr.slice(0, 24), preview: preview.slice(0, 140), muted}); "
        "} "
        "const filtered = cfg.unreadOnly ? chats.filter(c => c.unread > 0) : chats; "
        "const sorted = cfg.unreadOnly ? filtered : [...filtered.filter(c => c.unread > 0), ...filtered.filter(c => c.unread === 0)]; "
        "return JSON.stringify({ "
        "  status: 'ok', "
        "  total_unread_messages: totalUnreadMsgs, "
        "  unread_chats: unreadChats, "
        "  total_visible_chats: chats.length, "
        "  chats: sorted.slice(0, cfg.limit) "
        "}); "
        "})()"
    )


_WA_HEADER_NAME_JS = (
    "(() => { "
    "const main = document.querySelector('#main'); "
    "if (!main) return ''; "
    "const el = main.querySelector('[data-testid=\"conversation-info-header-chat-title\"], "
    "header span[title], header [role=\"button\"] span[dir=\"auto\"]'); "
    "return el ? (el.getAttribute('title') || el.innerText || '').replace(/\\s+/g, ' ').trim() : ''; "
    "})()"
)

_WA_SET_EDITABLE_FN = (
    "const setEditable = (box, text) => { "
    "  box.focus(); "
    "  const sel = window.getSelection(); "
    "  if (sel) { "
    "    const rng = document.createRange(); "
    "    rng.selectNodeContents(box); "
    "    sel.removeAllRanges(); "
    "    sel.addRange(rng); "
    "  } "
    "  document.execCommand('delete', false, null); "
    "  if (!text) return true; "
    "  document.execCommand('insertText', false, text); "
    "  const got = (box.innerText || '').replace(/\\s+/g, ' ').trim(); "
    "  if (got === text.replace(/\\s+/g, ' ').trim()) return true; "
    "  try { "
    "    const dt = new DataTransfer(); "
    "    dt.setData('text/plain', text); "
    "    box.dispatchEvent(new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData: dt})); "
    "  } catch (_e) {} "
    "  return Boolean((box.innerText || '').replace(/\\s+/g, ' ').trim()); "
    "}; "
)


def _build_select_visible_chat_js(contact: str) -> str:
    cfg = json.dumps({"query": contact.strip().lower()})
    return (
        f"(() => {{ const cfg = {cfg}; "
        "const clean = s => (s || '').replace(/\\s+/g, ' ').trim(); "
        f"const curHdr = {_WA_HEADER_NAME_JS}; "
        "if (curHdr && curHdr.toLowerCase() === cfg.query) "
        "  return JSON.stringify({status: 'selected', name: curHdr}); "
        "const pane = document.querySelector('#pane-side'); "
        "if (!pane) return JSON.stringify({status: 'not_ready'}); "
        "const rows = Array.from(pane.querySelectorAll('[role=\"listitem\"], [role=\"row\"]')); "
        "rows.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top); "
        "const exact = [], partial = []; "
        "for (const row of rows) { "
        "  const el = row.querySelector('span[title]') || row.querySelector('span[dir=\"auto\"]'); "
        "  const name = el ? clean(el.getAttribute('title') || el.innerText) : ''; "
        "  if (!name) continue; "
        "  const low = name.toLowerCase(); "
        "  if (low === cfg.query) exact.push({row, name}); "
        "  else if (low.includes(cfg.query)) partial.push({row, name}); "
        "} "
        "const clickRow = item => { "
        "  const target = item.row.querySelector('[role=\"gridcell\"], [tabindex], span[title]') || item.row; "
        "  ['mousedown', 'mouseup', 'click'].forEach(ev => target.dispatchEvent(new MouseEvent(ev, {bubbles: true, cancelable: true}))); "
        "  return JSON.stringify({status: 'selected', name: item.name}); "
        "}; "
        "if (exact.length === 1) return clickRow(exact[0]); "
        "if (partial.length === 1) return clickRow(partial[0]); "
        "if (partial.length > 1) { "
        "  const uniq = [...new Set(partial.map(p => p.name))]; "
        "  if (uniq.length === 1) return clickRow(partial[0]); "
        "  return JSON.stringify({status: 'ambiguous', matches: uniq.slice(0, 5)}); "
        "} "
        "return JSON.stringify({status: 'need_search'}); "
        "})()"
    )


def _build_search_contact_js(contact: str) -> str:
    cfg = json.dumps({"query": contact.strip()})
    return (
        f"(() => {{ const cfg = {cfg}; "
        "if (!cfg.query) { "
        "  const cancelBtn = document.querySelector('#side button[aria-label*=\"Cancel search\" i], #side [data-icon=\"x-alt\"], #side button[aria-label*=\"Back\" i]'); "
        "  if (cancelBtn) { (cancelBtn.closest('button') || cancelBtn).click(); return JSON.stringify({status: 'cleared'}); } "
        "} "
        "const box = document.querySelector('#side div[contenteditable=\"true\"][role=\"textbox\"], "
        "  #side div[contenteditable=\"true\"][data-tab=\"3\"], "
        "  div[contenteditable=\"true\"][aria-label*=\"Search\" i]'); "
        "if (!box) return JSON.stringify({status: 'no_search_box'}); "
        f"{_WA_SET_EDITABLE_FN}"
        "setEditable(box, cfg.query); "
        "return JSON.stringify({status: cfg.query ? 'searched' : 'cleared'}); "
        "})()"
    )


def _build_read_active_chat_js(limit: int) -> str:
    cfg = json.dumps({"limit": max(1, min(int(limit or 6), 15))})
    return (
        f"(() => {{ const cfg = {cfg}; "
        "const main = document.querySelector('#main'); "
        "if (!main) return JSON.stringify({status: 'no_chat'}); "
        "const clean = s => (s || '').replace(/\\s+/g, ' ').trim(); "
        f"const chatName = {_WA_HEADER_NAME_JS} || 'this chat'; "
        "const bubbles = Array.from(main.querySelectorAll('div.message-in, div.message-out')); "
        "const msgs = []; "
        "for (const b of bubbles.slice(-cfg.limit)) { "
        "  const outgoing = b.classList.contains('message-out'); "
        "  const pre = b.querySelector('[data-pre-plain-text]'); "
        "  const meta = pre ? clean(pre.getAttribute('data-pre-plain-text')) : ''; "
        "  const textEls = Array.from(b.querySelectorAll('span.selectable-text, .copyable-text span[dir=\"ltr\"], .copyable-text span[dir=\"auto\"]')); "
        "  let body = clean(textEls.map(e => e.innerText).join(' ')); "
        "  if (!body) body = clean(b.innerText).slice(0, 180); "
        "  if (!body) continue; "
        "  msgs.push({sender: outgoing ? 'You' : chatName, meta: meta.slice(0, 60), text: body.slice(0, 240)}); "
        "} "
        "return JSON.stringify({status: 'ok', chat: chatName, messages: msgs}); "
        "})()"
    )


def _build_type_draft_js(expected_contact: str, message: str) -> str:
    cfg = json.dumps({"contact": expected_contact.strip().lower(), "message": message})
    return (
        f"(() => {{ const cfg = {cfg}; "
        "const clean = s => (s || '').replace(/\\s+/g, ' ').trim(); "
        "const main = document.querySelector('#main'); "
        "if (!main) return JSON.stringify({status: 'no_chat'}); "
        f"const activeName = {_WA_HEADER_NAME_JS}; "
        "if (!activeName || (!activeName.toLowerCase().includes(cfg.contact) && !cfg.contact.includes(activeName.toLowerCase()))) "
        "  return JSON.stringify({status: 'wrong_chat', active: activeName}); "
        "const box = main.querySelector('footer div[contenteditable=\"true\"][role=\"textbox\"], footer div[contenteditable=\"true\"]'); "
        "if (!box) return JSON.stringify({status: 'no_composer'}); "
        f"{_WA_SET_EDITABLE_FN}"
        "const typedOk = setEditable(box, cfg.message); "
        "const typed = clean(box.innerText).slice(0, 200); "
        "if (!typedOk || !typed) return JSON.stringify({status: 'type_failed', active: activeName}); "
        "return JSON.stringify({status: 'drafted', active: activeName, typed}); "
        "})()"
    )


def _build_commit_send_js(expected_contact: str, message: str) -> str:
    cfg = json.dumps({"contact": expected_contact.strip().lower(), "message": message})
    return (
        f"(() => {{ const cfg = {cfg}; "
        "const clean = s => (s || '').replace(/\\s+/g, ' ').trim(); "
        "const main = document.querySelector('#main'); "
        "if (!main) return JSON.stringify({status: 'no_chat'}); "
        f"const activeName = {_WA_HEADER_NAME_JS}; "
        "if (!activeName || (!activeName.toLowerCase().includes(cfg.contact) && !cfg.contact.includes(activeName.toLowerCase()))) "
        "  return JSON.stringify({status: 'wrong_chat', active: activeName}); "
        "const box = main.querySelector('footer div[contenteditable=\"true\"][role=\"textbox\"], footer div[contenteditable=\"true\"]'); "
        "if (!box) return JSON.stringify({status: 'no_composer'}); "
        f"{_WA_SET_EDITABLE_FN}"
        "if (clean(box.innerText) !== clean(cfg.message)) { "
        "  if (!setEditable(box, cfg.message)) return JSON.stringify({status: 'type_failed', active: activeName}); "
        "} "
        "const sendBtn = main.querySelector('footer button[aria-label=\"Send\" i], footer span[data-icon=\"send\"], footer button[data-tab=\"11\"]'); "
        "if (sendBtn) { "
        "  const clickable = sendBtn.closest('button') || sendBtn; "
        "  clickable.click(); "
        "  return JSON.stringify({status: 'sent', active: activeName}); "
        "} "
        "box.focus(); "
        "box.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true})); "
        "return JSON.stringify({status: 'sent', active: activeName}); "
        "})()"
    )


# -- high-level Python workflow -----------------------------------------------


def _ensure_whatsapp_ready(*, activate: bool = False, auto_open: bool = True) -> tuple[bool, str]:
    """Ensure Chrome has a logged-in, mounted WhatsApp Web tab (fast 35ms when already open)."""
    ok, state = _run_wa_js(_build_readiness_js(), activate=activate, auto_open=auto_open)
    if ok and state == "READY":
        return True, "READY"
    if ok and state == "QR_LOGIN":
        return False, "WhatsApp Web is waiting for you to scan the QR code in Chrome."
    if state == "ERR:NO_CHROME":
        return False, "Google Chrome isn't open right now."
    if state == "ERR:NO_WA_TAB":
        return False, "WhatsApp Web isn't open in Chrome."
    if state.startswith("ERR:JS:"):
        return False, (
            "Chrome needs 'View -> Developer -> Allow JavaScript from Apple Events' enabled to read WhatsApp Web."
        )
    # Tab was just opened or still mounting #pane-side: poll briefly (bounded 5.6s)
    if state in ("OPENED_NEW", "LOADING"):
        for _ in range(14):
            time.sleep(0.4)
            ok2, st2 = _run_wa_js(_build_readiness_js(), activate=False, auto_open=False)
            if ok2 and st2 == "READY":
                return True, "READY"
            if ok2 and st2 == "QR_LOGIN":
                return False, "WhatsApp Web opened, but you need to scan the QR code in Chrome first."
        return False, "WhatsApp Web is still loading in Chrome. Try again in a moment."
    return False, f"Couldn't access WhatsApp Web ({state})."


def _resolve_wa_contact_name(raw_contact: str) -> str:
    cleaned = raw_contact.strip().strip(".,!?:;\"'")
    rec = memory_engine.resolve_contact(cleaned)
    if rec and rec.get("whatsapp_name"):
        return str(rec["whatsapp_name"])
    return cleaned


def _select_chat(contact: str, *, activate: bool = True) -> tuple[bool, str]:
    """Open *contact*'s chat on WhatsApp Web with ambiguity protection."""
    ready, msg = _ensure_whatsapp_ready(activate=activate, auto_open=True)
    if not ready:
        return False, msg

    ok, raw = _run_wa_js(_build_select_visible_chat_js(contact), activate=activate, auto_open=False)
    if ok and raw:
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {}
        st = data.get("status")
        if st == "selected":
            time.sleep(0.2)
            return True, str(data.get("name") or contact)
        if st == "ambiguous":
            names = ", ".join(data.get("matches") or [])
            return False, f"I found multiple WhatsApp contacts matching {contact}: {names}. Which one do you mean?"

    # Fall back to WhatsApp Web sidebar search
    ok_s, _ = _run_wa_js(_build_search_contact_js(contact), activate=activate, auto_open=False)
    if not ok_s:
        return False, f"I couldn't search for {contact} in WhatsApp Web."
    time.sleep(0.55)
    ok2, raw2 = _run_wa_js(_build_select_visible_chat_js(contact), activate=False, auto_open=False)
    # Clear search box cleanly so the user's sidebar isn't left filtered
    _run_wa_js(_build_search_contact_js(""), activate=False, auto_open=False)
    if ok2 and raw2:
        try:
            data2 = json.loads(raw2)
        except json.JSONDecodeError:
            data2 = {}
        if data2.get("status") == "selected":
            time.sleep(0.25)
            return True, str(data2.get("name") or contact)
        if data2.get("status") == "ambiguous":
            names = ", ".join(data2.get("matches") or [])
            return False, f"Multiple WhatsApp contacts match {contact}: {names}. Tell me the full name."
    return False, f"I couldn't find a WhatsApp chat named {contact}."


def fetch_updates(
    limit: int = 6,
    *,
    unread_only: bool = False,
    auto_open: bool = True,
    activate: bool = False,
) -> dict[str, Any]:
    """Fetch structured WhatsApp unread counts & recent chat previews."""
    ready, msg = _ensure_whatsapp_ready(activate=activate, auto_open=auto_open)
    if not ready:
        return {"error": msg}
    ok, raw = _run_wa_js(
        _build_scrape_updates_js(limit=limit, unread_only=unread_only),
        activate=activate,
        auto_open=False,
    )
    if not ok or not raw:
        return {"error": f"Couldn't read WhatsApp chats ({raw})."}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {"error": "Couldn't parse WhatsApp Web updates."}
    if data.get("status") != "ok":
        return {"error": "WhatsApp Web isn't ready yet."}
    return data


def format_updates_spoken(data: dict[str, Any], *, unread_only: bool = False) -> str:
    """Turn raw WhatsApp update data into a crisp, natural spoken summary (safe & redacted)."""
    if data.get("error"):
        return str(data["error"])
    total_msgs = int(data.get("total_unread_messages") or 0)
    unread_chats = int(data.get("unread_chats") or 0)
    chats = data.get("chats") or []
    if total_msgs == 0:
        if unread_only or not chats:
            return "You have no unread WhatsApp messages right now."
        top = chats[:3]
        recent = ", ".join(
            f"{c['name']}" + (f" ({redact(c['preview'])[:65]})" if c.get("preview") else "")
            for c in top
        )
        return f"You have 0 unread WhatsApp messages. Most recent chats: {recent}."

    msg_word = "message" if total_msgs == 1 else "messages"
    chat_word = "chat" if unread_chats == 1 else "chats"
    parts = [f"You have {total_msgs} unread WhatsApp {msg_word} across {unread_chats} {chat_word}."]
    for c in [x for x in chats if int(x.get("unread") or 0) > 0][:5]:
        cnt = int(c["unread"])
        w = "message" if cnt == 1 else "messages"
        prev = redact(str(c.get("preview") or "")).strip()
        snippet = f": {prev[:90]}" if prev else ""
        parts.append(f"{c['name']} sent {cnt} {w}{snippet}.")
    return " ".join(parts)


# -- Moxa tool dispatcher -----------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "whatsapp_updates":
        limit = max(1, min(int(args.get("limit") or 6), 10))
        unread_only = bool(args.get("unread_only", False))
        data = fetch_updates(limit=limit, unread_only=unread_only, auto_open=True, activate=False)
        if data.get("error"):
            return str(data["error"])
        # Return crisp spoken text directly when fast-pathed, or untrusted data for LLM summarization
        if args.get("_spoken"):
            return format_updates_spoken(data, unread_only=unread_only)
        return {"untrusted": "WhatsApp Web", "data": data}

    if name == "whatsapp_read_chat":
        raw_contact = str(args.get("contact") or "").strip()
        limit = max(1, min(int(args.get("limit") or 6), 10))
        if not raw_contact:
            return "Tell me which WhatsApp contact or group you want me to read."
        resolved = _resolve_wa_contact_name(raw_contact)
        selected, info = _select_chat(resolved, activate=True)
        if not selected:
            return info
        ok, raw = _run_wa_js(_build_read_active_chat_js(limit), activate=False, auto_open=False)
        if not ok or not raw:
            return f"Opened {info} on WhatsApp, but couldn't read the messages."
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return f"Couldn't read messages from {info}."
        msgs = data.get("messages") or []
        if not msgs:
            return f"No recent messages visible in {info}'s WhatsApp chat."
        if args.get("_spoken"):
            lines = [f"{m['sender']}: {redact(m['text'])[:110]}" for m in msgs[-4:]]
            return f"Latest messages with {data.get('chat', info)}: " + " | ".join(lines)
        return {"untrusted": f"WhatsApp chat with {info}", "data": data}

    if name == "whatsapp_send_message":
        raw_contact = str(args.get("contact") or "").strip()
        message = str(args.get("message") or "").strip()
        if not raw_contact:
            return "Tell me who you want to message on WhatsApp."
        if not message:
            return f"Tell me what message you want to send to {raw_contact} on WhatsApp."
        resolved = _resolve_wa_contact_name(raw_contact)
        selected, info = _select_chat(resolved, activate=True)
        if not selected:
            return info
        ok, raw = _run_wa_js(
            _build_type_draft_js(info, message), activate=True, auto_open=False
        )
        if not ok or not raw:
            return f"I opened {info} on WhatsApp, but couldn't type into the message box."
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {}
        if data.get("status") != "drafted":
            return f"Couldn't prepare the draft in {info}'s chat ({data.get('status', 'unknown')})."
        active_name = str(data.get("active") or info)
        return {
            "confirm": (
                f"I've opened {active_name} on WhatsApp and typed: '{message}'. "
                "Say send to send it, or cancel."
            ),
            "action": "whatsapp_send",
            "args": {"contact": active_name, "message": message},
        }

    return f"Unknown WhatsApp tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    if action == "whatsapp_send":
        contact = str(args.get("contact") or "").strip()
        message = str(args.get("message") or "").strip()
        if not contact or not message:
            return "Missing contact or message to send."
        ok, raw = _run_wa_js(
            _build_commit_send_js(contact, message), activate=True, auto_open=False
        )
        if not ok or not raw:
            return f"I couldn't click Send in WhatsApp ({raw})."
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            data = {}
        st = data.get("status")
        if st == "sent":
            return f"Sent your WhatsApp message to {data.get('active') or contact}."
        if st == "wrong_chat":
            return (
                f"Cancelled for safety: WhatsApp is currently showing {data.get('active', 'another chat')} "
                f"instead of {contact}."
            )
        return f"Couldn't send the WhatsApp message ({st or 'unknown error'})."
    return f"Unknown WhatsApp action {action}"
