"""Moxa Companion State, Layered Memory, Ask-First Mood, Daily Check-Ins & Topic Stack.

Externalizes remembering, planning, mood tracking, and context-shift tracking outside
the 4B local model so Moxa feels genuinely personal, calm, and consistent at <5 ms
state-access latency.

Components:
1. User State File (~/.moxa/user_state.json): compact living snapshot read before every
   reply (mood, reply_style, sleep_note, worried_about, current_focus, next_exam_summary).
2. Layered Memory (SQLite WAL):
   - facts: durable personal truths (courses, preferences, goals)
   - events: timestamped episodes ("had DBMS viva yesterday", "slept 4 hours")
   - open_loops: gentle follow-ups ("How did the viva go?") with anti-nagging cooldowns
3. Ask-First Mood Awareness: detects cues, asks once before assuming, adapts reply tone.
4. Daily Check-Ins (Morning Plan & Night Review): 1 question at a time, "not now" exits.
5. Topic Stack: pauses active study/coding topics on side commands and offers to return.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from moxa_persona.core.paths import get_config_dir
from moxa_persona.server import moxa_safety
from moxa_persona.server.moxa_safety import _lock, db, looks_secret, redact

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
_N = {"type": "number"}

TOOLS = [
    _fn(
        "companion_memory",
        "Store, list, or resolve layered personal memory: 'fact' (durable info like courses), "
        "'event' (recent happening like yesterday's exam), or 'open_loop' (follow-up question "
        "to ask later like 'How did the viva go?').",
        {
            "action": {
                "type": "string",
                "description": "'add', 'list', or 'resolve_loop'",
            },
            "layer": {
                "type": "string",
                "description": "'fact', 'event', 'open_loop', or 'all'",
            },
            "content": {"type": "string", "description": "Memory text or follow-up question"},
            "subject": {"type": "string", "description": "Optional topic/course tag"},
            "due_hours": {
                "type": "number",
                "description": "Hours from now before surfacing an open loop (default 0)",
            },
        },
        ["action"],
    ),
    _fn(
        "companion_user_state",
        "Read or update Moxa's compact user state file (mood, reply style, sleep note, "
        "worried subject, current focus).",
        {
            "action": {"type": "string", "description": "'read' or 'update'"},
            "mood": {
                "type": "string",
                "description": "'neutral', 'tired', 'stressed', 'relaxed', 'focused', or 'upbeat'",
            },
            "sleep_note": _S,
            "worried_about": _S,
            "current_focus": _S,
        },
        ["action"],
    ),
    _fn(
        "daily_checkin",
        "Start a short 1-question-at-a-time morning plan or night review check-in.",
        {
            "kind": {
                "type": "string",
                "description": "'morning' or 'night'",
            }
        },
        ["kind"],
    ),
    _fn(
        "topic_stack_control",
        "Inspect, push, resume, or drop paused topics on Moxa's conversation topic stack.",
        {
            "action": {
                "type": "string",
                "description": "'status', 'push', 'resume', or 'drop'",
            },
            "topic": _S,
            "mode": {
                "type": "string",
                "description": "'study', 'quiz', 'feynman', 'coding', or 'chat'",
            },
        },
        ["action"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

# -- User State File (~/.moxa/user_state.json) -------------------------------

_STATE_LOCK = threading.Lock()
_SCHEMA_DB_PATH: Any = None
USER_STATE_PATH: Path | None = None  # Tests can monkeypatch this path directly

_MOOD_STYLE_MAP: dict[str, str] = {
    "tired": "calm_short",
    "stressed": "calm_short",
    "anxious": "calm_short",
    "worried": "calm_short",
    "overwhelmed": "calm_short",
    "relaxed": "playful",
    "upbeat": "playful",
    "happy": "playful",
    "focused": "socratic",
    "studying": "socratic",
    "neutral": "balanced",
}

_STYLE_DIRECTIVES: dict[str, str] = {
    "calm_short": (
        "Tone: calm, warm, and reassuring. Keep replies ultra-short (1-2 gentle sentences, zero pressure)."
    ),
    "playful": (
        "Tone: light, friendly, and gently playful. Keep replies crisp (2-3 spoken sentences)."
    ),
    "socratic": (
        "Tone: clear, focused study partner. Give crisp 2-3 sentence explanations and end with a short check-in."
    ),
    "balanced": (
        "Tone: warm, concise companion. Keep spoken replies to 2-3 clear sentences."
    ),
}

_DEFAULT_USER_STATE: dict[str, Any] = {
    "mood": "neutral",
    "mood_confirmed": False,
    "reply_style": "balanced",
    "sleep_note": "",
    "worried_about": "",
    "current_focus": "",
    "next_exam_summary": "",
    "updated_at": 0.0,
}


def _state_file_path() -> Path:
    if USER_STATE_PATH is not None:
        return USER_STATE_PATH
    return get_config_dir() / "user_state.json"


def load_user_state() -> dict[str, Any]:
    path = _state_file_path()
    with _STATE_LOCK:
        state = dict(_DEFAULT_USER_STATE)
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k in _DEFAULT_USER_STATE:
                        if k in raw:
                            state[k] = raw[k]
            except Exception:
                pass
        return state


def update_user_state(**updates: Any) -> dict[str, Any]:
    """Atomically update ~/.moxa/user_state.json with strict secret scrubbing."""
    path = _state_file_path()
    with _STATE_LOCK:
        state = dict(_DEFAULT_USER_STATE)
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    state.update({k: raw[k] for k in _DEFAULT_USER_STATE if k in raw})
            except Exception:
                pass
        for k, v in updates.items():
            if k not in _DEFAULT_USER_STATE:
                continue
            if isinstance(v, str):
                clean = re.sub(r"\s+", " ", v.strip())[:160]
                if clean and looks_secret(clean):
                    clean = redact(clean)
                state[k] = clean
            else:
                state[k] = v
        mood_low = str(state.get("mood") or "neutral").strip().lower()
        if "mood" in updates and "reply_style" not in updates:
            state["reply_style"] = _MOOD_STYLE_MAP.get(mood_low, "balanced")
        state["updated_at"] = round(time.time(), 2)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(state, fh, indent=2, ensure_ascii=False)
                os.replace(tmp_name, path)
            except Exception:
                Path(tmp_name).unlink(missing_ok=True)
                raise
        except OSError as exc:
            logger.debug("Could not persist user_state.json: %s", exc)
        return state


def compact_user_state_prompt() -> str:
    """Compact ~60-token state + style directive injected before every LLM reply."""
    st = load_user_state()
    style = str(st.get("reply_style") or "balanced")
    directive = _STYLE_DIRECTIVES.get(style, _STYLE_DIRECTIVES["balanced"])
    bits: list[str] = []
    mood = str(st.get("mood") or "neutral")
    if mood != "neutral":
        tag = "confirmed" if st.get("mood_confirmed") else "unconfirmed"
        bits.append(f"mood={mood} ({tag})")
    if st.get("sleep_note"):
        bits.append(f"sleep: {st['sleep_note']}")
    if st.get("worried_about"):
        bits.append(f"worried about: {st['worried_about']}")
    if st.get("current_focus"):
        bits.append(f"focus: {st['current_focus']}")
    if st.get("next_exam_summary"):
        bits.append(f"exam: {st['next_exam_summary']}")
    state_line = ("User state: " + "; ".join(bits) + ". ") if bits else ""
    return f"{state_line}{directive}"


# -- Layered Memory (facts, events, open_loops) -------------------------------


def _ensure_tables(con: sqlite3.Connection) -> None:
    global _SCHEMA_DB_PATH
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS layered_memory (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            layer TEXT NOT NULL CHECK(layer IN ('fact', 'event')),
            content TEXT NOT NULL,
            content_norm TEXT NOT NULL,
            subject TEXT DEFAULT '',
            created_ts REAL NOT NULL,
            updated_ts REAL NOT NULL,
            UNIQUE(layer, content_norm)
        );
        CREATE INDEX IF NOT EXISTS idx_layered_mem_layer ON layered_memory(layer, updated_ts DESC);
        CREATE TABLE IF NOT EXISTS open_loops (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            prompt TEXT NOT NULL,
            prompt_norm TEXT UNIQUE NOT NULL,
            topic TEXT DEFAULT '',
            due_ts REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            ask_count INTEGER DEFAULT 0,
            last_asked_ts REAL DEFAULT 0,
            created_ts REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_open_loops_status ON open_loops(status, due_ts);
        """
    )
    _SCHEMA_DB_PATH = moxa_safety.DB_PATH


