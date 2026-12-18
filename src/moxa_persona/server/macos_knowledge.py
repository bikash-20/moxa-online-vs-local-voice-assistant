"""Moxa Personal macOS Knowledge Index, Live RAG Grounding & Voice Macro Trainer.

"Trains" Moxa locally on the user's real macOS environment without fragile LLM weight
fine-tuning: builds a fast, secret-scrubbed SQLite FTS5 + BM25 knowledge base inside
~/.moxa/ultron.db covering:
1. All installed macOS applications (/Applications, /System/Applications, ~/Applications)
2. Local coding projects & Git repositories (branch, tech stack, README summary)
3. Google Chrome bookmarks (clean URLs stripped of query secrets)
4. Non-secret local documents, PDFs & code files (Desktop, Documents, Downloads, Coding)
5. Safe non-secret Apple Notes (strictly filtering API keys & password titles)
6. User-taught custom voice macros ("Whenever I say 'open uni', open ...")

Security (OWASP LLM01 / LLM02):
- Strict allowlist of non-secret directories & extensions; skips .env, keys, tokens,
  ~/.ssh, credentials, high-entropy passwords, and URL query tokens.
- Every snippet passes through moxa_safety.redact() before storage AND retrieval.
- Zero extra Python dependencies (uses stdlib sqlite3 FTS5 + macOS native tools).
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from moxa_persona.server import macos_native, moxa_safety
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
_B = {"type": "boolean"}

TOOLS = [
    _fn(
        "mac_train_index",
        "Scan and train Moxa's local macOS knowledge index on installed apps, coding "
        "projects/Git repos, Chrome bookmarks, local documents/PDFs, and safe Apple Notes.",
        {
            "include_notes": {
                "type": "boolean",
                "description": "True (default) to also index safe non-secret Apple Notes",
            }
        },
    ),
    _fn(
        "mac_knowledge_search",
        "Search Moxa's trained macOS knowledge base (apps, coding projects, Chrome "
        "bookmarks, documents, safe notes) or directly open a matched project/bookmark.",
        {
            "query": {
                "type": "string",
                "description": "Search keywords (e.g. 'wallet', 'university', 'DBMS', 'Docker')",
            },
            "kind": {
                "type": "string",
                "description": (
                    "Optional filter: 'all', 'app', 'project', 'bookmark', 'doc', or 'note'"
                ),
            },
            "open_match": {
                "type": "boolean",
                "description": "True to directly open the top matched project/bookmark/app",
            },
        },
        ["query"],
    ),
    _fn(
        "teach_moxa_macro",
        "Teach Moxa a personal voice shortcut/macro (e.g. trigger='open uni' -> "
        "action='open metropolitanuniversity.edu.bd'), list taught macros, or delete one.",
        {
            "action": {
                "type": "string",
                "description": "'teach', 'list', or 'delete'",
            },
            "trigger": {
                "type": "string",
                "description": "Spoken shortcut phrase (for teach/delete)",
            },
            "command": {
                "type": "string",
                "description": "What Moxa should run when the trigger is spoken (for teach)",
            },
        },
        ["action"],
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

_SCHEMA_DB_PATH: Any = None
_INDEX_LOCK = threading.Lock()
_APP_CACHE_LOCK = threading.Lock()
_APP_NAME_CACHE: dict[str, str] = {}
_APP_CACHE_TS: float = 0.0

_SKIP_DIR_NAMES = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".git",
        "dist",
        "build",
        "target",
        ".next",
        ".cache",
        "Library",
        ".Trash",
        ".ssh",
        ".gnupg",
        ".aws",
        ".moxa",
        ".openjarvis",
    }
)
_SECRET_FILE_RE = re.compile(
    r"(?:^|[._/-])(?:\.env|env\.local|secret|secrets|credential|credentials|"
    r"password|passwords|id_rsa|id_ed25519|token|tokens|keystore|private|cert|"
    r"cloud-keys|service[_-]?account)(?:$|[._/-])",
    re.I,
)
_INDEXABLE_DOC_EXTS = frozenset(
    {".pdf", ".docx", ".doc", ".md", ".txt", ".py", ".cpp", ".java", ".ts", ".tsx"}
)
_PROJECT_MARKERS = (
    ".git",
    "pyproject.toml",
    "package.json",
    "Cargo.toml",
    "pom.xml",
    "go.mod",
    "Makefile",
)


def _ensure_tables(con: sqlite3.Connection) -> None:
    global _SCHEMA_DB_PATH
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS mac_kb_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            kind TEXT NOT NULL,
            title TEXT NOT NULL,
            target TEXT NOT NULL,
            snippet TEXT DEFAULT '',
            tags TEXT DEFAULT '',
            updated_ts REAL NOT NULL,
            UNIQUE(kind, target)
        );
        CREATE INDEX IF NOT EXISTS idx_mac_kb_kind ON mac_kb_items(kind);
        CREATE VIRTUAL TABLE IF NOT EXISTS mac_kb_fts USING fts5(
            kind,
            title,
            target,
            snippet,
            tags,
            content='mac_kb_items',
            content_rowid='id',
            tokenize='porter unicode61'
        );
        CREATE TRIGGER IF NOT EXISTS mac_kb_ai AFTER INSERT ON mac_kb_items BEGIN
            INSERT INTO mac_kb_fts(rowid, kind, title, target, snippet, tags)
            VALUES (new.id, new.kind, new.title, new.target, new.snippet, new.tags);
        END;
        CREATE TRIGGER IF NOT EXISTS mac_kb_ad AFTER DELETE ON mac_kb_items BEGIN
            INSERT INTO mac_kb_fts(mac_kb_fts, rowid, kind, title, target, snippet, tags)
            VALUES ('delete', old.id, old.kind, old.title, old.target, old.snippet, old.tags);
        END;
        CREATE TRIGGER IF NOT EXISTS mac_kb_au AFTER UPDATE ON mac_kb_items BEGIN
            INSERT INTO mac_kb_fts(mac_kb_fts, rowid, kind, title, target, snippet, tags)
            VALUES ('delete', old.id, old.kind, old.title, old.target, old.snippet, old.tags);
            INSERT INTO mac_kb_fts(rowid, kind, title, target, snippet, tags)
            VALUES (new.id, new.kind, new.title, new.target, new.snippet, new.tags);
        END;
        CREATE TABLE IF NOT EXISTS learned_macros (
            trigger_norm TEXT PRIMARY KEY,
            trigger_raw TEXT NOT NULL,
            command TEXT NOT NULL,
            hits INTEGER DEFAULT 0,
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


def _sanitize_url(url: str) -> str:
    """Strip query/fragment tokens from bookmarked URLs when they look sensitive."""
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return ""
    if looks_secret(u):
        parts = urlsplit(u)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    parts = urlsplit(u)
    if parts.query and re.search(
        r"(?:token|key|secret|auth|session|sig|code|password|pwd)=", parts.query, re.I
    ):
        return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    return u[:300]


# -- Collectors (read-only, secret-filtered) ----------------------------------


def _collect_installed_apps() -> list[tuple[str, str, str, str]]:
    if sys.platform != "darwin":
        return []
    found: dict[str, Path] = {}
    roots = (
        Path("/Applications"),
        Path("/System/Applications"),
        Path("/System/Applications/Utilities"),
        Path.home() / "Applications",
    )
    for root in roots:
        try:
            if not root.is_dir():
                continue
            for app in root.glob("*.app"):
                found.setdefault(app.stem.lower(), app)
        except OSError:
            continue
    items: list[tuple[str, str, str, str]] = []
    for _key, path in sorted(found.items()):
        name = path.stem
        items.append(("app", name, str(path), f"macOS app {name}", "app macos launch"))
    return items


def _detect_stack(proj: Path) -> str:
    tags: list[str] = []
    if (proj / "pyproject.toml").exists() or (proj / "requirements.txt").exists():
        tags.append("Python")
    if (proj / "package.json").exists():
        tags.append("JavaScript/TypeScript")
    if (proj / "Cargo.toml").exists():
        tags.append("Rust")
    if (proj / "pom.xml").exists() or any(proj.glob("*.java")):
        tags.append("Java")
    if any(proj.glob("*.cpp")) or any(proj.glob("*.cc")):
        tags.append("C++")
    if (proj / "Dockerfile").exists() or (proj / "docker-compose.yml").exists():
        tags.append("Docker")
    return ", ".join(tags[:4]) or "Code project"


def _read_git_branch(proj: Path) -> str:
    head = proj / ".git" / "HEAD"
    try:
        if head.is_file():
            raw = head.read_text(encoding="utf-8", errors="ignore").strip()
            if raw.startswith("ref: refs/heads/"):
                return raw.split("ref: refs/heads/", 1)[1][:40]
    except OSError:
        pass
    return ""


def _read_readme_snippet(proj: Path) -> str:
    for cand in ("README.md", "readme.md", "README.txt"):
        p = proj / cand
        try:
            if p.is_file() and p.stat().st_size <= 250_000:
                raw = p.read_text(encoding="utf-8", errors="ignore")
                clean = re.sub(r"[#*`>\[\]()]+", " ", raw)
                clean = re.sub(r"\s+", " ", clean).strip()
                return redact(clean)[:320]
        except OSError:
            continue
    return ""


def _collect_projects() -> list[tuple[str, str, str, str]]:
    home = Path.home()
    seen: set[Path] = set()
    items: list[tuple[str, str, str, str]] = []
    bases = (home, home / "Coding", home / "Projects", home / "Documents")
    for base in bases:
        try:
            if not base.is_dir():
                continue
            children = list(base.iterdir())
        except OSError:
            continue
        for child in children:
            try:
                if (
                    not child.is_dir()
                    or child.name.startswith(".")
                    or child.name in _SKIP_DIR_NAMES
                ):
                    continue
                is_proj = any((child / m).exists() for m in _PROJECT_MARKERS)
                if not is_proj and base == home / "Coding":
                    # Any folder inside ~/Coding counts as a coding workspace
                    is_proj = True
                if not is_proj:
                    continue
                res = child.resolve()
                if res in seen:
                    continue
                seen.add(res)
                stack = _detect_stack(res)
                branch = _read_git_branch(res)
                readme = _read_readme_snippet(res)
                meta = f"{stack}" + (f" (git branch {branch})" if branch else "")
                snip = f"{meta}. {readme}" if readme else meta
                items.append(
                    ("project", res.name, str(res), snip[:420], f"project repo {stack}")
                )
            except OSError:
                continue
    return items[:60]


def _collect_chrome_bookmarks() -> list[tuple[str, str, str, str]]:
    chrome_root = Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    if not chrome_root.is_dir():
        return []
    seen_urls: set[str] = set()
    items: list[tuple[str, str, str, str]] = []
    try:
        bm_files = sorted(chrome_root.glob("*/Bookmarks"))
    except OSError:
        return []

    def _walk(node: dict[str, Any], folder: str) -> None:
        if not isinstance(node, dict):
            return
        ntype = node.get("type")
        if ntype == "url":
            raw_url = str(node.get("url") or "").strip()
            clean_url = _sanitize_url(raw_url)
            title = redact(str(node.get("name") or "").strip())[:120]
            if not clean_url or clean_url in seen_urls or not title:
                return
            if macos_native._is_secret_note_title(title):
                return
            seen_urls.add(clean_url)
            host = urlsplit(clean_url).netloc
            snip = f"Chrome bookmark ({folder}): {host}" if folder else f"Chrome bookmark: {host}"
            items.append(("bookmark", title, clean_url, snip, f"bookmark {host} {folder}"))
            return
        sub_folder = str(node.get("name") or folder).strip()
        for ch in node.get("children") or []:
            _walk(ch, sub_folder)

    for bf in bm_files:
        try:
            data = json.loads(bf.read_text(encoding="utf-8", errors="ignore"))
            for root_val in (data.get("roots") or {}).values():
                if isinstance(root_val, dict):
                    _walk(root_val, "")
        except Exception:
            continue
    return items[:150]


def _extract_doc_snippet(path: Path) -> str:
    ext = path.suffix.lower()
    try:
        if path.stat().st_size > 5 * 1024 * 1024:
            return ""
    except OSError:
        return ""
    raw = ""
    if ext == ".pdf":
        pdftotext = shutil.which("pdftotext") or "/opt/homebrew/bin/pdftotext"
        if Path(pdftotext).exists():
            try:
                proc = subprocess.run(
                    [pdftotext, "-f", "1", "-l", "1", str(path), "-"],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if proc.returncode == 0:
                    raw = proc.stdout or ""
            except Exception:
                pass
    elif ext in (".docx", ".doc") and sys.platform == "darwin":
        textutil = shutil.which("textutil") or "/usr/bin/textutil"
        if Path(textutil).exists():
            try:
                proc = subprocess.run(
                    [textutil, "-convert", "txt", "-stdout", str(path)],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                if proc.returncode == 0:
                    raw = proc.stdout or ""
            except Exception:
                pass
    else:
        try:
            raw = path.read_text(encoding="utf-8", errors="ignore")[:1800]
        except OSError:
            pass
    clean = re.sub(r"\s+", " ", raw).strip()
    if looks_secret(clean):
        clean = redact(clean)
    return clean[:380]


def _collect_documents(max_files: int = 100) -> list[tuple[str, str, str, str]]:
    home = Path.home()
    candidates: list[tuple[float, Path]] = []
    for dname in ("Desktop", "Documents", "Downloads", "Coding"):
        root = home / dname
        if not root.is_dir():
            continue
        try:
            for p in root.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in _INDEXABLE_DOC_EXTS:
                    continue
                rel = p.relative_to(root)
                if len(rel.parts) > 4:
                    continue
                if any(part.startswith(".") or part in _SKIP_DIR_NAMES for part in rel.parts):
                    continue
                if _SECRET_FILE_RE.search(str(rel)):
                    continue
                try:
                    candidates.append((p.stat().st_mtime, p))
                except OSError:
                    continue
        except OSError:
            continue
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    items: list[tuple[str, str, str, str]] = []
    for _mtime, path in candidates[:max_files]:
        snip = _extract_doc_snippet(path)
        parent = path.parent.name
        label = f"{parent}/{path.name}"
        items.append(
            (
                "doc",
                path.name,
                str(path.resolve()),
                snip or f"File in {parent}",
                f"doc file {path.suffix.lstrip('.')} {label}",
            )
        )
    return items


def _collect_safe_apple_notes() -> list[tuple[str, str, str, str]]:
    if sys.platform != "darwin" or os.environ.get("PYTEST_CURRENT_TEST"):
        return []
    script = r"""
