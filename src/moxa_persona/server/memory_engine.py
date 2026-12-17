"""Moxa structured personal memory, contact book, VIP priority, and focus/DND state.

Backends onto Moxa's existing SQLite database (~/.moxa/ultron.db) with WAL mode and
indexed lookups (<2 ms) so voice commands, WhatsApp/Gmail contact resolution, and the
proactive daemon share one clean source of truth with zero extra dependencies.

Safety:
- Refuses storing secrets (API keys, passwords, OTPs, card numbers) via looks_secret().
- Never writes credentials to memory or contacts.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any

from moxa_persona.server import moxa_safety
from moxa_persona.server.moxa_safety import _lock, db, looks_secret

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
_B = {"type": "boolean"}
_I = {"type": "integer"}

TOOLS = [
    _fn(
        "save_contact",
        "Save or update a personal contact alias (nickname -> WhatsApp display name, email, VIP priority) "
        "so Moxa can message/email them by nickname and prioritize their proactive alerts.",
        {
            "alias": {
                "type": "string",
                "description": "Short spoken name/nickname (e.g. 'Mom', 'Rahul', 'CSE Group', 'Sir')",
            },
            "whatsapp_name": {
                "type": "string",
                "description": "Exact chat/contact name as shown in WhatsApp Web (defaults to alias)",
            },
            "email": {
                "type": "string",
                "description": "Optional email address for Gmail drafting",
            },
            "vip": {
                "type": "boolean",
                "description": "True if proactive background alerts should announce updates from this contact",
            },
            "notes": _S,
        },
        ["alias"],
    ),
    _fn(
        "list_contacts",
        "List saved personal contact aliases (or search contacts by name/VIP status).",
        {"query": _S, "vip_only": _B},
    ),
    _fn(
        "delete_contact",
        "Remove a saved contact alias from Moxa's contact book.",
        {"alias": _S},
        ["alias"],
    ),
    _fn(
        "set_focus_dnd",
        "Enable or disable Focus / Do-Not-Disturb mode to silence proactive alerts during classes or study.",
        {
            "enabled": _B,
            "minutes": {
                "type": "integer",
                "description": "Optional duration in minutes (0 = until turned off manually)",
            },
        },
        ["enabled"],
    ),
    _fn(
        "workspace_context",
        "Report where the user left off coding: last active project folder, last edited file, elapsed time, and Git status.",
    ),
    _fn(
        "resume_workspace",
        "Reopen the user's last active coding project and file in VS Code and summarize its Git status.",
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

_SCHEMA_DB_PATH: Any = None
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _ensure_tables(con: Any) -> None:
    global _SCHEMA_DB_PATH
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS contacts (
            id INTEGER PRIMARY KEY,
            alias TEXT NOT NULL,
            alias_norm TEXT UNIQUE NOT NULL,
            whatsapp_name TEXT DEFAULT '',
            email TEXT DEFAULT '',
            vip INTEGER DEFAULT 0,
            notes TEXT DEFAULT '',
            updated_ts REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_contacts_vip ON contacts(vip);
        CREATE TABLE IF NOT EXISTS workspace_state (
            k TEXT PRIMARY KEY,
            v TEXT NOT NULL,
            updated_ts REAL NOT NULL
        );
        """
    )
    _SCHEMA_DB_PATH = moxa_safety.DB_PATH


def _conn() -> Any:
    con = db()
    if _SCHEMA_DB_PATH != moxa_safety.DB_PATH:
        _ensure_tables(con)
    return con


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


# -- contact book API ---------------------------------------------------------