def _conn() -> sqlite3.Connection:
    con = db()
    if _SCHEMA_DB_PATH != moxa_safety.DB_PATH:
        _ensure_tables(con)
    return con


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def add_memory(layer: str, content: str, *, subject: str = "") -> str:
    lyr = (layer or "fact").strip().lower()
    if lyr in ("open_loop", "loop", "followup", "follow_up"):
        return add_open_loop(content, topic=subject)
    if lyr not in ("fact", "event"):
        lyr = "fact"
    clean = re.sub(r"\s+", " ", (content or "").strip())[:220]
    if not clean:
        return "Tell me what to save in memory."
    if looks_secret(clean):
        return "I won't save passwords, API keys, or secrets into memory."
    subj = re.sub(r"\s+", " ", (subject or "").strip())[:50]
    now = time.time()
    with _lock, _conn() as con:
        con.execute(
            """
            INSERT INTO layered_memory (layer, content, content_norm, subject, created_ts, updated_ts)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(layer, content_norm) DO UPDATE SET
                subject=CASE WHEN excluded.subject != '' THEN excluded.subject ELSE layered_memory.subject END,
                updated_ts=excluded.updated_ts
            """,
            (lyr, clean, _norm(clean), subj, now, now),
        )
    return f"Saved {lyr}: {clean}."