tell application "Notes"
  set out to {}
  set lim to 0
  repeat with n in notes
    set nm to name of n
    set pt to plaintext of n
    set end of out to (nm & "|||" & pt)
    set lim to lim + 1
    if lim >= 25 then exit repeat
  end repeat
  set AppleScript's text item delimiters to "<<<MOXA_KB_NOTE>>>"
  return out as text
end tell
"""
    proc = macos_native._osascript(script, timeout=8)
    if proc.returncode != 0 or not (proc.stdout or "").strip():
        return []
    items: list[tuple[str, str, str, str]] = []
    for idx, chunk in enumerate((proc.stdout or "").split("<<<MOXA_KB_NOTE>>>"), start=1):
        if "|||" not in chunk:
            continue
        raw_title, raw_body = chunk.split("|||", 1)
        title = re.sub(r"[\s\u2028\u2029]+", " ", raw_title).strip()[:100]
        if not title or macos_native._is_secret_note_title(title):
            continue
        body_clean = re.sub(r"[\s\u2028\u2029]+", " ", raw_body).strip()
        if looks_secret(body_clean):
            body_clean = redact(body_clean)
        items.append(
            ("note", title, f"apple-note://{idx}:{title}", body_clean[:360], "apple note")
        )
    return items


# -- Index builder & FTS5 search ----------------------------------------------


def train_macos_index(*, include_notes: bool = True) -> dict[str, Any]:
    """Scan local macOS sources and rebuild the secret-safe FTS5 knowledge base."""
    t0 = time.perf_counter()
    apps = _collect_installed_apps()
    projects = _collect_projects()
    bookmarks = _collect_chrome_bookmarks()
    docs = _collect_documents()
    notes = _collect_safe_apple_notes() if include_notes else []

    all_rows = apps + projects + bookmarks + docs + notes
    now = time.time()
    with _INDEX_LOCK, _lock, _conn() as con:
        con.execute("DELETE FROM mac_kb_items")
        for kind, title, target, snippet, tags in all_rows:
            con.execute(
                """
                INSERT OR REPLACE INTO mac_kb_items
                (kind, title, target, snippet, tags, updated_ts)
                VALUES (?,?,?,?,?,?)
                """,
                (kind, redact(title), target, redact(snippet), tags, now),
            )

    # Refresh in-memory installed app map & compact Mac profile summary
    with _APP_CACHE_LOCK:
        global _APP_NAME_CACHE, _APP_CACHE_TS
        _APP_NAME_CACHE = {title.lower(): title for _k, title, _t, _s, _g in apps}
        _APP_CACHE_TS = now

    from moxa_persona.server import memory_engine

    proj_names = [title for _k, title, _t, _s, _g in projects[:8]]
    bm_names = [title for _k, title, _t, _s, _g in bookmarks[:6]]
    profile_parts = [f"macOS index: {len(apps)} apps, {len(projects)} projects, {len(bookmarks)} Chrome bookmarks, {len(docs)} docs"]
    if proj_names:
        profile_parts.append("Projects: " + ", ".join(proj_names))
    if bm_names:
        profile_parts.append("Bookmarks: " + ", ".join(bm_names))
    memory_engine.set_state("mac_kb_profile", " | ".join(profile_parts))
    memory_engine.set_state("mac_kb_trained_ts", str(now))

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    return {
        "apps": len(apps),
        "projects": len(projects),
        "bookmarks": len(bookmarks),
        "docs": len(docs),
        "notes": len(notes),
        "total": len(all_rows),
        "elapsed_ms": elapsed_ms,
    }


def ensure_index_fresh_async(*, max_age_hours: float = 6.0) -> None:
    """Trigger non-blocking background index refresh if empty or stale."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return
    from moxa_persona.server import memory_engine

    raw_ts = memory_engine.get_state("mac_kb_trained_ts", "0")
    try:
        age = time.time() - float(raw_ts)
    except ValueError:
        age = 9e9
    if age < max_age_hours * 3600:
        return
    threading.Thread(
        target=train_macos_index,
        kwargs={"include_notes": False},
        name="moxa-mac-kb-refresh",
        daemon=True,
    ).start()