def upsert_contact(
    alias: str,
    *,
    whatsapp_name: str = "",
    email: str = "",
    vip: bool | None = None,
    notes: str = "",
) -> dict[str, Any]:
    clean_alias = re.sub(r"\s+", " ", (alias or "").strip())[:60]
    if not clean_alias:
        raise ValueError("Contact alias is required.")
    if looks_secret(clean_alias) or looks_secret(notes):
        raise ValueError("Refusing to store sensitive secrets in contacts.")
    clean_email = (email or "").strip()[:120]
    if clean_email and not _EMAIL_RE.match(clean_email):
        raise ValueError(f"Invalid email address: {clean_email}")
    norm_key = _norm(clean_alias)
    now = time.time()
    with _lock, _conn() as con:
        existing = con.execute(
            "SELECT alias, whatsapp_name, email, vip, notes FROM contacts WHERE alias_norm=?",
            (norm_key,),
        ).fetchone()
        wa_val = (whatsapp_name or "").strip()[:80]
        notes_val = (notes or "").strip()[:200]
        if existing:
            wa_final = wa_val or existing[1] or clean_alias
            email_final = clean_email or existing[2]
            vip_final = int(vip) if vip is not None else int(existing[3])
            notes_final = notes_val or existing[4]
            con.execute(
                """
                UPDATE contacts
                SET alias=?, whatsapp_name=?, email=?, vip=?, notes=?, updated_ts=?
                WHERE alias_norm=?
                """,
                (
                    clean_alias,
                    wa_final,
                    email_final,
                    vip_final,
                    notes_final,
                    now,
                    norm_key,
                ),
            )
        else:
            wa_final = wa_val or clean_alias
            email_final = clean_email
            vip_final = int(bool(vip))
            notes_final = notes_val
            con.execute(
                """
                INSERT INTO contacts (alias, alias_norm, whatsapp_name, email, vip, notes, updated_ts)
                VALUES (?,?,?,?,?,?,?)
                """,
                (
                    clean_alias,
                    norm_key,
                    wa_final,
                    email_final,
                    vip_final,
                    notes_final,
                    now,
                ),
            )
    return {
        "alias": clean_alias,
        "whatsapp_name": wa_final,
        "email": email_final,
        "vip": bool(vip_final),
        "notes": notes_final,
    }


def resolve_contact(name: str) -> dict[str, Any] | None:
    """Resolve a spoken nickname or name to a stored contact record (exact then prefix/substring)."""
    key = _norm(name)
    if not key:
        return None
    with _lock, _conn() as con:
        row = con.execute(
            "SELECT alias, whatsapp_name, email, vip, notes FROM contacts WHERE alias_norm=?",
            (key,),
        ).fetchone()
        if not row:
            row = con.execute(
                "SELECT alias, whatsapp_name, email, vip, notes FROM contacts "
                "WHERE lower(whatsapp_name)=? OR lower(email)=?",
                (key, key),
            ).fetchone()
        if not row and len(key) >= 2:
            rows = con.execute(
                "SELECT alias, whatsapp_name, email, vip, notes FROM contacts ORDER BY updated_ts DESC"
            ).fetchall()
            # Pass 1: word-prefix match (e.g. "rahul" -> "Rahul Sharma", avoids "ra" matching "Imran")
            for r in rows:
                tokens = re.split(r"\s+", f"{r[0]} {r[1] or ''}".lower())
                if any(tok.startswith(key) for tok in tokens if tok):
                    row = r
                    break
            # Pass 2: substring match only for longer keys (>=4 chars)
            if not row and len(key) >= 4:
                for r in rows:
                    if key in r[0].lower() or key in (r[1] or "").lower():
                        row = r
                        break
    if not row:
        return None
    return {
        "alias": row[0],
        "whatsapp_name": row[1] or row[0],
        "email": row[2] or "",
        "vip": bool(row[3]),
        "notes": row[4] or "",
    }


def list_contacts(query: str = "", *, vip_only: bool = False) -> list[dict[str, Any]]:
    q = _norm(query)
    with _lock, _conn() as con:
        sql = (
            "SELECT alias, whatsapp_name, email, vip, notes FROM contacts "
            + ("WHERE vip=1 " if vip_only else "")
            + "ORDER BY vip DESC, alias_norm ASC LIMIT 40"
        )
        rows = con.execute(sql).fetchall()
    out = []
    for r in rows:
        item = {
            "alias": r[0],
            "whatsapp_name": r[1] or r[0],
            "email": r[2] or "",
            "vip": bool(r[3]),
            "notes": r[4] or "",
        }
        if not q or any(q in str(v).lower() for v in (r[0], r[1], r[2], r[4])):
            out.append(item)
    return out


def remove_contact(alias: str) -> bool:
    key = _norm(alias)
    if not key:
        return False
    with _lock, _conn() as con:
        cur = con.execute("DELETE FROM contacts WHERE alias_norm=?", (key,))
        return int(cur.rowcount or 0) > 0