def list_memory(layer: str = "all", limit: int = 8) -> list[dict[str, Any]]:
    lyr = (layer or "all").strip().lower()
    lim = max(1, min(int(limit or 8), 25))
    with _lock, _conn() as con:
        if lyr in ("fact", "event"):
            rows = con.execute(
                "SELECT id, layer, content, subject, updated_ts FROM layered_memory "
                "WHERE layer=? ORDER BY updated_ts DESC LIMIT ?",
                (lyr, lim),
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT id, layer, content, subject, updated_ts FROM layered_memory "
                "ORDER BY updated_ts DESC LIMIT ?",
                (lim,),
            ).fetchall()
    return [
        {"id": r[0], "layer": r[1], "content": r[2], "subject": r[3], "updated_ts": r[4]}
        for r in rows
    ]


def add_open_loop(prompt: str, *, topic: str = "", due_hours: float = 0.0) -> str:
    clean = re.sub(r"\s+", " ", (prompt or "").strip())[:200]
    if not clean:
        return "Tell me what follow-up loop to remember."
    if looks_secret(clean):
        return "I won't save secrets into follow-up loops."
    tpc = re.sub(r"\s+", " ", (topic or "").strip())[:50]
    now = time.time()
    due = now + max(0.0, float(due_hours or 0.0)) * 3600.0
    with _lock, _conn() as con:
        con.execute(
            """
            INSERT INTO open_loops (prompt, prompt_norm, topic, due_ts, status, created_ts)
            VALUES (?,?,?,?,'open',?)
            ON CONFLICT(prompt_norm) DO UPDATE SET
                status='open', due_ts=excluded.due_ts, topic=excluded.topic
            """,
            (clean, _norm(clean), tpc, due, now),
        )
    return f"Added follow-up loop: {clean}"


def list_open_loops(status: str = "open", limit: int = 8) -> list[dict[str, Any]]:
    with _lock, _conn() as con:
        rows = con.execute(
            "SELECT id, prompt, topic, due_ts, status, ask_count, last_asked_ts "
            "FROM open_loops WHERE status=? ORDER BY due_ts ASC LIMIT ?",
            (status, limit),
        ).fetchall()
    return [
        {
            "id": r[0],
            "prompt": r[1],
            "topic": r[2],
            "due_ts": r[3],
            "status": r[4],
            "ask_count": r[5],
            "last_asked_ts": r[6],
        }
        for r in rows
    ]


