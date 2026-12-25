"""Moxa Proactive Autonomy Daemon & One-Command Routines Engine.

Provides:
1. Event-driven background polling (Calendar 15-min warnings, brand-new Google Classroom
   teacher announcements, and VIP WhatsApp unread alerts) with zero startup spam (seeds
   baselines on first poll), strict deduplication, and Focus/DND gating.
2. Parallel Morning Briefing (ThreadPoolExecutor across Weather, Calendar, Classroom,
   Gmail, and WhatsApp Web in ~1-2 s instead of sequential 8-10 s).
3. One-command autonomous workflows ("start study mode", "start coding mode",
   "morning routine", "end study mode").
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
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


TOOLS = [
    _fn(
        "run_routine",
        "Run a multi-step autonomous workflow in one command: "
        "'study' (Focus DND + break timer + quiet volume + open VS Code), "
        "'coding' (open VS Code + check active git branch/status), "
        "'morning' (fast parallel briefing: weather + calendar + Classroom + Gmail + WhatsApp), "
        "or 'end_focus' / 'break' (turn off Focus/DND).",
        {
            "routine": {
                "type": "string",
                "description": "'study', 'coding', 'morning', or 'end_focus'",
            },
            "minutes": {
                "type": "integer",
                "description": "Optional duration in minutes for study/focus mode (default 45)",
            },
            "folder": {
                "type": "string",
                "description": "Optional VS Code folder name for coding/study mode",
            },
            "topic": {
                "type": "string",
                "description": "Optional study topic to track on the topic stack (e.g. 'graphs', 'DBMS')",
            },
        },
        ["routine"],
    ),
    _fn(
        "proactive_alerts",
        "Check status or turn Moxa's proactive background alerts (Classroom, VIP WhatsApp, Calendar warnings) on or off.",
        {
            "action": {
                "type": "string",
                "description": "'status', 'enable', 'disable', or 'check_now'",
            }
        },
        ["action"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

_DAEMON_STARTED = False
_DAEMON_LOCK = threading.Lock()


def _proactive_enabled() -> bool:
    if os.environ.get("MOXA_PROACTIVE_ENABLED", "1").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return False
    return memory_engine.get_state("proactive_enabled", "1") == "1"


def _poll_interval() -> int:
    try:
        raw = int(os.environ.get("MOXA_PROACTIVE_INTERVAL", "300"))
    except ValueError:
        raw = 300
    return max(60, min(raw, 3600))


# -- proactive signal detectors (deduplicated, baseline-seeded, DND-aware) ---


def _load_seen_set(state_key: str) -> list[str]:
    raw = memory_engine.get_state(state_key, "")
    if not raw:
        return []
    try:
        data = json.loads(raw)
        return [str(x) for x in data] if isinstance(data, list) else []
    except json.JSONDecodeError:
        return [raw]


def _save_seen_set(state_key: str, items: list[str], *, max_items: int = 30) -> None:
    dedup = list(dict.fromkeys(items))[-max_items:]
    memory_engine.set_state(state_key, json.dumps(dedup))


def _check_upcoming_calendar_alert() -> list[str]:
    """Alert once per event when a Google Calendar event starts within 1-15 minutes."""
    if not os.environ.get("GOOGLE_CALENDAR_ICS", "").strip().startswith("https://"):
        return []
    alerts: list[str] = []
    try:
        import recurring_ical_events

        from moxa_persona.server import assistant_tools

        now = datetime.now().astimezone()
        end = now + timedelta(minutes=16)
        cal = assistant_tools._calendar()
        seen = _load_seen_set("seen_cal_alerts")
        seen_set = set(seen)
        changed = False
        for ev in recurring_ical_events.of(cal).between(now, end):
            dt = ev.get("DTSTART").dt
            if not isinstance(dt, datetime):
                continue
            start_dt = dt.astimezone()
            mins = int((start_dt - now).total_seconds() // 60)
            if not (1 <= mins <= 15):
                continue
            title = str(ev.get("SUMMARY", "Upcoming event")).strip()[:100]
            sig = f"{title}|{start_dt.strftime('%Y-%m-%d %H:%M')}"
            if sig in seen_set:
                continue
            seen.append(sig)
            seen_set.add(sig)
            changed = True
            alerts.append(f"Upcoming in {mins} minutes: {title}.")
        if changed:
            _save_seen_set("seen_cal_alerts", seen, max_items=30)
    except Exception as exc:
        logger.debug("Proactive calendar check skipped: %s", exc)
    return alerts


def _check_new_classroom_alert() -> list[str]:
    """Alert once when a brand-new unread Google Classroom teacher update arrives."""
    try:
        from moxa_persona.server import moxa_brain

        if not moxa_brain.gmail_configured():
            return []
        cls = moxa_brain.check_classroom(limit=6)
        updates = cls.get("updates") or []
        if not updates:
            return []
        sigs = [
            f"{u.get('teacher', '')}|{u.get('subject', '')}|{u.get('date', '')}"
            for u in updates
        ]
        seen = _load_seen_set("seen_classroom_sigs")
        if not seen:
            # First run: seed baseline with recent 6 items so old/archived notices never replay.
            _save_seen_set("seen_classroom_sigs", sigs, max_items=40)
            return []
        seen_set = set(seen)
        newest = updates[0]
        newest_sig = sigs[0]
        if newest_sig in seen_set or not newest.get("unread"):
            return []
        seen.append(newest_sig)
        _save_seen_set("seen_classroom_sigs", seen, max_items=40)
        teacher = redact(str(newest.get("teacher") or "A teacher")).strip()
        subj = redact(str(newest.get("subject") or "new announcement")).strip()[:100]
        return [f"New Google Classroom update from {teacher}: {subj}."]
    except Exception as exc:
        logger.debug("Proactive Classroom check skipped: %s", exc)
        return []


def _matches_vip(chat_name: str, vip_tokens: set[str]) -> bool:
    low = chat_name.strip().lower()
    if not low:
        return False
    for tok in vip_tokens:
        if len(tok) < 2:
            continue
        if low == tok or re.search(rf"\b{re.escape(tok)}\b", low):
            return True
    return False


def _check_vip_whatsapp_alert() -> list[str]:
    """Non-intrusive check for unread WhatsApp messages from VIP contacts (only if tab is open)."""
    vips = memory_engine.get_vip_contacts()
    if not vips:
        return []
    try:
        from moxa_persona.server import whatsapp_control

        data = whatsapp_control.fetch_updates(
            limit=8, unread_only=True, auto_open=False, activate=False
        )
        if data.get("error"):
            return []
        vip_tokens = {
            v["whatsapp_name"].strip().lower() for v in vips if v.get("whatsapp_name")
        } | {v["alias"].strip().lower() for v in vips if v.get("alias")}
        alerts: list[str] = []
        for chat in data.get("chats") or []:
            cname = str(chat.get("name") or "").strip()
            unread = int(chat.get("unread") or 0)
            if unread <= 0 or not cname:
                continue
            if not _matches_vip(cname, vip_tokens):
                continue
            low = cname.lower()
            prev = str(chat.get("preview") or "")[:80]
            sig = f"{cname}|{unread}|{prev}"
            state_key = f"seen_vip_wa_{re.sub(r'[^a-z0-9]+', '_', low)[:30]}"
            if memory_engine.get_state(state_key, "") == sig:
                continue
            memory_engine.set_state(state_key, sig)
            w = "message" if unread == 1 else "messages"
            snippet = f": {redact(prev)}" if prev else ""
            alerts.append(f"WhatsApp update from {cname} ({unread} unread {w}){snippet}.")
        return alerts[:2]
    except Exception as exc:
        logger.debug("Proactive WhatsApp VIP check skipped: %s", exc)
        return []


def run_proactive_tick(*, force: bool = False) -> list[str]:
    """Execute one lightweight proactive poll cycle. Returns any emitted alert strings."""
    if not force:
        if not _proactive_enabled() or memory_engine.is_dnd_active():
            return []
    alerts: list[str] = []
    alerts.extend(_check_upcoming_calendar_alert())
    alerts.extend(_check_new_classroom_alert())
    alerts.extend(_check_vip_whatsapp_alert())
    if alerts:
        from moxa_persona.server import assistant_tools, macos_native

        in_pytest = bool(os.environ.get("PYTEST_CURRENT_TEST"))
        for msg in alerts:
            assistant_tools.push_event("proactive", msg)
            if not in_pytest:
                macos_native.mac_notify("Moxa Alert", msg)
    return alerts


def _daemon_loop() -> None:
    # Brief initial delay so startup stays instant and never competes with Ollama warm-up
    time.sleep(20)
    backoff = 0
    while True:
        try:
            run_proactive_tick()
            backoff = 0
        except Exception as exc:
            logger.debug("Proactive daemon tick error: %s", exc)
            backoff = min(backoff + 60, 600)
        time.sleep(_poll_interval() + backoff)


def start() -> None:
    """Start the proactive background monitor & clipboard history watcher once (idempotent)."""
    global _DAEMON_STARTED
    with _DAEMON_LOCK:
        if _DAEMON_STARTED:
            return
        _DAEMON_STARTED = True
        threading.Thread(
            target=_daemon_loop, name="moxa-proactive-daemon", daemon=True
        ).start()
        try:
            from moxa_persona.server import macos_knowledge, macos_power

            macos_power.start_clipboard_watcher()
            macos_knowledge.ensure_index_fresh_async()
        except Exception:
            pass


# -- fast parallel morning briefing -------------------------------------------


def run_morning_brief_parallel(city: str = "") -> str:
    """Gather Weather + Calendar + Classroom + Gmail + WhatsApp concurrently (~1-2 s)."""
    from moxa_persona.server import assistant_tools, moxa_brain, whatsapp_control

    home_city = (
        city.strip()
        or os.environ.get("MOXA_HOME_CITY", os.environ.get("ULTRON_HOME_CITY", "")).strip()
        or "Dhaka"
    )

    def _job_weather() -> str:
        wx = moxa_brain.get_weather(home_city)
        if wx.get("error"):
            return ""
        now = wx.get("now") or {}
        today = wx.get("today") or {}
        return (
            f"Weather in {home_city}: {now.get('temp_c')}°C and {now.get('sky')}, "
            f"high {today.get('max_c')}°C."
        )

    def _job_calendar() -> str:
        if not os.environ.get("GOOGLE_CALENDAR_ICS", "").strip().startswith("https://"):
            return ""
        evs = assistant_tools.calendar_events("today", days=1)
        if not evs:
            return "No calendar events scheduled today."
        top = ", ".join(f"{e['title']} ({e['when']})" for e in evs[:3])
        return f"Today's schedule ({len(evs)}): {top}."

    def _job_classroom() -> str:
        if not moxa_brain.gmail_configured():
            return ""
        cls = moxa_brain.check_classroom(limit=2)
        unread = int(cls.get("unread_updates") or 0)
        updates = cls.get("updates") or []
        if unread <= 0:
            return ""
        top = updates[0] if updates else {}
        return (
            f"Google Classroom: {unread} unread updates, latest from "
            f"{redact(str(top.get('teacher') or 'a teacher'))} — "
            f"{redact(str(top.get('subject') or ''))[:70]}."
        )

    def _job_gmail() -> str:
        if not moxa_brain.gmail_configured():
            return ""
        box = moxa_brain.check_email(limit=2)
        unread = int(box.get("unread_total") or 0)
        msgs = box.get("messages") or []
        if unread <= 0:
            return "Gmail inbox has no unread emails."
        subj = redact(str(msgs[0].get("subject") or ""))[:70] if msgs else ""
        return f"Gmail: {unread} unread emails" + (f", latest: {subj}." if subj else ".")

    def _job_whatsapp() -> str:
        data = whatsapp_control.fetch_updates(
            limit=3, unread_only=True, auto_open=False, activate=False
        )
        if data.get("error"):
            return ""
        total = int(data.get("total_unread_messages") or 0)
        chats = int(data.get("unread_chats") or 0)
        if total <= 0:
            return ""
        return f"WhatsApp: {total} unread messages across {chats} chats."

    jobs = {
        "weather": _job_weather,
        "calendar": _job_calendar,
        "classroom": _job_classroom,
        "gmail": _job_gmail,
        "whatsapp": _job_whatsapp,
    }
    results: dict[str, str] = {}
    pool = ThreadPoolExecutor(max_workers=len(jobs))
    futs = {pool.submit(fn): key for key, fn in jobs.items()}
    try:
        for fut in as_completed(futs, timeout=6.0):
            key = futs[fut]
            try:
                val = fut.result()
                if val:
                    results[key] = val
            except Exception as exc:
                logger.debug("Morning brief %s failed: %s", key, exc)
    except Exception:
        pass
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    ordered = [
        results[k]
        for k in ("weather", "calendar", "classroom", "whatsapp", "gmail")
        if results.get(k)
    ]
    if not ordered:
        return "Good day! Everything looks quiet — no live updates could be fetched right now."
    return " ".join(ordered)


# -- one-command autonomous routines -----------------------------------------


def run_routine(
    routine: str,
    *,
    minutes: int = 45,
    folder: str = "",
    topic: str = "",
    conv: str = "voice",
) -> str:
    key = (routine or "").strip().lower()
    if key in ("study", "study mode", "focus", "focus mode", "deep work"):
        mins = max(5, min(int(minutes or 45), 240))
        from moxa_persona.server import (
            assistant_tools,
            companion_state,
            macos_power,
            vscode_coder,
        )

        focus_label = (topic or folder or "study session").strip()
        memory_engine.set_dnd(True, minutes=mins)
        memory_engine.set_state("last_routine", f"study ({mins}m)")
        assistant_tools.run(
            "set_reminder",
            {"in_minutes": mins, "text": f"Your {mins}-minute study session is done — time for a break"},
            f"remind me in {mins} minutes",
        )
        try:
            macos_power.manage_timer("start", minutes=mins, label=f"Study: {focus_label[:24]}")
        except Exception:
            pass
        assistant_tools.run(
            "media_control", {"action": "set_volume", "level": 25}, "set volume to 25"
        )
        vscode_coder.run("vscode_open", {"folder": folder}, "open vs code")
        if not os.environ.get("PYTEST_CURRENT_TEST"):
            try:
                from moxa_persona.server import macos_native

                macos_native.window_manage("switch", "Notes")
            except Exception:
                pass
        companion_state.update_user_state(
            mood="focused",
            mood_confirmed=True,
            current_focus=f"Studying {focus_label}",
        )
        companion_state.push_topic(
            conv,
            focus_label,
            mode="study",
            detail=f"{mins}-minute focus block",
        )
        return (
            f"Study mode started for {mins} minutes on {focus_label}: Focus DND enabled, "
            "timer running, volume lowered to 25%, and workspace ready."
        )

    if key in ("coding", "coding mode", "code", "dev", "dev mode"):
        from moxa_persona.server import companion_state, vscode_coder, workspace_intel

        memory_engine.set_state("last_routine", "coding")
        open_msg = str(vscode_coder.run("vscode_open", {"folder": folder}, "open vs code"))
        git_msg = workspace_intel.git_status_summary(repo=folder, quiet_if_not_repo=True)
        companion_state.push_topic(
            conv,
            folder.strip() or "coding workspace",
            mode="coding",
            detail="VS Code session",
        )
        return f"Coding mode ready. {open_msg}" + (f" {git_msg}" if git_msg else "")

    if key in ("morning", "morning brief", "morning briefing", "morning routine", "daily brief"):
        memory_engine.set_state("last_routine", "morning")
        return run_morning_brief_parallel()

    if key in ("end_focus", "end focus", "end_study", "end study", "stop study", "stop focus", "break"):
        from moxa_persona.server import companion_state, macos_power

        memory_engine.set_state("last_routine", "")
        try:
            macos_power.manage_timer("cancel", label="Study")
        except Exception:
            pass
        top = companion_state.current_topic(conv)
        if top and top.get("mode") == "study":
            companion_state.pop_topic(conv)
        companion_state.update_user_state(mood="relaxed", mood_confirmed=True)
        return memory_engine.set_dnd(False)

    return (
        f"I don't recognize the routine '{routine}'. Try 'study', 'coding', 'morning', or 'end_focus'."
    )


# -- dispatcher ---------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "run_routine":
        return run_routine(
            str(args.get("routine") or "study"),
            minutes=int(args.get("minutes") or 45),
            folder=str(args.get("folder") or ""),
            topic=str(args.get("topic") or ""),
            conv=str(args.get("_conv") or "voice"),
        )

    if name == "proactive_alerts":
        action = str(args.get("action") or "status").strip().lower()
        if action in ("enable", "on", "start"):
            memory_engine.set_state("proactive_enabled", "1")
            memory_engine.set_dnd(False)
            return "Proactive background alerts are enabled for Calendar, Classroom, and VIP WhatsApp contacts."
        if action in ("disable", "off", "stop", "pause"):
            memory_engine.set_state("proactive_enabled", "0")
            return "Proactive background alerts are turned off."
        if action in ("check_now", "check", "poll"):
            alerts = run_proactive_tick(force=True)
            if not alerts:
                return "Checked Calendar, Classroom, and VIP WhatsApp — no new urgent alerts."
            return " ".join(alerts)
        state = "ON" if _proactive_enabled() else "OFF"
        dnd = " (paused by Focus/DND)" if memory_engine.is_dnd_active() else ""
        vips = len(memory_engine.get_vip_contacts())
        return (
            f"Proactive alerts are {state}{dnd}, checking every {_poll_interval() // 60} minutes "
            f"with {vips} VIP contact{'s' if vips != 1 else ''}."
        )

    return f"Unknown autonomy tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    return f"Unknown autonomy action {action}"