def get_vip_contacts() -> list[dict[str, Any]]:
    return list_contacts(vip_only=True)


# -- workspace state & Focus/DND ----------------------------------------------


def set_state(key: str, value: str) -> None:
    with _lock, _conn() as con:
        con.execute(
            "INSERT OR REPLACE INTO workspace_state (k, v, updated_ts) VALUES (?,?,?)",
            (key, value, time.time()),
        )


def get_state(key: str, default: str = "") -> str:
    try:
        with _lock, _conn() as con:
            row = con.execute(
                "SELECT v FROM workspace_state WHERE k=?", (key,)
            ).fetchone()
            return str(row[0]) if row else default
    except Exception:
        return default


def set_dnd(enabled: bool, minutes: int = 0) -> str:
    if not enabled:
        set_state("dnd_until", "0")
        set_state("dnd_enabled", "0")
        return "Do-not-disturb is off. Proactive alerts are active again."
    mins = max(0, min(int(minutes or 0), 720))
    if mins > 0:
        until = time.time() + mins * 60
        set_state("dnd_until", str(until))
        set_state("dnd_enabled", "1")
        return f"Focus mode enabled: proactive alerts paused for {mins} minutes."
    set_state("dnd_until", "0")
    set_state("dnd_enabled", "1")
    return "Focus mode enabled: proactive alerts paused until you turn it off."


def is_dnd_active() -> bool:
    if get_state("dnd_enabled", "0") != "1":
        return False
    raw_until = get_state("dnd_until", "0")
    try:
        until = float(raw_until)
    except ValueError:
        until = 0.0
    if until > 0 and time.time() >= until:
        set_state("dnd_enabled", "0")
        set_state("dnd_until", "0")
        return False
    return True


def record_workspace_activity(
    *, project_path: str = "", file_path: str = "", note: str = ""
) -> None:
    """Persist last active coding project/file for instant session resume."""
    try:
        if project_path:
            set_state("last_project_path", str(project_path))
        if file_path:
            set_state("last_file_path", str(file_path))
        if note and not looks_secret(note):
            set_state("last_project_note", note[:140])
        if project_path or file_path:
            set_state("last_activity_ts", str(time.time()))
    except Exception:
        pass


def _elapsed_label(raw_ts: str) -> str:
    try:
        ts = float(raw_ts)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    diff = max(0, int(time.time() - ts))
    if diff < 120:
        return "just now"
    if diff < 3600:
        return f"{diff // 60} minutes ago"
    if diff < 86400:
        hrs = diff // 3600
        return f"{hrs} hour{'s' if hrs != 1 else ''} ago"
    days = diff // 86400
    return f"{days} day{'s' if days != 1 else ''} ago"


def get_workspace_summary(*, reopen: bool = False) -> str:
    """Return where the user left off coding, optionally reopening in VS Code."""
    from pathlib import Path

    from moxa_persona.server import vscode_coder, workspace_intel

    proj_str = get_state("last_project_path", "").strip()
    file_str = get_state("last_file_path", "").strip()
    ts_str = get_state("last_activity_ts", "").strip()

    # Fallback to vscode_coder KV if workspace_state hasn't been populated yet
    if not proj_str:
        saved_dir = vscode_coder._kv("vscode_active_folder") or ""
        if saved_dir:
            proj_str = saved_dir
    if not file_str:
        saved_file = vscode_coder._kv("vscode_active_file") or ""
        if saved_file:
            file_str = saved_file

    proj = Path(proj_str) if proj_str else None
    last_file = Path(file_str) if file_str else None
    if proj is not None and not proj.is_dir():
        proj = None
    if last_file is not None and not last_file.is_file():
        last_file = None
    if proj is None and last_file is not None:
        proj = last_file.parent

    if proj is None:
        return (
            "I don't have a saved coding project yet. Open a folder or create a file "
            "in VS Code and I'll track it for you."
        )

    when = _elapsed_label(ts_str)
    git_msg = workspace_intel.git_status_summary(str(proj), quiet_if_not_repo=True)
    if reopen:
        opened = vscode_coder._open_in_vscode(folder=proj, file_path=last_file)
        if not opened:
            return f"Couldn't reopen VS Code on {proj.name}."
        parts = [f"Resumed {proj.name} in VS Code"]
        if last_file:
            parts.append(f"opened {last_file.name}")
        if when:
            parts.append(f"(last active {when})")
        out = ", ".join(parts) + "."
        if git_msg:
            out += " " + git_msg
        return out

    bits = [f"Last project: {proj.name}"]
    if last_file:
        bits.append(f"file {last_file.name}")
    if when:
        bits.append(f"active {when}")
    out = ", ".join(bits) + "."
    if git_msg:
        out += " " + git_msg
    return out