def next_due_open_loop(*, cooldown_hours: float = 4.0) -> dict[str, Any] | None:
    """Return at most 1 due open loop that respects anti-nagging cooldown."""
    now = time.time()
    cutoff = now - cooldown_hours * 3600.0
    with _lock, _conn() as con:
        row = con.execute(
            """
            SELECT id, prompt, topic, due_ts, ask_count, last_asked_ts
            FROM open_loops
            WHERE status='open' AND due_ts <= ? AND (last_asked_ts = 0 OR last_asked_ts <= ?)
            ORDER BY due_ts ASC LIMIT 1
            """,
            (now, cutoff),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "prompt": row[1],
        "topic": row[2],
        "due_ts": row[3],
        "ask_count": row[4],
        "last_asked_ts": row[5],
    }


def mark_loop_asked(loop_id: int) -> None:
    with _lock, _conn() as con:
        con.execute(
            "UPDATE open_loops SET ask_count = ask_count + 1, last_asked_ts = ? WHERE id=?",
            (time.time(), int(loop_id)),
        )


def resolve_open_loop(topic_or_text: str) -> str:
    q = _norm(topic_or_text)
    with _lock, _conn() as con:
        if q.isdigit():
            cur = con.execute(
                "UPDATE open_loops SET status='resolved' WHERE id=? AND status='open'",
                (int(q),),
            )
            if cur.rowcount:
                return f"Closed follow-up loop #{q}."
        rows = con.execute(
            "SELECT id, prompt, topic FROM open_loops WHERE status='open' ORDER BY due_ts ASC"
        ).fetchall()
        for lid, prm, tpc in rows:
            if not q or q in prm.lower() or q in (tpc or "").lower():
                con.execute("UPDATE open_loops SET status='resolved' WHERE id=?", (lid,))
                return f"Closed follow-up loop: {prm}"
    return "No matching open follow-up loop found."


def compact_layered_memory_prompt() -> str:
    """Compact ~100-token layered memory slice for the 4B system prompt."""
    facts = list_memory("fact", limit=5)
    events = list_memory("event", limit=3)
    due_loop = next_due_open_loop(cooldown_hours=4.0)
    parts: list[str] = []
    if facts:
        parts.append("Facts: " + "; ".join(f["content"] for f in facts))
    if events:
        parts.append("Recent events: " + "; ".join(e["content"] for e in events))
    if due_loop:
        parts.append(f"Open follow-up (ask gently if natural): {due_loop['prompt']}")
    return redact(" | ".join(parts))[:460]


# -- Ask-First Mood Awareness -------------------------------------------------

_MOOD_CUE_PATTERNS: list[tuple[re.Pattern[str], str, str]] = [
    (
        re.compile(
            r"\b(slept\s+(?:badly|poorly|terribly)|barely\s+slept|no\s+sleep|"
            r"so\s+tired|exhausted|drained|sleepy|burnt?\s*out|burnout)\b",
            re.I,
        ),
        "tired",
        "You sound pretty tired — am I reading that right? I can keep things extra short and calm.",
    ),
    (
        re.compile(
            r"\b(stressed|anxious|overwhelmed|freaking\s+out|worried\s+about|"
            r"panicking|too\s+much\s+pressure|can'?t\s+focus)\b",
            re.I,
        ),
        "stressed",
        "You sound a bit stressed — am I right? Tell me and I'll keep things calm and bite-sized.",
    ),
    (
        re.compile(
            r"\b(feeling\s+(?:great|awesome|relaxed|chill|good)|super\s+relaxed|"
            r"in\s+a\s+good\s+mood|hyped|pumped)\b",
            re.I,
        ),
        "relaxed",
        "You sound pretty relaxed and in good spirits — want me to keep the vibe light today?",
    ),
]

