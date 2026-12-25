"""Moxa Uni Life Module — Exam Countdowns, Study Planner, Oral Quiz & Feynman Practice.

Designed specifically around a 4B local model: all state, scheduling, exam countdowns,
spaced study plans, mastery tracking, and 1-question-at-a-time turn loops live in
deterministic Python + SQLite WAL so the 4B model only generates crisp spoken phrasing.

Tools exported:
- uni_exam: add, list (countdowns), or delete upcoming exams (auto-syncs user_state.json)
- uni_study_plan: build or view a daily spaced study plan prioritizing worried/weak topics
- uni_quiz: start or inspect a 1-question-at-a-time oral quiz session with mastery tracking
- uni_feynman: start an "explain it back to me" Feynman practice loop with gap probing
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
import threading
import time
from datetime import date, timedelta
from typing import Any

from moxa_persona.server import companion_state, moxa_safety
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
_I = {"type": "integer"}

TOOLS = [
    _fn(
        "uni_exam",
        "Add, list countdowns for, or delete university exams (e.g. 'DBMS exam on Sunday'). "
        "Automatically syncs the nearest upcoming exam into Moxa's user state file.",
        {
            "action": {
                "type": "string",
                "description": "'add', 'list', or 'delete'",
            },
            "subject": {"type": "string", "description": "Course or exam name (e.g. DBMS, Algorithms)"},
            "when": {
                "type": "string",
                "description": "Natural date like 'Sunday', 'tomorrow', 'in 5 days', 'Dec 30', or '2026-12-30'",
            },
            "notes": {"type": "string", "description": "Optional topics or syllabus notes"},
        },
        ["action"],
    ),
    _fn(
        "uni_study_plan",
        "Create or show a spaced daily study plan leading up to an exam, prioritizing worried or weak topics.",
        {
            "action": {"type": "string", "description": "'create' or 'show'"},
            "subject": {"type": "string", "description": "Course or subject name"},
            "topics": {
                "type": "string",
                "description": "Optional comma-separated topics to cover (e.g. 'normalization, B+ trees, transactions')",
            },
            "days": {"type": "integer", "description": "Optional number of study days (1-14)"},
        },
        ["action"],
    ),
    _fn(
        "uni_quiz",
        "Start a short 1-question-at-a-time spoken oral quiz on any subject or topic and track mastery.",
        {
            "action": {"type": "string", "description": "'start', 'stop', or 'mastery'"},
            "topic": {"type": "string", "description": "Subject or topic to quiz on (e.g. graphs, DBMS, deadlocks)"},
            "count": {"type": "integer", "description": "Number of questions (1-5, default 3)"},
        },
        ["action"],
    ),
    _fn(
        "uni_feynman",
        "Start an 'explain it back to me' Feynman practice session where the user explains a concept in their own words and Moxa gives 1 strength and 1 gap probe.",
        {
            "topic": {"type": "string", "description": "Concept or topic to explain back (e.g. B+ trees, BFS vs DFS)"},
        },
        ["topic"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

# -- SQLite Tables ------------------------------------------------------------

_SCHEMA_DB_PATH: Any = None
_SESSION_LOCK = threading.Lock()
_STUDY_SESSIONS: dict[str, dict[str, Any]] = {}


def _ensure_tables(con: sqlite3.Connection) -> None:
    global _SCHEMA_DB_PATH
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS uni_exams (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT NOT NULL,
            subject_norm TEXT UNIQUE NOT NULL,
            exam_date TEXT NOT NULL,
            notes TEXT DEFAULT '',
            created_ts REAL NOT NULL,
            updated_ts REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_uni_exams_date ON uni_exams(exam_date ASC);

        CREATE TABLE IF NOT EXISTS uni_study_plans (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT NOT NULL,
            subject_norm TEXT UNIQUE NOT NULL,
            plan_json TEXT NOT NULL,
            created_ts REAL NOT NULL,
            updated_ts REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS uni_mastery (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            topic TEXT NOT NULL,
            topic_norm TEXT UNIQUE NOT NULL,
            subject TEXT DEFAULT '',
            level TEXT NOT NULL DEFAULT 'weak',
            attempts INTEGER DEFAULT 0,
            last_note TEXT DEFAULT '',
            updated_ts REAL NOT NULL
        );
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


# -- Natural Exam Date Parsing ------------------------------------------------

_WEEKDAYS: dict[str, int] = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_MONTHS: dict[str, int] = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}


def parse_exam_date(raw: str, *, today: date | None = None) -> date | None:
    """Parse natural spoken exam dates into a concrete calendar date."""
    base = today or date.today()
    s = re.sub(r"\s+", " ", (raw or "").strip().lower())
    s = re.sub(r"^(?:on|this|coming|the)\s+", "", s).strip(" .,!?")
    if not s:
        return None
    if s == "today":
        return base
    if s == "tomorrow":
        return base + timedelta(days=1)
    if s in ("day after tomorrow", "overmorrow"):
        return base + timedelta(days=2)

    m_iso = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m_iso:
        try:
            return date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
        except ValueError:
            return None

    m_in = re.fullmatch(r"(?:in|after)\s+(\d{1,3})\s+(days?|weeks?)", s)
    if m_in:
        n = int(m_in.group(1))
        return base + timedelta(days=n * 7 if m_in.group(2).startswith("w") else n)

    if s == "next week":
        return base + timedelta(days=7)

    m_wd = re.fullmatch(
        r"(next\s+)?(monday|mon|tuesday|tues?|wednesday|wed|thursday|thurs?|thu|friday|fri|saturday|sat|sunday|sun)",
        s,
    )
    if m_wd:
        is_next = bool(m_wd.group(1))
        target_wd = _WEEKDAYS[m_wd.group(2)]
        delta = (target_wd - base.weekday()) % 7
        if delta == 0:
            delta = 7
        elif is_next and delta <= 2:
            delta += 7
        return base + timedelta(days=delta)

    # "Dec 30" or "December 30th" or "30 Dec" or "30th December"
    m_md = re.fullmatch(r"([a-z]+)\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?", s)
    if m_md and m_md.group(1) in _MONTHS:
        mo, dy = _MONTHS[m_md.group(1)], int(m_md.group(2))
        yr = int(m_md.group(3)) if m_md.group(3) else base.year
        try:
            cand = date(yr, mo, dy)
            if not m_md.group(3) and cand < base:
                cand = date(yr + 1, mo, dy)
            return cand
        except ValueError:
            return None

    m_dm = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?([a-z]+)(?:,?\s*(\d{4}))?", s)
    if m_dm and m_dm.group(2) in _MONTHS:
        dy, mo = int(m_dm.group(1)), _MONTHS[m_dm.group(2)]
        yr = int(m_dm.group(3)) if m_dm.group(3) else base.year
        try:
            cand = date(yr, mo, dy)
            if not m_dm.group(3) and cand < base:
                cand = date(yr + 1, mo, dy)
            return cand
        except ValueError:
            return None

    return None


def _fmt_countdown(subject: str, exam_dt: date, *, today: date | None = None) -> str:
    base = today or date.today()
    days = (exam_dt - base).days
    day_label = exam_dt.strftime("%a, %b %d").replace(" 0", " ")
    if days == 0:
        return f"{subject} is today ({day_label})"
    if days == 1:
        return f"{subject} is tomorrow ({day_label})"
    if days > 1:
        return f"{subject} is in {days} days ({day_label})"
    return f"{subject} was {abs(days)} days ago ({day_label})"


# -- Exam CRUD & State Sync ---------------------------------------------------


def sync_next_exam_to_state(*, today: date | None = None) -> str:
    """Sync the soonest upcoming exam into ~/.moxa/user_state.json."""
    base = today or date.today()
    with _lock, _conn() as con:
        rows = con.execute(
            "SELECT subject, exam_date FROM uni_exams WHERE exam_date >= ? ORDER BY exam_date ASC LIMIT 1",
            (base.isoformat(),),
        ).fetchall()
    if not rows:
        companion_state.update_user_state(next_exam_summary="")
        return ""
    subj, iso_dt = rows[0]
    summary = _fmt_countdown(subj, date.fromisoformat(iso_dt), today=base)
    companion_state.update_user_state(next_exam_summary=summary)
    return summary


def add_exam(
    subject: str, when: str, *, notes: str = "", today: date | None = None
) -> str:
    clean_subj = re.sub(r"\s+", " ", (subject or "").strip())[:60]
    if not clean_subj:
        return "Tell me which subject the exam is for."
    clean_notes = re.sub(r"\s+", " ", (notes or "").strip())[:180]
    if looks_secret(clean_subj) or looks_secret(clean_notes):
        return "I won't save secrets into exam notes."
    exam_dt = parse_exam_date(when, today=today)
    if exam_dt is None:
        return f"I couldn't understand the date '{when}'. Try something like 'Sunday', 'tomorrow', 'in 5 days', or 'Dec 30'."
    now = time.time()
    with _lock, _conn() as con:
        con.execute(
            """
            INSERT INTO uni_exams (subject, subject_norm, exam_date, notes, created_ts, updated_ts)
            VALUES (?,?,?,?,?,?)
            ON CONFLICT(subject_norm) DO UPDATE SET
                subject=excluded.subject,
                exam_date=excluded.exam_date,
                notes=CASE WHEN excluded.notes != '' THEN excluded.notes ELSE uni_exams.notes END,
                updated_ts=excluded.updated_ts
            """,
            (clean_subj, _norm(clean_subj), exam_dt.isoformat(), clean_notes, now, now),
        )
    sync_next_exam_to_state(today=today)
    companion_state.add_memory(
        "fact",
        f"Upcoming exam: {clean_subj} on {exam_dt.strftime('%A %b %d')}",
        subject=clean_subj,
    )
    countdown = _fmt_countdown(clean_subj, exam_dt, today=today)
    return f"Saved your exam: {countdown}."


def list_exams(*, today: date | None = None) -> str:
    base = today or date.today()
    with _lock, _conn() as con:
        rows = con.execute(
            "SELECT subject, exam_date, notes FROM uni_exams WHERE exam_date >= ? ORDER BY exam_date ASC LIMIT 6",
            (base.isoformat(),),
        ).fetchall()
    if not rows:
        return "You have no upcoming exams saved. Say something like 'add DBMS exam on Sunday'."
    parts = [
        _fmt_countdown(subj, date.fromisoformat(dt), today=base)
        + (f" ({redact(notes)})" if notes else "")
        for subj, dt, notes in rows
    ]
    return "Upcoming exams: " + "; ".join(parts) + "."


def delete_exam(subject: str, *, today: date | None = None) -> str:
    key = _norm(subject)
    if not key:
        return "Tell me which exam subject to remove."
    with _lock, _conn() as con:
        cur = con.execute(
            "DELETE FROM uni_exams WHERE subject_norm = ? OR subject_norm LIKE ?",
            (key, f"%{key}%"),
        )
    sync_next_exam_to_state(today=today)
    if cur.rowcount:
        return f"Removed the {subject.strip()} exam from your countdown."
    return f"I didn't find a saved exam matching '{subject.strip()}'."


# -- Spaced Study Planner -----------------------------------------------------

_DEFAULT_SUBJECT_TOPICS: dict[str, list[str]] = {
    "dbms": ["ER modeling & normalization", "SQL joins & indexing", "B+ trees & query optimization", "Transactions & ACID recovery"],
    "algorithms": ["Sorting & divide-and-conquer", "Graph traversal (BFS/DFS & shortest paths)", "Greedy vs Dynamic Programming", "Complexity analysis & past problems"],
    "dsa": ["Arrays, stacks & queues", "Trees & binary search trees", "Graphs (BFS, DFS, Dijkstra)", "Dynamic programming & recursion"],
    "graphs": ["Graph representations & BFS/DFS", "Shortest paths (Dijkstra & Bellman-Ford)", "Minimum spanning trees (Prim & Kruskal)", "Topological sort & cycle detection"],
    "os": ["Processes, threads & CPU scheduling", "Synchronization & deadlocks", "Virtual memory & paging", "File systems & disk scheduling"],
    "networks": ["OSI/TCP-IP layers & subnetting", "TCP congestion control vs UDP", "Routing protocols (OSPF, BGP)", "HTTP, DNS & TLS basics"],
    "ml": ["Bias-variance & regularization", "Linear/logistic regression & trees", "Neural networks & backprop", "Evaluation metrics & cross-validation"],
}


def _weak_topics_for(subject: str) -> list[str]:
    low = _norm(subject)
    with _lock, _conn() as con:
        rows = con.execute(
            "SELECT topic FROM uni_mastery WHERE level='weak' AND (subject='' OR lower(subject)=? OR topic_norm LIKE ?) ORDER BY updated_ts DESC LIMIT 4",
            (low, f"%{low}%"),
        ).fetchall()
    return [r[0] for r in rows]


def build_study_plan(
    subject: str,
    *,
    topics: str = "",
    days: int = 0,
    conv: str = "voice",
    today: date | None = None,
) -> str:
    clean_subj = re.sub(r"\s+", " ", (subject or "").strip())[:60]
    if not clean_subj:
        return "Tell me which subject you want a study plan for."
    base = today or date.today()

    # Determine horizon from saved exam if days not given
    plan_days = int(days or 0)
    exam_note = ""
    if plan_days <= 0:
        with _lock, _conn() as con:
            row = con.execute(
                "SELECT exam_date FROM uni_exams WHERE subject_norm = ? OR subject_norm LIKE ? ORDER BY exam_date ASC LIMIT 1",
                (_norm(clean_subj), f"%{ _norm(clean_subj) }%"),
            ).fetchone()
        if row:
            ex_dt = date.fromisoformat(row[0])
            diff = (ex_dt - base).days
            plan_days = max(1, min(diff if diff > 0 else 1, 7))
            exam_note = f" before your {ex_dt.strftime('%a %b %d').replace(' 0', ' ')} exam"
        else:
            plan_days = 4
    plan_days = max(1, min(plan_days, 10))

    raw_topics = [
        t.strip()
        for t in re.split(r"[,;]+|\band\b", topics or "")
        if t.strip()
    ]
    if not raw_topics:
        low = _norm(clean_subj)
        raw_topics = next(
            (list(v) for k, v in _DEFAULT_SUBJECT_TOPICS.items() if k in low),
            [
                f"{clean_subj} core concepts & notes",
                f"{clean_subj} key problem patterns",
                f"{clean_subj} past exam questions",
                f"{clean_subj} Feynman explain-back & weak spots",
            ],
        )

    # Prioritize worried_about & weak mastery topics at the front!
    st = companion_state.load_user_state()
    worried = str(st.get("worried_about") or "").strip()
    priority = _weak_topics_for(clean_subj)
    if worried and worried.lower() not in " ".join(raw_topics).lower():
        if _norm(clean_subj) in worried.lower() or len(worried.split()) <= 4:
            priority.insert(0, f"{worried} (priority)")
    ordered_topics = list(dict.fromkeys([*priority, *raw_topics]))

    blocks: list[dict[str, Any]] = []
    chunk = max(1, (len(ordered_topics) + plan_days - 1) // plan_days)
    for idx in range(plan_days):
        day_dt = base + timedelta(days=idx)
        slice_topics = ordered_topics[idx * chunk : (idx + 1) * chunk]
        if not slice_topics:
            slice_topics = [f"Timed review & oral quiz on {clean_subj}"]
        blocks.append(
            {
                "day": idx + 1,
                "date": day_dt.isoformat(),
                "label": "Today" if idx == 0 else ("Tomorrow" if idx == 1 else day_dt.strftime("%a")),
                "tasks": slice_topics,
            }
        )

    now = time.time()
    with _lock, _conn() as con:
        con.execute(
            """
            INSERT INTO uni_study_plans (subject, subject_norm, plan_json, created_ts, updated_ts)
            VALUES (?,?,?,?,?)
            ON CONFLICT(subject_norm) DO UPDATE SET
                subject=excluded.subject,
                plan_json=excluded.plan_json,
                updated_ts=excluded.updated_ts
            """,
            (clean_subj, _norm(clean_subj), json.dumps(blocks), now, now),
        )
    companion_state.update_user_state(current_focus=f"Studying {clean_subj}")
    companion_state.push_topic(
        conv,
        clean_subj,
        mode="study",
        detail=f"Day 1: {', '.join(blocks[0]['tasks'])}",
    )
    preview = "; ".join(
        f"{b['label']}: {', '.join(b['tasks'])}" for b in blocks[:3]
    )
    return (
        f"Built a {plan_days}-day study plan for {clean_subj}{exam_note}. "
        f"{preview}. Want to start an oral quiz or study mode now?"
    )


def show_study_plan(subject: str = "") -> str:
    with _lock, _conn() as con:
        if subject.strip():
            row = con.execute(
                "SELECT subject, plan_json FROM uni_study_plans WHERE subject_norm = ? OR subject_norm LIKE ? ORDER BY updated_ts DESC LIMIT 1",
                (_norm(subject), f"%{ _norm(subject) }%"),
            ).fetchone()
        else:
            row = con.execute(
                "SELECT subject, plan_json FROM uni_study_plans ORDER BY updated_ts DESC LIMIT 1"
            ).fetchone()
    if not row:
        return "You don't have a saved study plan yet. Say 'make a study plan for DBMS' to create one."
    subj, raw_json = row
    blocks = json.loads(raw_json)
    preview = "; ".join(
        f"{b['label']}: {', '.join(b['tasks'])}" for b in blocks[:3]
    )
    return f"Your {subj} study plan: {preview}."


# -- Mastery Tracking ---------------------------------------------------------


def record_mastery(topic: str, level: str, *, subject: str = "", note: str = "") -> None:
    clean_t = re.sub(r"\s+", " ", (topic or "").strip())[:80]
    if not clean_t:
        return
    lvl = level if level in ("weak", "improving", "solid") else "improving"
    now = time.time()
    with _lock, _conn() as con:
        con.execute(
            """
            INSERT INTO uni_mastery (topic, topic_norm, subject, level, attempts, last_note, updated_ts)
            VALUES (?,?,?,?,1,?,?)
            ON CONFLICT(topic_norm) DO UPDATE SET
                level=excluded.level,
                attempts=uni_mastery.attempts + 1,
                last_note=excluded.last_note,
                updated_ts=excluded.updated_ts
            """,
            (clean_t, _norm(clean_t), subject[:50], lvl, note[:180], now),
        )


def mastery_summary() -> str:
    with _lock, _conn() as con:
        rows = con.execute(
            "SELECT topic, level, attempts FROM uni_mastery ORDER BY updated_ts DESC LIMIT 6"
        ).fetchall()
    if not rows:
        return "No quiz or Feynman mastery scores recorded yet."
    return "Topic mastery: " + "; ".join(f"{t} ({lvl}, {att} tries)" for t, lvl, att in rows) + "."


# -- Oral Quiz & Feynman Practice State Machines ------------------------------

_CURATED_QUIZZES: dict[str, list[tuple[str, tuple[str, ...], str]]] = {
    "graphs": [
        (
            "When would you pick BFS over DFS on an unweighted graph?",
            ("shortest", "level", "queue", "nearest", "minimum"),
            "BFS uses a queue to explore level by level, guaranteeing the shortest path in an unweighted graph.",
        ),
        (
            "Why does Dijkstra's algorithm fail when a graph has negative edge weights?",
            ("negative", "greedy", "revisit", "settled", "smaller", "bellman"),
            "Dijkstra greedily locks a node's shortest distance once popped, so a later negative edge can create an even shorter path.",
        ),
        (
            "What condition must hold for a directed graph to have a valid topological sort?",
            ("acyclic", "dag", "cycle", "no cycle", "loop"),
            "It must be a DAG — a directed acyclic graph with no cycles.",
        ),
    ],
    "dbms": [
        (
            "What problem does Third Normal Form (3NF) eliminate beyond 2NF?",
            ("transitive", "non-key", "dependency", "redundancy"),
            "3NF removes transitive dependencies where a non-key attribute depends on another non-key attribute.",
        ),
        (
            "Why do databases prefer B+ trees over standard binary search trees for disk indexes?",
            ("fanout", "disk", "block", "page", "height", "range", "leaf", "linked"),
            "B+ trees have high fan-out for low disk reads and linked leaf nodes for fast range scans.",
        ),
        (
            "What does the 'I' in ACID stand for, and what does it prevent?",
            ("isolation", "concurrent", "dirty", "interference", "race"),
            "Isolation ensures concurrent transactions don't corrupt each other with dirty or partial reads.",
        ),
    ],
    "os": [
        (
            "Name at least two of the four Coffman conditions required for a deadlock.",
            ("mutual", "hold", "wait", "preemption", "circular"),
            "The four Coffman conditions are mutual exclusion, hold and wait, no preemption, and circular wait.",
        ),
        (
            "What is the main difference between a process and a thread?",
            ("memory", "address", "shared", "lightweight", "space"),
            "Processes have isolated address spaces, whereas threads within a process share memory and code.",
        ),
        (
            "What causes thrashing in a virtual memory system?",
            ("page", "fault", "swap", "ram", "working set"),
            "Thrashing happens when active processes need more frames than RAM holds, causing nonstop page faults.",
        ),
    ],
    "networks": [
        (
            "When would an application choose UDP instead of TCP?",
            ("latency", "fast", "real", "video", "game", "stream", "voice", "dns", "overhead"),
            "UDP skips handshakes and retransmissions, ideal for low-latency voice, video, gaming, or DNS.",
        ),
        (
            "What happens during the TCP three-way handshake?",
            ("syn", "ack", "syn-ack", "sequence"),
            "The client sends SYN, the server replies SYN-ACK, and the client confirms with ACK.",
        ),
        (
            "What job does DNS perform before your browser loads a website?",
            ("ip", "domain", "address", "resolve", "translate", "name"),
            "DNS translates a human-readable domain name into its server IP address.",
        ),
    ],
    "dsa": [
        (
            "What is the time complexity of binary search and its key prerequisite?",
            ("log", "sorted", "half", "order"),
            "Binary search runs in O(log n) time, and the array must be sorted.",
        ),
        (
            "How does a hash table achieve average O(1) lookup, and what happens on collision?",
            ("hash", "bucket", "chain", "probing", "collision", "index"),
            "A hash function maps keys to array indices, resolving collisions via chaining or open addressing.",
        ),
        (
            "When is dynamic programming better than plain recursion?",
            ("overlap", "subproblem", "memo", "cache", "repeat", "exponential"),
            "DP shines when subproblems overlap, caching results to avoid redundant exponential recomputation.",
        ),
    ],
}

_STOP_STUDY_RE = re.compile(
    r"^\s*(?:not\s+now|stop(?:\s+(?:quiz|feynman|study|practicing|practice))?|"
    r"quit|exit|cancel|enough|done|end\s+(?:quiz|session|practice)|later|never\s*mind)\b",
    re.I,
)
_SKIP_Q_RE = re.compile(
    r"^\s*(?:skip|pass|next(?:\s+question)?|i\s+don'?t\s+know|no\s+idea|hint|tell\s+me)\b",
    re.I,
)


def _questions_for_topic(topic: str, count: int) -> list[tuple[str, tuple[str, ...], str]]:
    low = _norm(topic)
    for k, bank in _CURATED_QUIZZES.items():
        if k in low or low in k:
            return bank[:count]
    # Clean general Socratic oral questions that work reliably for any subject offline
    generic = [
        (
            f"In one or two sentences, what is the core problem that {topic} solves?",
            tuple(w for w in re.findall(r"[a-z0-9]+", low) if len(w) >= 3) or ("solve", "used", "help"),
            f"A strong definition connects {topic} to the exact problem it solves and why simpler options fall short.",
        ),
        (
            f"Give one concrete example or use case of {topic} and one trade-off.",
            ("example", "use", "fast", "slow", "memory", "time", "cost", "trade", "when", "because"),
            f"Pairing a real example of {topic} with its main trade-off proves practical understanding.",
        ),
        (
            f"What is one common mistake or edge case to watch out for in {topic}?",
            ("edge", "fail", "wrong", "error", "empty", "null", "limit", "cycle", "negative", "overflow", "duplicate"),
            f"Knowing where {topic} breaks or hits edge cases is usually what exam questions test.",
        ),
    ]
    return generic[:count]


def reset_conversation(conv: str) -> None:
    with _SESSION_LOCK:
        _STUDY_SESSIONS.pop(conv, None)


def resume_prompt(conv: str) -> str:
    """Return a concise prompt picking up the exact paused quiz question or Feynman step."""
    with _SESSION_LOCK:
        sess = _STUDY_SESSIONS.get(conv)
        if not sess:
            return ""
        sess["updated_at"] = time.time()
        if sess["kind"] == "quiz":
            qs = sess["questions"]
            idx = sess["idx"]
            if 0 <= idx < len(qs):
                return f"Right back to {sess['topic']} — Question {idx + 1}: {qs[idx][0]}"
        if sess["kind"] == "feynman":
            return f"Right back to {sess['topic']} — go ahead and explain it in your own words."
    return ""


def has_active_study_session(conv: str) -> bool:
    with _SESSION_LOCK:
        sess = _STUDY_SESSIONS.get(conv)
        if not sess:
            return False
        if time.time() - sess["updated_at"] > 900:
            _STUDY_SESSIONS.pop(conv, None)
            return False
        return True


def is_study_control_reply(text: str) -> bool:
    """True for short study-session control words that should NOT be stolen by media/tab instant regexes."""
    raw = (text or "").strip()
    return bool(_STOP_STUDY_RE.match(raw) or _SKIP_Q_RE.match(raw))


def start_quiz(conv: str, topic: str, *, count: int = 3) -> str:
    clean_t = re.sub(r"\s+", " ", (topic or "").strip())[:60]
    if not clean_t:
        return "Tell me which topic you want to be quizzed on, like graphs, DBMS, or OS."
    n = max(1, min(int(count or 3), 5))
    qs = _questions_for_topic(clean_t, n)
    with _SESSION_LOCK:
        _STUDY_SESSIONS[conv] = {
            "kind": "quiz",
            "topic": clean_t,
            "questions": qs,
            "idx": 0,
            "score": 0,
            "updated_at": time.time(),
        }
    companion_state.push_topic(conv, clean_t, mode="quiz", detail=f"Q1/{len(qs)}")
    return (
        f"Starting a {len(qs)}-question oral quiz on {clean_t} (say 'skip' or 'not now' anytime). "
        f"Question 1: {qs[0][0]}"
    )


def start_feynman(conv: str, topic: str) -> str:
    clean_t = re.sub(r"\s+", " ", (topic or "").strip())[:70]
    if not clean_t:
        return "Tell me which concept you'd like to explain back to me."
    with _SESSION_LOCK:
        _STUDY_SESSIONS[conv] = {
            "kind": "feynman",
            "topic": clean_t,
            "stage": "listen",
            "updated_at": time.time(),
        }
    companion_state.push_topic(conv, clean_t, mode="feynman", detail="explain-it-back")
    return (
        f"Alright, pretend I'm a beginner — explain {clean_t} back to me in your own words. "
        "Take your time, or say 'not now' to stop."
    )


def _grade_quiz_answer(
    answer: str, keywords: tuple[str, ...], reference: str
) -> tuple[bool, str]:
    low = answer.lower()
    words = re.findall(r"[a-z0-9'-]+", low)
    hits = sum(1 for kw in keywords if kw in low)
    if hits >= 2 or (hits >= 1 and len(words) >= 6):
        return True, f"Spot on! {reference}"
    if hits >= 1 or len(words) >= 12:
        return True, f"Close and solid direction. Key takeaway: {reference}"
    return False, f"Not quite — here's the core idea: {reference}"


def _evaluate_feynman_explanation(topic: str, explanation: str) -> tuple[str, str, str]:
    """Return (mastery_level, feedback_and_probe, short_note)."""
    words = re.findall(r"[a-z0-9'-]+", explanation.lower())
    n_words = len(words)
    has_mechanism = bool(
        re.search(r"\b(because|so\s+that|works\s+by|uses?|stores?|means?|step|first|then|maps?|links?)\b", explanation, re.I)
    )
    has_example_or_edge = bool(
        re.search(r"\b(example|for\s+instance|like|trade-?off|edge\s+case|o\(|complexity|fails?|limit|when)\b", explanation, re.I)
    )
    if n_words < 8:
        return (
            "weak",
            f"Good start on {topic}, though it's still a bit brief. "
            f"How does {topic} actually work step by step, or where does it break?",
            "Brief explanation; needs mechanism and edge case",
        )
    if has_mechanism and has_example_or_edge and n_words >= 18:
        return (
            "solid",
            f"Strong explanation — you covered both how {topic} works and a real case or trade-off. "
            f"One quick probe: what's the trickiest edge case an examiner might ask about {topic}?",
            "Clear mechanism + example/trade-off",
        )
    if has_mechanism or n_words >= 14:
        return (
            "improving",
            f"Nice clarity on the core idea of {topic}. "
            f"One gap to sharpen: can you give a concrete example or explain one trade-off of {topic}?",
            "Good core idea; probe on example/trade-off",
        )
    return (
        "weak",
        f"You've got the intuition for {topic}, let's tighten it up. "
        f"Why do we need {topic} instead of a simpler approach?",
        "Intuition present; needs concrete why/how",
    )


def handle_study_session_turn(conv: str, text: str) -> str | None:
    """Advance an active oral quiz or Feynman practice session by 1 turn."""
    with _SESSION_LOCK:
        sess = _STUDY_SESSIONS.get(conv)
        if not sess:
            return None
        if time.time() - sess["updated_at"] > 900:
            _STUDY_SESSIONS.pop(conv, None)
            return None

    ans = (text or "").strip()
    if _STOP_STUDY_RE.match(ans):
        with _SESSION_LOCK:
            closed = _STUDY_SESSIONS.pop(conv, None)
        companion_state.pop_topic(conv)
        if closed and closed["kind"] == "quiz":
            return f"Quiz paused — you scored {closed['score']}/{max(1, closed['idx'])} on {closed['topic']}."
        return "No problem — we'll wrap up this practice session for now."

    sess["updated_at"] = time.time()

    if sess["kind"] == "quiz":
        qs = sess["questions"]
        idx = sess["idx"]
        _q, keywords, ref = qs[idx]
        if _SKIP_Q_RE.match(ans):
            fb = f"No worries. {ref}"
            correct = False
        else:
            correct, fb = _grade_quiz_answer(ans, keywords, ref)
            if correct:
                sess["score"] += 1
        sess["idx"] += 1
        if sess["idx"] < len(qs):
            next_q = qs[sess["idx"]][0]
            companion_state.push_topic(
                conv,
                sess["topic"],
                mode="quiz",
                detail=f"Q{sess['idx'] + 1}/{len(qs)}",
            )
            return f"{fb} Next — Question {sess['idx'] + 1}: {next_q}"
        # Finished quiz!
        score = sess["score"]
        total = len(qs)
        topic = sess["topic"]
        if score == total:
            level = "solid"
        elif score * 2 >= total:
            level = "improving"
        else:
            level = "weak"
        record_mastery(topic, level, subject=topic, note=f"Oral quiz {score}/{total}")
        companion_state.add_memory(
            "event", f"Oral quiz on {topic}: scored {score}/{total} ({level})", subject=topic
        )
        with _SESSION_LOCK:
            _STUDY_SESSIONS.pop(conv, None)
        companion_state.pop_topic(conv)
        return (
            f"{fb} Quiz done — you got {score} out of {total} on {topic} (mastery: {level})."
        )

    if sess["kind"] == "feynman":
        topic = sess["topic"]
        if sess["stage"] == "listen":
            level, reply_text, note = _evaluate_feynman_explanation(topic, ans)
            sess["stage"] = "probe"
            sess["first_level"] = level
            record_mastery(topic, level, subject=topic, note=note)
            return reply_text
        # Probe answered -> finish cleanly!
        words = len(re.findall(r"[a-z0-9'-]+", ans))
        final_lvl = (
            "solid"
            if (sess.get("first_level") == "solid" or words >= 10)
            else "improving"
        )
        record_mastery(topic, final_lvl, subject=topic, note="Completed Feynman explain-back")
        companion_state.add_memory(
            "event", f"Feynman practice on {topic}: mastery {final_lvl}", subject=topic
        )
        with _SESSION_LOCK:
            _STUDY_SESSIONS.pop(conv, None)
        companion_state.pop_topic(conv)
        return (
            f"Nice follow-through — I've marked your mastery of {topic} as {final_lvl}. "
            "Want to try another topic or take a quick break?"
        )

    return None


# -- Dispatcher ---------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    conv = str(args.get("_conv") or "voice")
    if name == "uni_exam":
        act = str(args.get("action") or "list").strip().lower()
        if act == "add":
            return add_exam(
                str(args.get("subject") or ""),
                str(args.get("when") or ""),
                notes=str(args.get("notes") or ""),
            )
        if act in ("delete", "remove", "clear"):
            return delete_exam(str(args.get("subject") or ""))
        return list_exams()

    if name == "uni_study_plan":
        act = str(args.get("action") or "show").strip().lower()
        if act in ("create", "build", "make", "plan"):
            return build_study_plan(
                str(args.get("subject") or ""),
                topics=str(args.get("topics") or ""),
                days=int(args.get("days") or 0),
                conv=conv,
            )
        return show_study_plan(str(args.get("subject") or ""))

    if name == "uni_quiz":
        act = str(args.get("action") or "start").strip().lower()
        if act == "mastery":
            return mastery_summary()
        if act in ("stop", "end", "cancel"):
            with _SESSION_LOCK:
                _STUDY_SESSIONS.pop(conv, None)
            companion_state.pop_topic(conv)
            return "Stopped the oral quiz."
        return start_quiz(
            conv,
            str(args.get("topic") or ""),
            count=int(args.get("count") or 3),
        )

    if name == "uni_feynman":
        return start_feynman(conv, str(args.get("topic") or ""))

    return f"Unknown uni_life tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    return f"Unknown uni_life action {action}"