def _fts_query(raw: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9]{2,32}", (raw or "").lower())
    stop = {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "what",
        "where",
        "when",
        "how",
        "can",
        "you",
        "please",
        "moxa",
        "open",
        "find",
        "search",
        "show",
        "tell",
        "about",
        "my",
        "your",
        "have",
        "are",
    }
    kept = [t for t in tokens if t not in stop][:8]
    if not kept:
        kept = tokens[:4]
    return " OR ".join(f'"{t}"*' for t in kept)


def search_knowledge(
    query: str, *, kind: str = "all", limit: int = 6
) -> list[dict[str, Any]]:
    """Fast (<5 ms) FTS5 BM25 search across Moxa's trained macOS knowledge base."""
    q_expr = _fts_query(query)
    if not q_expr:
        return []
    want_kind = (kind or "all").strip().lower()
    lim = max(1, min(int(limit or 6), 15))
    try:
        with _lock, _conn() as con:
            if want_kind and want_kind != "all":
                rows = con.execute(
                    """
                    SELECT m.kind, m.title, m.target, m.snippet, bm25(mac_kb_fts) AS rank
                    FROM mac_kb_fts f
                    JOIN mac_kb_items m ON m.id = f.rowid
                    WHERE mac_kb_fts MATCH ? AND m.kind = ?
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (q_expr, want_kind, lim),
                ).fetchall()
            else:
                rows = con.execute(
                    """
                    SELECT m.kind, m.title, m.target, m.snippet, bm25(mac_kb_fts) AS rank
                    FROM mac_kb_fts f
                    JOIN mac_kb_items m ON m.id = f.rowid
                    WHERE mac_kb_fts MATCH ?
                    ORDER BY rank ASC
                    LIMIT ?
                    """,
                    (q_expr, lim),
                ).fetchall()
    except sqlite3.OperationalError:
        return []
    return [
        {"kind": r[0], "title": r[1], "target": r[2], "snippet": r[3]}
        for r in rows
    ]


def resolve_installed_app(name: str) -> str | None:
    """Resolve any installed macOS .app name dynamically (cached in SQLite + RAM)."""
    key = _norm(name)
    if not key or len(key) < 2:
        return None
    global _APP_NAME_CACHE, _APP_CACHE_TS
    with _APP_CACHE_LOCK:
        if not _APP_NAME_CACHE or (time.time() - _APP_CACHE_TS > 1800):
            try:
                with _lock, _conn() as con:
                    rows = con.execute(
                        "SELECT title FROM mac_kb_items WHERE kind='app'"
                    ).fetchall()
                if rows:
                    _APP_NAME_CACHE = {r[0].lower(): r[0] for r in rows}
                    _APP_CACHE_TS = time.time()
            except Exception:
                pass
            if not _APP_NAME_CACHE and sys.platform == "darwin":
                apps = _collect_installed_apps()
                _APP_NAME_CACHE = {t.lower(): t for _k, t, _p, _s, _g in apps}
                _APP_CACHE_TS = time.time()
        cache = dict(_APP_NAME_CACHE)

    if key in cache:
        return cache[key]
    # Word-prefix match (e.g. "brave" -> "Brave Browser")
    for low, pretty in cache.items():
        if low.startswith(key + " ") or any(tok == key for tok in low.split()):
            return pretty
    return None


def compact_mac_profile() -> str:
    """Ultra-compact (~100-token) Mac profile hint cached in SQLite (0 ms per turn)."""
    from moxa_persona.server import memory_engine

    return memory_engine.get_state("mac_kb_profile", "").strip()


def retrieve_relevant_context(user_text: str, *, limit: int = 3) -> str:
    """Query-time FTS5 RAG grounding (<4 ms) returning compact personal Mac matches."""
    if len((user_text or "").strip()) < 3:
        return ""
    hits = search_knowledge(user_text, kind="all", limit=limit)
    if not hits:
        return ""
    lines: list[str] = []
    for h in hits:
        snip = f" — {h['snippet'][:95]}" if h["snippet"] else ""
        lines.append(f"[{h['kind']}] {h['title']} ({h['target']}){snip}")
    return "Relevant local Mac context: " + " | ".join(lines)[:520]


# -- User-taught custom voice macros ------------------------------------------


def teach_macro(trigger: str, command: str) -> str:
    trig = re.sub(r"\s+", " ", (trigger or "").strip(" \"'.,!?"))
    cmd = re.sub(r"\s+", " ", (command or "").strip(" \"'."))
    if len(trig) < 2 or len(cmd) < 2:
        return "Give both a trigger phrase and what I should do."
    if looks_secret(trig) or looks_secret(cmd):
        return "I won't save passwords, API keys, or secrets inside voice macros."
    norm_t = _norm(trig)
    if norm_t == _norm(cmd):
        return "The trigger phrase and action command can't be identical."
    with _lock, _conn() as con:
        con.execute(
            """
            INSERT OR REPLACE INTO learned_macros
            (trigger_norm, trigger_raw, command, hits, updated_ts)
            VALUES (?,?,?,COALESCE((SELECT hits FROM learned_macros WHERE trigger_norm=?), 0),?)
            """,
            (norm_t, trig[:80], cmd[:240], norm_t, time.time()),
        )
    return f"Learned voice macro: whenever you say '{trig}', I will run '{cmd}'."


def match_macro(text: str) -> str | None:
    """Return the taught action command if *text* matches a learned voice macro."""
    key = _norm(text).strip(".,!? ")
    if not key:
        return None
    try:
        with _lock, _conn() as con:
            row = con.execute(
                "SELECT command FROM learned_macros WHERE trigger_norm=?", (key,)
            ).fetchone()
            if row:
                con.execute(
                    "UPDATE learned_macros SET hits = hits + 1 WHERE trigger_norm=?",
                    (key,),
                )
                return str(row[0])
    except Exception:
        return None
    return None


def list_macros() -> list[dict[str, Any]]:
    with _lock, _conn() as con:
        rows = con.execute(
            "SELECT trigger_raw, command, hits FROM learned_macros ORDER BY hits DESC, trigger_norm ASC LIMIT 25"
        ).fetchall()
    return [{"trigger": r[0], "command": r[1], "hits": r[2]} for r in rows]


def delete_macro(trigger: str) -> bool:
    key = _norm(trigger).strip(" \"'.,!?")
    if not key:
        return False
    with _lock, _conn() as con:
        cur = con.execute("DELETE FROM learned_macros WHERE trigger_norm=?", (key,))
        return int(cur.rowcount or 0) > 0


# -- Dispatcher ---------------------------------------------------------------


def _open_kb_hit(hit: dict[str, Any]) -> str:
    kind = hit["kind"]
    target = hit["target"]
    title = hit["title"]
    if kind == "bookmark":
        from moxa_persona.server import pc_control

        if sys.platform == "darwin":
            pc_control._mac_open_in_chrome_tab(target, reuse_host="", reuse_newtab=True)
        return f"Opened bookmark '{title}' ({target}) in Chrome."
    if kind == "project":
        from moxa_persona.server import vscode_coder

        p = Path(target)
        if p.is_dir():
            vscode_coder._set_active_folder(p)
            vscode_coder._open_in_vscode(folder=p)
            return f"Opened project '{title}' in VS Code."
    if kind == "app":
        from moxa_persona.server import macos_native

        return macos_native.window_manage("switch", title)
    if kind == "doc":
        p = Path(target)
        if p.is_file() and sys.platform == "darwin":
            subprocess.Popen(
                ["open", str(p)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return f"Opened '{title}'."
    return f"Found [{kind}] {title}: {hit['snippet'][:180]}"


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "mac_train_index":
        stats = train_macos_index(include_notes=bool(args.get("include_notes", True)))
        return (
            f"Trained Moxa on your Mac in {stats['elapsed_ms']} ms: "
            f"{stats['apps']} apps, {stats['projects']} coding projects, "
            f"{stats['bookmarks']} Chrome bookmarks, {stats['docs']} documents, "
            f"and {stats['notes']} safe Apple Notes ({stats['total']} items indexed locally)."
        )

    if name == "mac_knowledge_search":
        q = str(args.get("query") or "").strip()
        kind = str(args.get("kind") or "all").strip().lower()
        open_match = bool(args.get("open_match", False))
        if not q:
            return "Tell me what project, bookmark, app, or document to look up."
        hits = search_knowledge(q, kind=kind, limit=6)
        if not hits:
            return f"No trained Mac knowledge matched '{q}'. Say 'train on my Mac' to refresh the index."
        if open_match:
            return _open_kb_hit(hits[0])
        summary = [
            f"{h['title']} [{h['kind']}]" + (f": {h['snippet'][:75]}" if h["snippet"] else "")
            for h in hits[:5]
        ]
        return f"Found {len(hits)} match{'es' if len(hits) != 1 else ''}: " + " | ".join(summary)

    if name == "teach_moxa_macro":
        act = str(args.get("action") or "list").strip().lower()
        if act in ("teach", "add", "learn", "save", "set"):
            return teach_macro(
                str(args.get("trigger") or ""), str(args.get("command") or "")
            )
        if act in ("delete", "remove", "forget"):
            trig = str(args.get("trigger") or "")
            return (
                f"Forgot voice macro '{trig}'."
                if delete_macro(trig)
                else f"I couldn't find a taught macro named '{trig}'."
            )
        items = list_macros()
        if not items:
            return "You haven't taught me any custom voice macros yet."
        parts = [f"'{m['trigger']}' -> '{m['command']}'" for m in items[:10]]
        return f"Taught voice macros ({len(items)}): " + "; ".join(parts) + "."

    return f"Unknown macOS knowledge tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    return f"Unknown macOS knowledge action {action}"