_NOT_NOW_RE = re.compile(
    r"^\s*(?:not\s+now|later|maybe\s+later|skip(?:\s+it)?|no\s+thanks|pass|stop|cancel|never\s*mind)\b",
    re.I,
)
_MOOD_YES_RE = re.compile(
    r"^\s*(?:yes|yeah|yep|yup|right|true|pretty\s+much|a\s+bit|kind\s+of|definitely|totally|haan?|ha)\b",
    re.I,
)
_MOOD_NO_RE = re.compile(
    r"^\s*(?:no|nah|nope|not\s+really|i'?m\s+(?:fine|good|okay|ok|relaxed|focused))\b",
    re.I,
)

_SESSION_LOCK = threading.Lock()
_PENDING_MOOD: dict[str, dict[str, Any]] = {}
_LAST_MOOD_ASK_TS: dict[str, float] = {}


def maybe_capture_mood_cue(conv: str, text: str) -> str | None:
    """Detect mood cues, save context hints, and ask once instead of silently assuming."""
    low = (text or "").strip()
    if not low or len(low.split()) > 40:
        return None

    # Capture sleep / worry context quietly even if we don't ask
    m_worry = re.search(r"\bworried\s+about\s+([A-Za-z0-9 _-]{2,45})", low, re.I)
    if m_worry:
        subj = m_worry.group(1).strip(" .,!?")
        update_user_state(worried_about=subj)
        add_memory("event", f"Worried about {subj}", subject=subj)
    if re.search(r"\b(?:slept\s+(?:badly|poorly)|barely\s+slept|no\s+sleep)\b", low, re.I):
        update_user_state(sleep_note="slept badly")
        add_memory("event", "Slept badly", subject="sleep")

    with _SESSION_LOCK:
        last_ask = _LAST_MOOD_ASK_TS.get(conv, 0.0)
        if time.time() - last_ask < 7200:  # at most once per 2 hours
            return None

    for pat, candidate_mood, question in _MOOD_CUE_PATTERNS:
        if pat.search(low):
            with _SESSION_LOCK:
                _PENDING_MOOD[conv] = {
                    "mood": candidate_mood,
                    "asked_at": time.time(),
                }
                _LAST_MOOD_ASK_TS[conv] = time.time()
            return question
    return None


def has_pending_mood(conv: str) -> bool:
    with _SESSION_LOCK:
        pending = _PENDING_MOOD.get(conv)
        if not pending:
            return False
        if time.time() - pending["asked_at"] > 300:
            _PENDING_MOOD.pop(conv, None)
            return False
        return True


def has_pending_topic_resume(conv: str) -> bool:
    with _SESSION_LOCK:
        stack = _TOPIC_STACKS.get(conv) or []
        if not stack or not stack[-1].get("awaiting_resume"):
            return False
        if time.time() - stack[-1].get("paused_at", 0.0) > 180:
            stack[-1]["awaiting_resume"] = False
            return False
        return True


def is_companion_control_reply(text: str) -> bool:
    raw = (text or "").strip()
    return bool(
        _NOT_NOW_RE.match(raw)
        or _MOOD_YES_RE.match(raw)
        or _MOOD_NO_RE.match(raw)
        or re.match(r"^\s*(?:go\s+back|back\s+to|resume|continue)\b", raw, re.I)
    )


def reset_conversation(conv: str) -> None:
    with _SESSION_LOCK:
        _PENDING_MOOD.pop(conv, None)
        _ACTIVE_CHECKIN.pop(conv, None)
        _TOPIC_STACKS.pop(conv, None)
        _LAST_NUDGE_TS.pop(conv, None)