def compact_memory_context() -> str:
    """Compact token-efficient contact/focus hint for the LLM prompt (empty if nothing stored)."""
    from pathlib import Path

    parts: list[str] = []
    contacts = list_contacts()[:10]
    if contacts:
        entries = []
        for c in contacts:
            meta = []
            if c["whatsapp_name"] and c["whatsapp_name"].lower() != c["alias"].lower():
                meta.append(f"WA:{c['whatsapp_name']}")
            if c["email"]:
                meta.append(c["email"])
            if c["vip"]:
                meta.append("VIP")
            entries.append(f"{c['alias']}" + (f" ({', '.join(meta)})" if meta else ""))
        parts.append("Saved contacts: " + "; ".join(entries))
    if is_dnd_active():
        parts.append("Focus/DND mode is currently ON")
    last_routine = get_state("last_routine", "")
    if last_routine:
        parts.append(f"Active routine: {last_routine}")
    last_proj = get_state("last_project_path", "").strip()
    if last_proj:
        last_file = get_state("last_file_path", "").strip()
        proj_name = Path(last_proj).name
        file_hint = f" ({Path(last_file).name})" if last_file else ""
        parts.append(f"Last coding project: {proj_name}{file_hint}")
    return " | ".join(parts)


# -- dispatcher ---------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "save_contact":
        alias = str(args.get("alias") or "").strip()
        if not alias:
            return "Tell me the contact's name to save."
        wa_name = str(args.get("whatsapp_name") or "").strip()
        email_addr = str(args.get("email") or "").strip()
        vip_arg = args.get("vip")
        vip_bool = bool(vip_arg) if vip_arg is not None else None
        notes = str(args.get("notes") or "").strip()
        try:
            rec = upsert_contact(
                alias,
                whatsapp_name=wa_name,
                email=email_addr,
                vip=vip_bool,
                notes=notes,
            )
        except ValueError as exc:
            return str(exc)
        bits = [f"Saved contact {rec['alias']}"]
        if rec["whatsapp_name"] and rec["whatsapp_name"].lower() != rec["alias"].lower():
            bits.append(f"WhatsApp: {rec['whatsapp_name']}")
        if rec["email"]:
            bits.append(f"email: {rec['email']}")
        if rec["vip"]:
            bits.append("marked VIP")
        return ", ".join(bits) + "."

    if name == "list_contacts":
        items = list_contacts(
            query=str(args.get("query") or ""),
            vip_only=bool(args.get("vip_only", False)),
        )
        if not items:
            return "You haven't saved any contacts in Moxa yet."
        summary = []
        for c in items[:12]:
            tag = " [VIP]" if c["vip"] else ""
            detail = c["email"] or (
                f"WhatsApp {c['whatsapp_name']}"
                if c["whatsapp_name"].lower() != c["alias"].lower()
                else ""
            )
            summary.append(f"{c['alias']}{tag}" + (f" ({detail})" if detail else ""))
        return f"Saved contacts ({len(items)}): " + ", ".join(summary) + "."

    if name == "delete_contact":
        alias = str(args.get("alias") or "").strip()
        if remove_contact(alias):
            return f"Removed {alias} from your saved contacts."
        return f"I couldn't find a saved contact named {alias}."

    if name == "set_focus_dnd":
        enabled = bool(args.get("enabled", True))
        minutes = int(args.get("minutes") or 0)
        return set_dnd(enabled, minutes=minutes)

    if name == "workspace_context":
        return get_workspace_summary(reopen=False)

    if name == "resume_workspace":
        return get_workspace_summary(reopen=True)

    return f"Unknown memory tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    return f"Unknown memory action {action}"
