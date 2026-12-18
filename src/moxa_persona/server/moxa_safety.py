"""Ultron data-leak guard and action log.

redact() runs on every tool result before it reaches the cloud model, and on
everything written to the action log. It hides API keys, tokens, private keys,
card numbers, OTP / verification codes and "password: ..." style values, plus
the exact values of this PC's own secret environment variables (OWASP LLM02
sensitive information disclosure). ponytail: pattern-based, so an unusual
secret format can slip through; the fixed value list covers our own keys.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from typing import Any

from moxa_persona.core.paths import get_config_dir

HIDDEN = "[hidden]"

_PATTERNS = [
    re.compile(
        r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|$)",
        re.S,
    ),
    re.compile(
        r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{16,}"
    ),  # OpenAI / OpenRouter / Stripe style
    re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}"),
    re.compile(r"\brm-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\bxox[abpr]-[A-Za-z0-9-]{10,}"),
    re.compile(r"\b\d{8,10}:AA[A-Za-z0-9_-]{30,}"),  # Telegram bot token
    re.compile(
        r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"
    ),  # JWT
]
# "password: hunter2", "PIN is 4821", "api key = abc..."
_LABELLED = re.compile(
    r"(?i)\b(password|passcode|passwd|pwd|pin|cvv|cvc|secret|api[ _-]?key|access[ _-]?token|auth[ _-]?token)"
    r"(\s*(?:is|:|=|-)\s*)(\S+)"
)
# "Your OTP is 482913", "verification code: 5521"
_OTP = re.compile(
    r"(?i)\b(otp|one[- ]time|verification|security|login|sign[- ]?in|auth\w*|confirmation)\b"
    r"([^.\n\d]{0,40}?)\b(\d{4,8})\b"
)
_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d = d * 2 - 9 if d > 4 else d * 2
        total, alt = total + d, not alt
    return total % 10 == 0


def _env_secrets() -> list[str]:
    words = (
        "KEY",
        "TOKEN",
        "PASSWORD",
        "SECRET",
        "_ICS",
    )  # _ICS: the private calendar address
    return sorted(
        {
            v
            for k, v in os.environ.items()
            if any(w in k.upper() for w in words) and len(v.strip()) >= 8
        },
        key=len,
        reverse=True,
    )


def redact(text: str) -> str:
    if not text:
        return text
    for value in _env_secrets():
        text = text.replace(value, HIDDEN)
    for pat in _PATTERNS:
        text = pat.sub(HIDDEN, text)
    text = _LABELLED.sub(lambda m: f"{m.group(1)}{m.group(2)}{HIDDEN}", text)
    text = _OTP.sub(lambda m: f"{m.group(1)}{m.group(2)}{HIDDEN}", text)

    def card(m: re.Match[str]) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return HIDDEN if 13 <= len(digits) <= 19 and _luhn(digits) else m.group(0)

    return _CARD.sub(card, text)


def looks_secret(text: str) -> bool:
    return redact(text) != text


# -- action log ----------------------------------------------------------------

DB_PATH = get_config_dir() / "ultron.db"
_lock = threading.Lock()


def db() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    except sqlite3.OperationalError:
        pass
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS actions (ts REAL, channel TEXT, tool TEXT, args TEXT, result TEXT);
        CREATE TABLE IF NOT EXISTS memory (id INTEGER PRIMARY KEY, fact TEXT UNIQUE, ts REAL);
        CREATE TABLE IF NOT EXISTS reminders (id INTEGER PRIMARY KEY, due REAL, text TEXT, done INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
        """
    )
    return con


# -- 3-tier autonomy safety policy --------------------------------------------
# Tier 1: Auto-run silently (read-only / reversible navigation / compile & run)
# Tier 2: Human-in-the-loop confirmation required via _DRAFTS before execution
# Tier 3: Hard-blocked (secrets, payment clicks, system/root folder destruction)

TIER_1_AUTO = "tier_1_auto"
TIER_2_CONFIRM = "tier_2_confirm"
TIER_3_BLOCKED = "tier_3_blocked"

TOOL_TIERS: dict[str, str] = {
    # Tier 2: always preview & require explicit voice confirmation before commit
    "draft_email": TIER_2_CONFIRM,
    "gmail_reply_email": TIER_2_CONFIRM,
    "whatsapp_send_message": TIER_2_CONFIRM,
    "vscode_delete_file": TIER_2_CONFIRM,
    "vscode_delete_folder": TIER_2_CONFIRM,
    "git_commit": TIER_2_CONFIRM,
    "git_push": TIER_2_CONFIRM,
    "organize_downloads": TIER_2_CONFIRM,
    "mac_wifi_control": TIER_2_CONFIRM,
    "mac_shortcut_run": TIER_2_CONFIRM,
    "mac_empty_trash": TIER_2_CONFIRM,
    "mac_dev_inspector": TIER_2_CONFIRM,
    "chrome_type_text": TIER_2_CONFIRM,
    "close_app": TIER_2_CONFIRM,
    "clean_temp_files": TIER_2_CONFIRM,
    "move_file": TIER_2_CONFIRM,
    "power": TIER_2_CONFIRM,
}


def tool_tier(name: str) -> str:
    """Return the autonomy safety tier for a tool name."""
    return TOOL_TIERS.get(name, TIER_1_AUTO)


def log_action(channel: str, tool: str, args: Any, result: str) -> None:
    row = (
        time.time(),
        channel,
        tool,
        redact(json.dumps(args, ensure_ascii=False))[:500],
        redact(str(result))[:500],
    )
    with _lock, db() as con:
        con.execute("INSERT INTO actions VALUES (?,?,?,?,?)", row)
        # ponytail: keep the last 5000 rows; older ones are dropped.
        con.execute(
            "DELETE FROM actions WHERE rowid <= (SELECT MAX(rowid) - 5000 FROM actions)"
        )


def recent_actions(limit: int = 100) -> list[dict[str, Any]]:
    with _lock, db() as con:
        rows = con.execute(
            "SELECT ts, channel, tool, args, result FROM actions ORDER BY rowid DESC LIMIT ?",
            (max(1, min(limit, 500)),),
        ).fetchall()
    return [dict(zip(("ts", "channel", "tool", "args", "result"), r)) for r in rows]


def clear_actions() -> int:
    """Delete all stored entries from the local action history log."""
    with _lock, db() as con:
        cur = con.execute("DELETE FROM actions")
        return int(cur.rowcount or 0)


if __name__ == "__main__":
    os.environ["DEMO_API_KEY"] = "zzzz-my-own-key-value-123"
    cases = {
        "key sk-or-v1-abcdefghijklmnopqrstuvwx end": "sk-or",
        "nvapi-AbCdEfGhIjKlMnOpQrStUvWx12": "nvapi",
        "bot 1234567890:AAHabcdefghijklmnopqrstuvwxyz0123456": "AAH",
        "Your OTP is 482913, valid 10 minutes": "482913",
        "verification code: 5521": "5521",
        "my password: hunter2!": "hunter2",
        "card 4111 1111 1111 1111 exp": "4111",
        "env zzzz-my-own-key-value-123 here": "zzzz",
    }
    for raw, gone in cases.items():
        out = redact(raw)
        assert gone not in out and HIDDEN in out, (raw, out)
    for safe in (
        "Meeting at 10:30 on 12 March 2026",
        "Order 1234567812345678 shipped",
        "It's 24 degrees in Pune",
    ):
        assert redact(safe) == safe, (safe, redact(safe))
    print("redaction ok")