def handle_pending_mood_reply(conv: str, text: str) -> str | None:
    """Process the user's answer to an ask-first mood check."""
    with _SESSION_LOCK:
        pending = _PENDING_MOOD.get(conv)
        if not pending or time.time() - pending["asked_at"] > 300:
            _PENDING_MOOD.pop(conv, None)
            return None
        _PENDING_MOOD.pop(conv, None)

    raw = (text or "").strip()
    if _NOT_NOW_RE.match(raw):
        return "Got it — we'll skip that and just get straight to whatever you need."

    cand = str(pending["mood"])
    if _MOOD_YES_RE.match(raw):
        st = update_user_state(mood=cand, mood_confirmed=True)
        if st["reply_style"] == "calm_short":
            return "Got it. I'll keep things calm, short, and one step at a time."
        return "Awesome — I'll keep the vibe light and upbeat today."

    if _MOOD_NO_RE.match(raw):
        new_mood = (
            "relaxed"
            if re.search(r"\b(relaxed|chill|good|great)\b", raw, re.I)
            else "focused"
            if re.search(r"\b(focused|studying|working)\b", raw, re.I)
            else "neutral"
        )
        update_user_state(mood=new_mood, mood_confirmed=True)
        return (
            f"Good to hear — glad I checked. I've set your vibe to {new_mood}."
        )

    # User moved on to a different command -> don't hijack it
    return None


# -- Daily Check-Ins (Morning Plan & Night Review, 1 Question at a Time) ------

_CHECKIN_STEPS: dict[str, list[tuple[str, str]]] = {
    "morning": [
        (
            "sleep_energy",
            "Morning check-in: how did you sleep and how's your energy today? (Say 'not now' anytime to skip.)",
        ),
        (
            "main_focus",
            "Got it. What's the one main thing you want to finish today?",
        ),
        (
            "open_loop",
            "Last one — any class, viva, or deadline I should check back on later?",
        ),
    ],
    "night": [
        (
            "day_recap",
            "Night review: how did today go overall? (Say 'not now' anytime to skip.)",
        ),
        (
            "unfinished",
            "Anything unfinished or still on your mind that we should carry to tomorrow?",
        ),
        (
            "tomorrow_plan",
            "What's your first priority for tomorrow morning?",
        ),
    ],
}

_ACTIVE_CHECKIN: dict[str, dict[str, Any]] = {}


def has_active_checkin(conv: str) -> bool:
    with _SESSION_LOCK:
        sess = _ACTIVE_CHECKIN.get(conv)
        if not sess:
            return False
        if time.time() - sess["updated_at"] > 600:
            _ACTIVE_CHECKIN.pop(conv, None)
            return False
        return True


def start_checkin(conv: str, kind: str = "morning") -> str:
    k = "night" if "night" in (kind or "").lower() or "evening" in (kind or "").lower() else "morning"
    steps = _CHECKIN_STEPS[k]
    with _SESSION_LOCK:
        _ACTIVE_CHECKIN[conv] = {
            "kind": k,
            "step": 0,
            "answers": {},
            "updated_at": time.time(),
        }
    return steps[0][1]


def handle_checkin_turn(conv: str, text: str) -> str | None:
    with _SESSION_LOCK:
        sess = _ACTIVE_CHECKIN.get(conv)
        if not sess:
            return None
        if time.time() - sess["updated_at"] > 600:
            _ACTIVE_CHECKIN.pop(conv, None)
            return None

    ans = (text or "").strip()
    if _NOT_NOW_RE.match(ans):
        with _SESSION_LOCK:
            _ACTIVE_CHECKIN.pop(conv, None)
        return "No problem — we'll skip the check-in for now."

    k = sess["kind"]
    steps = _CHECKIN_STEPS[k]
    field, _q = steps[sess["step"]]
    sess["answers"][field] = ans
    sess["updated_at"] = time.time()

    # Persist each answer incrementally so even partial check-ins enrich memory
    if field == "sleep_energy":
        update_user_state(sleep_note=ans[:100])
        if re.search(r"\b(bad|poor|tired|rough|little|4|3|2)\b", ans, re.I):
            update_user_state(mood="tired", mood_confirmed=True)
        elif re.search(r"\b(great|good|well|fresh|rested)\b", ans, re.I):
            update_user_state(mood="relaxed", mood_confirmed=True)
        add_memory("event", f"Morning sleep/energy: {ans[:120]}", subject="checkin")
    elif field == "main_focus":
        update_user_state(current_focus=ans[:120])
        add_memory("event", f"Today's main goal: {ans[:120]}", subject="focus")
    elif field == "open_loop":
        if not re.match(r"^(?:no|none|nothing|nope)\b", ans, re.I):
            add_open_loop(f"Check back on: {ans[:120]}", topic=ans[:40], due_hours=4.0)
    elif field == "day_recap":
        add_memory("event", f"Day recap: {ans[:140]}", subject="review")
    elif field == "unfinished":
        if not re.match(r"^(?:no|none|nothing|nope)\b", ans, re.I):
            update_user_state(worried_about=ans[:100])
            add_open_loop(f"Follow up on unfinished item: {ans[:120]}", topic=ans[:40], due_hours=8.0)
    elif field == "tomorrow_plan":
        update_user_state(current_focus=ans[:120])
        add_memory("event", f"Tomorrow's priority: {ans[:120]}", subject="focus")

    sess["step"] += 1
    if sess["step"] < len(steps):
        return steps[sess["step"]][1]

    with _SESSION_LOCK:
        _ACTIVE_CHECKIN.pop(conv, None)
    if k == "morning":
        focus = sess["answers"].get("main_focus", "your goal")
        return f"Morning plan locked in — main focus: {focus}. Ready whenever you are."
    return "Night review saved. Rest well, and I'll remember your plan for tomorrow morning."


# -- Topic Stack (Graceful Context Shifting) ----------------------------------

_TOPIC_STACKS: dict[str, list[dict[str, Any]]] = {}
_LAST_NUDGE_TS: dict[str, float] = {}


def push_topic(
    conv: str, topic: str, *, mode: str = "study", detail: str = ""
) -> dict[str, Any]:
    clean_t = re.sub(r"\s+", " ", (topic or "").strip())[:80]
    frame = {
        "topic": clean_t,
        "mode": (mode or "study").strip().lower(),
        "detail": re.sub(r"\s+", " ", (detail or "").strip())[:140],
        "paused_at": 0.0,
        "awaiting_resume": False,
        "updated_at": time.time(),
    }
    with _SESSION_LOCK:
        stack = _TOPIC_STACKS.setdefault(conv, [])
        stack[:] = [f for f in stack if f["topic"].lower() != clean_t.lower()]
        stack.append(frame)
        if len(stack) > 5:
            del stack[:-5]
    return frame


def current_topic(conv: str) -> dict[str, Any] | None:
    with _SESSION_LOCK:
        stack = _TOPIC_STACKS.get(conv) or []
        return dict(stack[-1]) if stack else None


def pop_topic(conv: str) -> dict[str, Any] | None:
    with _SESSION_LOCK:
        stack = _TOPIC_STACKS.get(conv) or []
        return stack.pop() if stack else None


def mark_topic_paused_and_nudge(conv: str, side_tool: str) -> str:
    """When a side command runs during an active focus topic, pause & gently offer return."""
    if side_tool in (
        "uni_exam",
        "uni_study_plan",
        "uni_quiz",
        "uni_feynman",
        "topic_stack_control",
        "daily_checkin",
        "companion_memory",
        "companion_user_state",
    ):
        return ""
    now = time.time()
    with _SESSION_LOCK:
        stack = _TOPIC_STACKS.get(conv) or []
        if not stack:
            return ""
        top = stack[-1]
        if top["mode"] not in ("study", "quiz", "feynman", "coding"):
            return ""
        last_nudge = _LAST_NUDGE_TS.get(conv, 0.0)
        if now - last_nudge < 45.0:
            return ""
        top["paused_at"] = now
        top["awaiting_resume"] = True
        _LAST_NUDGE_TS[conv] = now
        tname = top["topic"]
    return f"Shall we go back to {tname}?"


def handle_topic_resume_reply(conv: str, text: str) -> str | None:
    """Handle 'yes' / 'no' immediately after a 'Shall we go back to X?' prompt."""
    with _SESSION_LOCK:
        stack = _TOPIC_STACKS.get(conv) or []
        if not stack or not stack[-1].get("awaiting_resume"):
            return None
        top = stack[-1]
        if time.time() - top.get("paused_at", 0.0) > 180:
            top["awaiting_resume"] = False
            return None

    raw = (text or "").strip()
    if _MOOD_YES_RE.match(raw) or re.search(
        r"\b(go\s+back|back\s+to|resume|continue)\b", raw, re.I
    ):
        with _SESSION_LOCK:
            top["awaiting_resume"] = False
        if top.get("mode") in ("quiz", "feynman"):
            from moxa_persona.server import uni_life

            study_resume = uni_life.resume_prompt(conv)
            if study_resume:
                return study_resume
        detail = f" ({top['detail']})" if top.get("detail") else ""
        return f"Right back to {top['topic']}{detail}. Where do you want to pick up?"
    if _NOT_NOW_RE.match(raw) or _MOOD_NO_RE.match(raw):
        popped = pop_topic(conv)
        if popped and popped.get("mode") in ("quiz", "feynman"):
            from moxa_persona.server import uni_life

            uni_life.reset_conversation(conv)
        tname = popped["topic"] if popped else "that topic"
        return f"No problem — I've closed out {tname} for now."
    with _SESSION_LOCK:
        top["awaiting_resume"] = False
    return None


def compact_topic_prompt(conv: str) -> str:
    top = current_topic(conv)
    if not top:
        return ""
    detail = f" ({top['detail']})" if top.get("detail") else ""
    return f"Active topic stack top: [{top['mode']}] {top['topic']}{detail}."


# -- Dispatcher ---------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    conv = str(args.get("_conv") or "voice")
    if name == "companion_memory":
        act = str(args.get("action") or "list").strip().lower()
        layer = str(args.get("layer") or "fact").strip().lower()
        content = str(args.get("content") or "").strip()
        subject = str(args.get("subject") or "").strip()
        if act == "add":
            if layer in ("open_loop", "loop"):
                return add_open_loop(
                    content, topic=subject, due_hours=float(args.get("due_hours") or 0.0)
                )
            return add_memory(layer, content, subject=subject)
        if act in ("resolve_loop", "resolve", "close_loop"):
            return resolve_open_loop(content or subject)
        # list
        if layer in ("open_loop", "loop", "loops"):
            loops = list_open_loops("open")
            if not loops:
                return "You have no open follow-up loops right now."
            return (
                "Open follow-ups: "
                + "; ".join(f"#{lp['id']} {lp['prompt']}" for lp in loops)
                + "."
            )
        items = list_memory(layer, limit=10)
        if not items:
            return f"No saved {layer} memories yet."
        return "; ".join(f"[{m['layer']}] {m['content']}" for m in items) + "."

    if name == "companion_user_state":
        act = str(args.get("action") or "read").strip().lower()
        if act == "update":
            upd: dict[str, Any] = {}
            for k in ("mood", "reply_style", "sleep_note", "worried_about", "current_focus"):
                if args.get(k):
                    upd[k] = str(args[k])
            if "mood" in upd:
                upd["mood_confirmed"] = True
            st = update_user_state(**upd)
            return (
                f"Updated your state: mood={st['mood']} (style: {st['reply_style']})"
                + (f", focus={st['current_focus']}" if st.get("current_focus") else "")
                + (f", worried about={st['worried_about']}" if st.get("worried_about") else "")
                + "."
            )
        return compact_user_state_prompt()

    if name == "daily_checkin":
        return start_checkin(conv, str(args.get("kind") or "morning"))

    if name == "topic_stack_control":
        act = str(args.get("action") or "status").strip().lower()
        if act == "push":
            tpc = str(args.get("topic") or "").strip()
            if not tpc:
                return "Tell me which topic to track."
            f = push_topic(conv, tpc, mode=str(args.get("mode") or "study"))
            return f"Tracking topic: {f['topic']} ({f['mode']} mode)."
        if act == "drop":
            popped = pop_topic(conv)
            if popped and popped.get("mode") in ("quiz", "feynman"):
                from moxa_persona.server import uni_life

                uni_life.reset_conversation(conv)
            return f"Dropped topic '{popped['topic']}'." if popped else "No active topic on the stack."
        top = current_topic(conv)
        if not top:
            return "No paused topics on the stack right now."
        return f"Active topic: {top['topic']} ({top['mode']} mode)."

    return f"Unknown companion tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    return f"Unknown companion action {action}"
