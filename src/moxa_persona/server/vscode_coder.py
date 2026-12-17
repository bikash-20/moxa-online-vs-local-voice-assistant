"""Moxa Coding AGI module: VS Code automation, folder/file creation, AI code generation
(C++, Python, Java, JS/TS, C, HTML/CSS, etc.), and safe local compile/run verification.

Same tool interface as pc_control / assistant_tools: TOOLS, NAMES, run(name, args, said),
and execute(action, args). Works seamlessly in both Online (OpenRouter / OmniRoute) and
100% Local Offline (Ollama) modes.

Safety:
- Confines all folder/file writes to the configured coding workspace (default ~/Coding if
  present, else ~/MoxaWorkspace) or explicit safe user folders (Desktop, Documents,
  Downloads, Coding, projects, MoxaWorkspace).
- Rejects path traversal, dotfiles/secret files (.env, keys), and system directories.
- Code execution runs with a strict timeout inside the file's directory only.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

from moxa_persona.server.moxa_safety import _lock, db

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
        "vscode_open",
        "Open Visual Studio Code cleanly. Pass 'folder' ONLY when the user explicitly asks to open a specific folder or workspace; leave 'folder' empty for plain 'open VS Code'.",
        {"folder": _S},
    ),
    _fn(
        "vscode_create_folder",
        "Create a project folder inside the user's coding workspace (or Desktop/Documents/Coding), "
        "set it as the active coding folder, and open it in VS Code.",
        {
            "name": {
                "type": "string",
                "description": "Folder name (e.g. 'DSA', 'Algorithms', 'JavaLab')",
            },
            "parent": {
                "type": "string",
                "description": "Optional parent location ('Coding', 'Desktop', 'Documents', 'projects')",
            },
            "open_in_vscode": _B,
        },
        ["name"],
    ),
    _fn(
        "vscode_create_file",
        "Create a source code file (e.g. binary_search.cpp, main.py, QuickSort.java) inside the active "
        "or specified VS Code folder, optionally write AI-generated runnable code for a topic, and open it in VS Code.",
        {
            "filename": {
                "type": "string",
                "description": "File name with or without extension (e.g. 'binary_search.cpp', 'main.py', 'QuickSort.java')",
            },
            "language": {
                "type": "string",
                "description": "Optional language hint ('cpp', 'python', 'java', 'c', 'javascript', 'typescript', 'html', 'css')",
            },
            "folder": {
                "type": "string",
                "description": "Optional folder name (defaults to the active VS Code folder)",
            },
            "topic": {
                "type": "string",
                "description": "Optional topic or coding task to generate complete runnable code for",
            },
            "code": {
                "type": "string",
                "description": "Optional exact source code to write directly into the file",
            },
            "open_in_vscode": _B,
        },
        ["filename"],
    ),
    _fn(
        "vscode_write_code",
        "Write, generate, or update runnable code on any programming topic (C++, Python, Java, JS/TS, etc.) "
        "into the active or named VS Code file, creating the folder/file if needed, and open it in VS Code.",
        {
            "topic": {
                "type": "string",
                "description": "Programming topic, algorithm, or edit instruction (e.g. 'binary search', 'Dijkstra shortest path', 'REST API')",
            },
            "filename": {
                "type": "string",
                "description": "Optional target filename (auto-named from topic if omitted and no active file matches)",
            },
            "language": {
                "type": "string",
                "description": "Programming language ('cpp', 'python', 'java', 'c', 'javascript', 'typescript', etc.)",
            },
            "folder": {
                "type": "string",
                "description": "Optional folder name inside workspace",
            },
            "mode": {
                "type": "string",
                "description": "'write' (replace/create, default) or 'update' (modify existing file)",
            },
            "code": {
                "type": "string",
                "description": "Optional exact code to write instead of generating",
            },
            "verify": {
                "type": "boolean",
                "description": "True to compile/run immediately and auto-fix any compile/runtime errors (self-healing loop)",
            },
        },
        ["topic"],
    ),
    _fn(
        "vscode_fix_code",
        "Compile/run the active or named VS Code file and automatically fix any compilation or runtime errors (up to 2 self-heal retries).",
        {"filename": _S, "folder": _S},
    ),
    _fn(
        "vscode_read_file",
        "Read the source code of the active or named file in the user's VS Code workspace so Moxa can explain or review it.",
        {"filename": _S, "folder": _S},
    ),
    _fn(
        "vscode_list_files",
        "List folders and code files in the active VS Code workspace folder.",
        {"folder": _S},
    ),
    _fn(
        "vscode_run_file",
        "Compile (for C++/C/Java) and run the active or named code file safely and return its output.",
        {"filename": _S, "folder": _S},
    ),
    _fn(
        "vscode_delete_file",
        "Delete a code file inside the user's coding workspace by moving it to Trash "
        "(asks the user to confirm first). Omit filename to target the active file.",
        {
            "filename": {
                "type": "string",
                "description": "File name to delete (e.g. 'main.cpp', 'app.py', 'QuickSort.java', or empty for current file)",
            },
            "folder": {
                "type": "string",
                "description": "Optional folder name containing the file",
            },
        },
    ),
    _fn(
        "vscode_delete_folder",
        "Delete a project folder inside the user's coding workspace by moving it to Trash "
        "(asks the user to confirm first; never deletes workspace roots like Coding/Desktop/Documents).",
        {
            "name": {
                "type": "string",
                "description": "Folder name to delete (e.g. 'DSA', 'Algorithms', or empty for current subfolder)",
            },
            "parent": {
                "type": "string",
                "description": "Optional parent location ('Coding', 'Desktop', 'Documents', 'projects')",
            },
        },
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

# -- language & extension normalization ---------------------------------------

_LANG_TO_EXT: dict[str, str] = {
    "cpp": ".cpp",
    "c++": ".cpp",
    "c plus plus": ".cpp",
    "cplusplus": ".cpp",
    "cxx": ".cpp",
    "cc": ".cpp",
    "python": ".py",
    "py": ".py",
    "java": ".java",
    "c": ".c",
    "javascript": ".js",
    "js": ".js",
    "node": ".js",
    "typescript": ".ts",
    "ts": ".ts",
    "html": ".html",
    "css": ".css",
    "rust": ".rs",
    "rs": ".rs",
    "go": ".go",
    "golang": ".go",
    "sql": ".sql",
    "shell": ".sh",
    "bash": ".sh",
    "sh": ".sh",
    "json": ".json",
    "markdown": ".md",
    "md": ".md",
    "txt": ".txt",
}

_EXT_TO_LANG: dict[str, str] = {
    ".cpp": "C++",
    ".cc": "C++",
    ".cxx": "C++",
    ".hpp": "C++",
    ".py": "Python",
    ".java": "Java",
    ".c": "C",
    ".h": "C",
    ".js": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript",
    ".tsx": "TypeScript",
    ".html": "HTML",
    ".css": "CSS",
    ".rs": "Rust",
    ".go": "Go",
    ".sql": "SQL",
    ".sh": "Bash",
    ".json": "JSON",
    ".md": "Markdown",
    ".txt": "Text",
}

_SAFE_PARENT_ALIASES: dict[str, str] = {
    "coding": "Coding",
    "code": "Coding",
    "desktop": "Desktop",
    "documents": "Documents",
    "docs": "Documents",
    "downloads": "Downloads",
    "projects": "projects",
    "project": "projects",
    "workspace": "MoxaWorkspace",
    "moxaworkspace": "MoxaWorkspace",
}

_BLOCKED_NAMES = re.compile(
    r"(^\.|^\s*$|\.env$|\.pem$|\.key$|\.p12$|password|secret|credential|cloud-keys|id_rsa|id_ed25519)",
    re.I,
)


def _kv(key: str, value: str | None = None) -> str | None:
    try:
        with _lock, db() as con:
            if value is not None:
                con.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, value))
                return value
            row = con.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
            return row[0] if row else None
    except Exception:
        return value


def workspace_root() -> Path:
    """Return the user's primary coding workspace directory (created on demand)."""
    env_dir = os.environ.get("MOXA_CODE_WORKSPACE", "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    home = Path.home()
    for candidate in ("Coding", "projects", "MoxaWorkspace"):
        p = home / candidate
        if p.is_dir():
            return p.resolve()
    return (home / "MoxaWorkspace").resolve()


def _allowed_roots() -> list[Path]:
    home = Path.home().resolve()
    roots = [workspace_root()]
    for name in ("Coding", "Desktop", "Documents", "Downloads", "projects", "MoxaWorkspace"):
        roots.append((home / name).resolve())
    return list(dict.fromkeys(roots))


def _is_within_allowed(path: Path) -> bool:
    rp = path.resolve()
    for root in _allowed_roots():
        try:
            rp.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _is_safe_to_delete(path: Path) -> bool:
    """True only when *path* is a non-hidden file/folder strictly inside an allowed workspace root."""
    if not path.exists():
        return False
    rp = path.resolve()
    home = Path.home().resolve()
    if rp == home or rp in _allowed_roots():
        return False
    if rp.name.startswith(".") or _BLOCKED_NAMES.search(rp.name):
        return False
    # Never delete Moxa's own codebase or config directory
    for protected in (home / "Moxa", home / ".moxa"):
        pr = protected.resolve()
        if rp == pr or pr in rp.parents or rp in pr.parents:
            return False
    return _is_within_allowed(rp)


def _move_to_trash(target: Path) -> str:
    """Move *target* to macOS Trash (recoverable) or delete safely on other OSes."""
    rp = target.resolve()
    if sys.platform == "darwin":
        trash_dir = Path.home() / ".Trash"
        if trash_dir.is_dir() and os.access(trash_dir, os.W_OK):
            dest = trash_dir / rp.name
            if dest.exists():
                import time as _t

                stem = rp.stem if rp.is_file() else rp.name
                suf = rp.suffix if rp.is_file() else ""
                dest = trash_dir / f"{stem}_{int(_t.time())}{suf}"
            try:
                shutil.move(str(rp), str(dest))
                return "Trash"
            except OSError:
                pass
        # Fallback: macOS Finder trash via AppleScript
        safe_p = str(rp).replace("\\", "\\\\").replace('"', '\\"')
        proc = subprocess.run(
            [
                "osascript",
                "-e",
                f'tell application "Finder" to delete POSIX file "{safe_p}"',
            ],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode == 0 and not rp.exists():
            return "Trash"
    # Non-macOS or fallback when Trash is unavailable (e.g. sandboxed tmp_path in tests)
    if rp.is_dir():
        shutil.rmtree(rp)
    else:
        rp.unlink()
    return "deleted"


def _clear_active_if_deleted(deleted: Path) -> None:
    dr = deleted.resolve()
    cur_file = _active_file()
    if cur_file is not None:
        cr = cur_file.resolve()
        if cr == dr or dr in cr.parents:
            _kv("vscode_active_file", "")
    cur_dir = _kv("vscode_active_folder")
    if cur_dir:
        cd = Path(cur_dir).resolve()
        if cd == dr or dr in cd.parents:
            parent = dr.parent
            if parent.is_dir() and _is_within_allowed(parent):
                _set_active_folder(parent)
            else:
                _set_active_folder(workspace_root())


def _match_file_in_dir(
    directory: Path,
    raw: str,
    clean_name: str,
    want_raw: str,
    want_snake: str,
    want_stem: str,
    want_collapsed: str,
) -> Path | None:
    if not directory.is_dir():
        return None
    files = [
        p
        for p in sorted(directory.iterdir())
        if p.is_file() and not p.name.startswith(".") and _is_within_allowed(p)
    ]
    # Tier 1: exact filename match (case-insensitive; preserves true on-disk casing on macOS)
    for p in files:
        if p.name.lower() in (want_raw, want_snake, clean_name.lower()):
            return p.resolve()
    # Tier 2: exact stem match (e.g. "binary search" -> "binary_search.cpp")
    raw_stem = Path(raw).stem.lower()
    raw_stem_snake = re.sub(r"\s+", "_", raw_stem)
    for p in files:
        if p.stem.lower() in (want_stem, raw_stem, raw_stem_snake):
            return p.resolve()
    # Tier 3: collapsed alphanumeric stem match (e.g. "binary search" -> "binarysearch.cpp")
    if want_collapsed:
        for p in files:
            if re.sub(r"[^a-z0-9]", "", p.stem.lower()) == want_collapsed:
                return p.resolve()
    return None


def _find_existing_file(raw_file: str, folder_arg: str = "") -> Path | None:
    if not raw_file.strip():
        return _active_file()
    raw = raw_file.strip().strip("'\"`.,!?")
    clean_name, _ = normalize_filename(raw)
    want_raw = raw.lower()
    want_snake = re.sub(r"\s+", "_", want_raw)
    want_stem = Path(clean_name).stem.lower()
    want_collapsed = re.sub(r"[^a-z0-9]", "", want_stem)

    search_dirs: list[Path] = []
    if folder_arg:
        found_dir = _find_existing_folder(folder_arg)
        search_dirs.append(found_dir if found_dir is not None else _resolve_folder(folder_arg))
    else:
        search_dirs.extend([_active_folder(), workspace_root()])
        root = workspace_root()
        if root.is_dir():
            for child in sorted(root.iterdir()):
                if child.is_dir() and not child.name.startswith("."):
                    search_dirs.append(child)

    seen: set[Path] = set()
    for d in search_dirs:
        rd = d.resolve()
        if rd in seen:
            continue
        seen.add(rd)
        hit = _match_file_in_dir(
            rd, raw, clean_name, want_raw, want_snake, want_stem, want_collapsed
        )
        if hit is not None:
            return hit
    return None


def _find_existing_folder(raw_name: str, parent: str = "") -> Path | None:
    if not raw_name.strip():
        return _active_folder()
    stripped = raw_name.strip().strip("'\"`.,!?")
    folder_name = sanitize_folder_name(stripped)
    raw_snake = re.sub(r"\s+", "_", stripped)
    home = Path.home().resolve()
    parent_key = (parent or "").strip().lower()
    search_bases: list[Path] = []
    if parent_key in _SAFE_PARENT_ALIASES:
        search_bases.append((home / _SAFE_PARENT_ALIASES[parent_key]).resolve())
    else:
        cur = _active_folder()
        search_bases.extend([workspace_root(), cur])
        if cur.parent != cur and _is_within_allowed(cur.parent):
            search_bases.append(cur.parent)
    wants = {
        stripped.lower(),
        raw_snake.lower(),
        folder_name.lower(),
        re.sub(r"\s+", " ", stripped.lower()).strip(),
    }
    seen: set[Path] = set()
    for base in search_bases:
        if base in seen or not base.is_dir():
            continue
        seen.add(base)
        children = [
            child
            for child in sorted(base.iterdir())
            if child.is_dir() and not child.name.startswith(".") and _is_within_allowed(child)
        ]
        # Prefer exact literal/underscored name first (allows deleting folders like "name_Dsa")
        # while always returning the real on-disk casing (avoids macOS APFS case-preserving quirks).
        exact_targets = [
            t.lower() for t in dict.fromkeys((stripped, raw_snake, folder_name)) if t
        ]
        for target_low in exact_targets:
            for child in children:
                if child.name.lower() == target_low:
                    return child.resolve()
        for child in children:
            c_low = child.name.strip().lower()
            c_snake = re.sub(r"\s+", "_", c_low)
            if c_low in wants or c_snake in wants:
                return child.resolve()
    return None


def _active_folder() -> Path:
    saved = _kv("vscode_active_folder")
    if saved:
        p = Path(saved)
        if p.is_dir() and _is_within_allowed(p):
            return p
    root = workspace_root()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _set_active_folder(folder: Path) -> None:
    resolved = str(folder.resolve())
    _kv("vscode_active_folder", resolved)
    try:
        from moxa_persona.server import memory_engine

        memory_engine.record_workspace_activity(project_path=resolved)
    except Exception:
        pass


def _active_file() -> Path | None:
    saved = _kv("vscode_active_file")
    if saved:
        p = Path(saved)
        if p.is_file() and _is_within_allowed(p):
            return p
    return None


def _set_active_file(file_path: Path) -> None:
    resolved = str(file_path.resolve())
    _kv("vscode_active_file", resolved)
    _set_active_folder(file_path.parent)
    try:
        from moxa_persona.server import memory_engine

        memory_engine.record_workspace_activity(
            project_path=str(file_path.parent.resolve()), file_path=resolved
        )
    except Exception:
        pass


def sanitize_folder_name(raw: str) -> str:
    cleaned = re.sub(
        r"^(?:a\s+|the\s+|my\s+|new\s+)?(?:(?:folder|directory|project)\s+)?(?:called|named|name)\s+",
        "",
        str(raw or "").strip(),
        flags=re.I,
    )
    cleaned = re.sub(
        r"^(?:a\s+|the\s+|my\s+|new\s+)?(?:folder|directory|project)\s+",
        "",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(r"\s+(?:folder|directory|project)$", "", cleaned, flags=re.I)
    cleaned = re.sub(r"[\\/:*?\"<>|]+", " ", cleaned)
    cleaned = re.sub(r"\.{2,}", "", cleaned).strip(" .-")
    if not cleaned:
        return "moxa_project"
    # Keep single-word names verbatim (e.g. DSA, Lab1); join multi-word cleanly with underscores
    if " " in cleaned:
        cleaned = re.sub(r"\s+", "_", cleaned)
    return cleaned[:64]


def _to_pascal_case(stem: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", stem) if p]
    if not parts:
        return "Main"
    out = "".join(p[0].upper() + p[1:] for p in parts)
    if out[0].isdigit():
        out = "App" + out
    return out[:60]


def _to_snake_case(stem: str) -> str:
    s = re.sub(r"[^A-Za-z0-9_-]+", "_", stem.strip())
    s = re.sub(r"_+", "_", s).strip("_-")
    return (s or "main")[:60]


def normalize_filename(raw_name: str, language: str = "", topic: str = "") -> tuple[str, str]:
    """Normalize spoken or typed filenames (e.g. 'binary search dot cpp' -> 'binary_search.cpp').

    Returns ``(clean_filename, language_display_name)``.
    """
    text = str(raw_name or "").strip().strip("'\"`.,!?")
    # Convert spoken "dot cpp" / "dot c plus plus" / "dot py" / "dot java"
    text = re.sub(
        r"\s+dot\s+(c\s*\+\+|c\s+plus\s+plus|cpp|cxx|cc|py|python|java|js|javascript|ts|typescript|html|css|rs|rust|go|sql|sh|c|json|md|txt)\b",
        lambda m: _LANG_TO_EXT.get(
            re.sub(r"\s+", " ", m.group(1).lower()), "." + m.group(1).lower()
        ),
        text,
        flags=re.I,
    )
    # Handle trailing "c plus plus" or "c++" right after a dot
    text = re.sub(r"\.(c\s*\+\+|c\s+plus\s+plus|cplusplus)$", ".cpp", text, flags=re.I)
    text = re.sub(r"\.python$", ".py", text, flags=re.I)
    text = re.sub(r"\.javascript$", ".js", text, flags=re.I)
    text = re.sub(r"\.typescript$", ".ts", text, flags=re.I)

    ext = ""
    stem = text
    m_ext = re.search(r"(\.[A-Za-z0-9]{1,6})$", text)
    if m_ext and m_ext.group(1).lower() in _EXT_TO_LANG:
        ext = m_ext.group(1).lower()
        stem = text[: m_ext.start()].strip()

    lang_key = re.sub(r"\s+", " ", str(language or "").strip().lower())
    if not ext and lang_key in _LANG_TO_EXT:
        ext = _LANG_TO_EXT[lang_key]
    if not ext:
        # Check if language is embedded in raw_name (e.g. "cpp binary search")
        for lk, le in _LANG_TO_EXT.items():
            if re.search(rf"\b{re.escape(lk)}\b", text.lower()) and len(lk) >= 2:
                ext = le
                stem = re.sub(rf"\b{re.escape(lk)}\b", " ", stem, flags=re.I).strip()
                break
    if not ext:
        ext = ".py"

    # Strip boilerplate words from stem
    stem = re.sub(
        r"\b(a|the|new|file|code|program|script|called|named|for|in|with)\b",
        " ",
        stem,
        flags=re.I,
    )
    stem = re.sub(r"\s+", " ", stem).strip(" _-.")

    if not stem and topic:
        # Derive a clean filename from the topic (first 3-4 meaningful words)
        topic_words = [
            w
            for w in re.findall(r"[A-Za-z0-9]+", topic)
            if w.lower()
            not in {
                "a",
                "an",
                "the",
                "to",
                "for",
                "of",
                "in",
                "on",
                "with",
                "and",
                "or",
                "code",
                "program",
                "script",
                "write",
                "create",
                "make",
                "implement",
                "using",
                "cpp",
                "python",
                "java",
            }
        ][:4]
        stem = " ".join(topic_words) or "main"

    if ext == ".java":
        clean_stem = _to_pascal_case(stem or "Main")
    else:
        clean_stem = _to_snake_case(stem or "main")

    lang_display = _EXT_TO_LANG.get(ext, "Code")
    return f"{clean_stem}{ext}", lang_display


def _resolve_folder(
    folder: str = "", parent: str = "", *, allow_root_alias: bool = False
) -> Path:
    home = Path.home().resolve()
    parent_key = (parent or "").strip().lower()
    if parent_key in _SAFE_PARENT_ALIASES:
        base = (home / _SAFE_PARENT_ALIASES[parent_key]).resolve()
    else:
        base = workspace_root()

    if not folder.strip():
        return _active_folder() if not parent_key else base

    name = sanitize_folder_name(folder)
    # Only when explicitly opening a folder (e.g. "open Coding in VS Code" or "open workspace in VS Code"),
    # resolve root aliases directly instead of nesting ~/Coding/Coding.
    if allow_root_alias and not parent_key:
        name_low = name.lower()
        if name_low in ("workspace", "coding_workspace", "root", "coding"):
            return workspace_root()
        if name_low in ("desktop", "documents", "downloads", "projects", "moxaworkspace"):
            root_target = (home / _SAFE_PARENT_ALIASES[name_low]).resolve()
            if _is_within_allowed(root_target):
                return root_target

    # Check if folder already exists (case-insensitively) under workspace root or active folder
    existing = _find_existing_folder(folder, parent=parent)
    if existing is not None:
        return existing

    target = (base / name).resolve()
    if not _is_within_allowed(target):
        raise ValueError(f"Refusing to access folder outside workspace: {folder}")
    return target


# -- VS Code launcher ---------------------------------------------------------


def _vscode_cli() -> str | None:
    found = shutil.which("code")
    if found:
        return found
    if sys.platform == "darwin":
        mac_bin = Path(
            "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
        )
        if mac_bin.is_file():
            return str(mac_bin)
    return None


def _open_in_vscode(folder: Path | None = None, file_path: Path | None = None) -> bool:
    """Open *folder* and/or *file_path* in Visual Studio Code and bring it to front."""
    cli = _vscode_cli()
    try:
        if folder is None and file_path is None and sys.platform == "darwin":
            subprocess.Popen(
                ["open", "-a", "Visual Studio Code"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif cli:
            cmd = [cli]
            if folder is not None:
                cmd.append(str(folder))
            if file_path is not None:
                cmd.extend(["--goto", f"{file_path}:1"])
            subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        elif sys.platform == "darwin":
            targets = [str(p) for p in (folder, file_path) if p is not None]
            subprocess.Popen(
                ["open", "-a", "Visual Studio Code", *targets],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        else:
            return False

        if sys.platform == "darwin":
            subprocess.run(
                ["osascript", "-e", 'tell application "Visual Studio Code" to activate'],
                capture_output=True,
                timeout=4,
                check=False,
            )
        return True
    except Exception as exc:
        logger.warning("Failed to open VS Code: %s", exc)
        return False


# -- starter templates & AI code generation -----------------------------------


def _starter_template(filename: str) -> str:
    p = Path(filename)
    ext = p.suffix.lower()
    stem = p.stem
    if ext in (".cpp", ".cc", ".cxx"):
        return (
            "#include <iostream>\n"
            "#include <vector>\n"
            "using namespace std;\n\n"
            "int main() {\n"
            '    cout << "Hello from Moxa C++!" << endl;\n'
            "    return 0;\n"
            "}\n"
        )
    if ext == ".c":
        return (
            "#include <stdio.h>\n\n"
            "int main(void) {\n"
            '    printf("Hello from Moxa C!\\n");\n'
            "    return 0;\n"
            "}\n"
        )
    if ext == ".py":
        return (
            "def main() -> None:\n"
            '    print("Hello from Moxa Python!")\n\n\n'
            'if __name__ == "__main__":\n'
            "    main()\n"
        )
    if ext == ".java":
        cls = _to_pascal_case(stem)
        return (
            f"public class {cls} {{\n"
            "    public static void main(String[] args) {\n"
            '        System.out.println("Hello from Moxa Java!");\n'
            "    }\n"
            "}\n"
        )
    if ext in (".js", ".ts"):
        return 'console.log("Hello from Moxa!");\n'
    if ext == ".html":
        return (
            "<!DOCTYPE html>\n"
            '<html lang="en">\n'
            "<head>\n"
            '  <meta charset="UTF-8" />\n'
            f"  <title>{stem}</title>\n"
            "</head>\n"
            "<body>\n"
            f"  <h1>{stem}</h1>\n"
            "</body>\n"
            "</html>\n"
        )
    return f"// {filename}\n"


_FENCE_RE = re.compile(r"```[a-zA-Z0-9_+-]*\s*\n([\s\S]*?)```", re.M)
_THINK_RE = re.compile(r"<think>[\s\S]*?(?:</think>|$)", re.I)


def _extract_raw_code(text: str) -> str:
    cleaned = _THINK_RE.sub("", text or "").strip()
    m = _FENCE_RE.search(cleaned)
    if m:
        return m.group(1).strip() + "\n"
    # Strip stray leading/trailing backtick lines
    cleaned = re.sub(r"^```[a-zA-Z0-9_+-]*\s*\n?", "", cleaned)
    cleaned = re.sub(r"\n?```\s*$", "", cleaned)
    return cleaned.strip() + "\n"


def _generate_code(
    topic: str,
    filename: str,
    language: str,
    *,
    existing_code: str = "",
    mode: str = "write",
) -> tuple[str, str]:
    """Generate clean runnable code using Online (OpenRouter/OmniRoute) or Local Ollama.

    Returns ``(source_code, provider_used)``.
    """
    from moxa_persona.server import moxa_brain

    stem = Path(filename).stem
    java_rule = (
        f" The public class name MUST be exactly `{stem}` to match `{filename}`."
        if filename.lower().endswith(".java")
        else ""
    )
    cpp_rule = (
        " Use standard portable C++17 headers (<iostream>, <vector>, <algorithm>, etc.) — do NOT use <bits/stdc++.h> so clang++/g++ on macOS compiles cleanly."
        if filename.lower().endswith((".cpp", ".cc", ".cxx"))
        else ""
    )
    sys_prompt = (
        f"You are Moxa's expert software engineer writing production-clean {language} code for `{filename}`."
        f"{java_rule}{cpp_rule} "
        "Output ONLY valid, complete, self-contained, runnable source code with concise helpful comments "
        "and a working main/demo example that prints clear output without blocking on stdin. "
        "Do NOT output markdown fences, explanations, or prose outside code comments."
    )
    if mode == "update" and existing_code.strip():
        user_prompt = (
            f"Update this existing `{filename}` ({language}) code according to the instruction: {topic}\n\n"
            f"Existing code:\n{existing_code[:6000]}"
        )
    else:
        user_prompt = (
            f"Write complete, clean, runnable {language} code in `{filename}` for: {topic}"
        )

    messages = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_prompt},
    ]

    offline = os.environ.get("MOXA_BRAIN_MODE", "").strip().lower() == "local"

    # 1. Online: OpenRouter (fast & high-quality codegen) when key is configured
    if not offline and moxa_brain._openrouter_key():
        headers = moxa_brain._openrouter_headers()
        for model_id in moxa_brain._openrouter_models():
            try:
                r = httpx.post(
                    f"{moxa_brain.OPENROUTER_URL}/chat/completions",
                    headers=headers,
                    json={
                        "model": model_id,
                        "messages": messages,
                        "max_tokens": 1800,
                        "temperature": 0.2,
                        "reasoning": {"effort": "none", "exclude": True},
                    },
                    timeout=45,
                )
                r.raise_for_status()
                raw = (
                    r.json()["choices"][0]["message"].get("content") or ""
                ).strip()
                if len(raw) >= 15:
                    return _extract_raw_code(raw), f"online:{model_id}"
            except Exception as exc:
                logger.warning("Codegen OpenRouter %s failed: %s", model_id, exc)

    # 2. Local Offline Fallback: Ollama (always works offline)
    try:
        local_body: dict[str, Any] = {
            "model": moxa_brain.LOCAL_MODEL,
            "messages": messages,
            "max_tokens": 1800,
            "temperature": 0.2,
            **moxa_brain._local_think_kwargs(moxa_brain.LOCAL_MODEL),
        }
        r = httpx.post(
            f"{moxa_brain.LOCAL_URL}/v1/chat/completions",
            json=local_body,
            timeout=120,
        )
        if r.status_code == 400 and "think" in local_body:
            local_body.pop("think", None)
            local_body.pop("reasoning_effort", None)
            r = httpx.post(
                f"{moxa_brain.LOCAL_URL}/v1/chat/completions",
                json=local_body,
                timeout=120,
            )
        r.raise_for_status()
        raw = (r.json()["choices"][0]["message"].get("content") or "").strip()
        if len(raw) >= 15:
            return _extract_raw_code(raw), f"local:{moxa_brain.LOCAL_MODEL}"
    except Exception as exc:
        logger.warning("Codegen local Ollama failed: %s", exc)

    return _starter_template(filename), "template"


# -- safe local compile & run -------------------------------------------------


def _run_code_file(file_path: Path) -> str:
    ext = file_path.suffix.lower()
    cwd = str(file_path.parent)
    try:
        if ext == ".py":
            py = shutil.which("python3") or sys.executable
            proc = subprocess.run(
                [py, str(file_path)],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            out = (proc.stdout or proc.stderr or "(no output)").strip()
            status = "ran cleanly" if proc.returncode == 0 else f"exited with code {proc.returncode}"
            return f"{file_path.name} {status}. Output: {out[:500]}"

        if ext in (".cpp", ".cc", ".cxx", ".c"):
            compiler = (
                shutil.which("clang++") or shutil.which("g++")
                if ext != ".c"
                else shutil.which("clang") or shutil.which("gcc")
            )
            if not compiler:
                return f"No C/C++ compiler found to run {file_path.name}."
            with tempfile.TemporaryDirectory() as td:
                bin_path = Path(td) / "prog"
                flags = ["-std=c++17"] if ext != ".c" else []
                comp = subprocess.run(
                    [compiler, *flags, str(file_path), "-o", str(bin_path)],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                if comp.returncode != 0:
                    return f"Compilation failed for {file_path.name}: {(comp.stderr or comp.stdout).strip()[:400]}"
                proc = subprocess.run(
                    [str(bin_path)],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                out = (proc.stdout or proc.stderr or "(no output)").strip()
                status = "compiled and ran cleanly" if proc.returncode == 0 else f"exited with code {proc.returncode}"
                return f"{file_path.name} {status}. Output: {out[:500]}"

        if ext == ".java":
            javac = shutil.which("javac")
            java = shutil.which("java")
            if not javac or not java:
                return f"Java JDK isn't available to run {file_path.name}."
            with tempfile.TemporaryDirectory() as td:
                comp = subprocess.run(
                    [javac, "-d", td, str(file_path)],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                if comp.returncode != 0:
                    return f"Java compilation failed for {file_path.name}: {(comp.stderr or comp.stdout).strip()[:400]}"
                proc = subprocess.run(
                    [java, "-cp", td, file_path.stem],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                out = (proc.stdout or proc.stderr or "(no output)").strip()
                status = "compiled and ran cleanly" if proc.returncode == 0 else f"exited with code {proc.returncode}"
                return f"{file_path.name} {status}. Output: {out[:500]}"

        if ext == ".js":
            node = shutil.which("node")
            if not node:
                return f"Node.js isn't installed to run {file_path.name}."
            proc = subprocess.run(
                [node, str(file_path)],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )
            out = (proc.stdout or proc.stderr or "(no output)").strip()
            status = "ran cleanly" if proc.returncode == 0 else f"exited with code {proc.returncode}"
            return f"{file_path.name} {status}. Output: {out[:500]}"

        return f"Running {ext or 'this'} files directly isn't supported yet; opened it in VS Code."
    except subprocess.TimeoutExpired:
        return f"{file_path.name} timed out after 8 seconds (it may be waiting for input or looping)."
    except Exception as exc:
        return f"Couldn't run {file_path.name}: {exc}"


def _run_code_checked(file_path: Path) -> tuple[bool, str]:
    """Compile/run *file_path* and return ``(succeeded, summary_text)``."""
    out = _run_code_file(file_path)
    low = out.lower()
    ok = (
        "ran cleanly" in low
        or "isn't supported yet" in low
    )
    return ok, out


def _self_heal_file(
    file_path: Path, lang_display: str, *, max_retries: int = 2, topic: str = ""
) -> tuple[bool, int, str]:
    """Run *file_path* and auto-repair compile/runtime errors up to *max_retries* times."""
    ok, run_out = _run_code_checked(file_path)
    if ok:
        return True, 0, run_out
    fixes = 0
    topic_ctx = f" Original goal: {topic}." if topic else ""
    for _attempt in range(max(0, min(max_retries, 3))):
        broken = file_path.read_text(encoding="utf-8", errors="replace")
        instruction = (
            f"Fix the following compilation or runtime error cleanly while preserving all intended functionality."
            f"{topic_ctx} Error output: {run_out}"
        )
        repaired, provider = _generate_code(
            instruction,
            file_path.name,
            lang_display,
            existing_code=broken,
            mode="update",
        )
        # Never overwrite the user's code with a generic fallback starter template if LLMs failed!
        if provider == "template" or not repaired.strip() or repaired.strip() == broken.strip():
            break
        file_path.write_text(repaired, encoding="utf-8")
        fixes += 1
        ok, run_out = _run_code_checked(file_path)
        if ok:
            return True, fixes, run_out
    return False, fixes, run_out


# -- dispatcher ---------------------------------------------------------------


def _rel_display(path: Path) -> str:
    try:
        return f"~/{path.resolve().relative_to(Path.home().resolve())}"
    except ValueError:
        return str(path)


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "vscode_open":
        folder_arg = str(args.get("folder") or "").strip()
        if not folder_arg:
            # Plain "open VS Code": launch/focus VS Code cleanly without hijacking onto a stale subfolder.
            saved = _kv("vscode_active_folder")
            if saved and not Path(saved).is_dir():
                _set_active_folder(workspace_root())
            opened = _open_in_vscode(folder=None)
            if opened:
                return "Opened Visual Studio Code."
            return "I couldn't launch Visual Studio Code."
        target_dir = _resolve_folder(folder_arg, allow_root_alias=True)
        if not target_dir.exists():
            target_dir.mkdir(parents=True, exist_ok=True)
        _set_active_folder(target_dir)
        opened = _open_in_vscode(folder=target_dir)
        if opened:
            return f"Opened VS Code on {_rel_display(target_dir)}."
        return "I couldn't launch Visual Studio Code."

    if name == "vscode_create_folder":
        raw_name = str(args.get("name") or "").strip()
        parent = str(args.get("parent") or "").strip()
        open_vs = bool(args.get("open_in_vscode", True))
        if not raw_name:
            return "Tell me what to name the folder."
        folder_name = sanitize_folder_name(raw_name)
        if _BLOCKED_NAMES.search(folder_name):
            return "That folder name isn't allowed for security reasons."
        target_dir = _resolve_folder(folder_name, parent=parent)
        existed = target_dir.exists()
        target_dir.mkdir(parents=True, exist_ok=True)
        _set_active_folder(target_dir)
        if open_vs:
            _open_in_vscode(folder=target_dir)
        verb = "Opened existing" if existed else "Created"
        return f"{verb} folder {target_dir.name} at {_rel_display(target_dir)} in VS Code."

    if name == "vscode_create_file":
        raw_file = str(args.get("filename") or "").strip()
        language = str(args.get("language") or "").strip()
        folder_arg = str(args.get("folder") or "").strip()
        topic = str(args.get("topic") or "").strip()
        explicit_code = str(args.get("code") or "")
        open_vs = bool(args.get("open_in_vscode", True))

        if raw_file and _BLOCKED_NAMES.search(raw_file):
            return "I won't create secret or hidden dotfiles automatically."
        clean_name, lang_display = normalize_filename(
            raw_file, language=language, topic=topic
        )
        if _BLOCKED_NAMES.search(clean_name):
            return "I won't create secret or hidden dotfiles automatically."

        target_dir = _resolve_folder(folder_arg, allow_root_alias=True) if folder_arg else _active_folder()
        target_dir.mkdir(parents=True, exist_ok=True)
        file_path = (target_dir / clean_name).resolve()
        if not _is_within_allowed(file_path):
            return "Refused to write outside your coding workspace."

        if explicit_code.strip():
            content = _extract_raw_code(explicit_code)
            source_note = ""
        elif topic:
            content, _provider = _generate_code(topic, clean_name, lang_display)
            source_note = f" with {lang_display} code for {topic}"
        else:
            content = _starter_template(clean_name)
            source_note = f" with a {lang_display} starter template"

        file_path.write_text(content, encoding="utf-8")
        _set_active_file(file_path)
        if open_vs:
            _open_in_vscode(folder=target_dir, file_path=file_path)
        return (
            f"Created {clean_name}{source_note} inside {target_dir.name} "
            "and opened it in VS Code."
        )

    if name == "vscode_write_code":
        topic = str(args.get("topic") or "").strip()
        raw_file = str(args.get("filename") or "").strip()
        language = str(args.get("language") or "").strip()
        folder_arg = str(args.get("folder") or "").strip()
        mode = str(args.get("mode") or "write").strip().lower()
        explicit_code = str(args.get("code") or "")
        if not topic and not explicit_code.strip():
            return "Tell me what code or topic you want me to write."

        # Decide target file: explicit filename -> active file (if language matches or unspecified) -> auto-named from topic
        if raw_file and _BLOCKED_NAMES.search(raw_file):
            return "Refused to write to that path."
        if raw_file:
            clean_name, lang_display = normalize_filename(
                raw_file, language=language, topic=topic
            )
            target_dir = _resolve_folder(folder_arg, allow_root_alias=True) if folder_arg else _active_folder()
            target_dir.mkdir(parents=True, exist_ok=True)
            file_path = (target_dir / clean_name).resolve()
        else:
            cur = _active_file()
            wanted_ext = _LANG_TO_EXT.get(language.lower(), "") if language else ""
            if (
                cur is not None
                and not folder_arg
                and (mode == "update" or not wanted_ext or cur.suffix.lower() == wanted_ext)
                and (mode == "update" or not language)
            ):
                file_path = cur
                target_dir = cur.parent
                clean_name = cur.name
                lang_display = _EXT_TO_LANG.get(cur.suffix.lower(), "Code")
            else:
                clean_name, lang_display = normalize_filename(
                    "", language=language, topic=topic
                )
                target_dir = _resolve_folder(folder_arg, allow_root_alias=True) if folder_arg else _active_folder()
                target_dir.mkdir(parents=True, exist_ok=True)
                file_path = (target_dir / clean_name).resolve()

        if _BLOCKED_NAMES.search(clean_name) or not _is_within_allowed(file_path):
            return "Refused to write to that path."

        existing = file_path.read_text(encoding="utf-8", errors="replace") if file_path.is_file() else ""
        if explicit_code.strip():
            content = _extract_raw_code(explicit_code)
        else:
            content, _provider = _generate_code(
                topic,
                clean_name,
                lang_display,
                existing_code=existing,
                mode="update" if (mode == "update" and existing) else "write",
            )

        file_path.write_text(content, encoding="utf-8")
        _set_active_file(file_path)
        verify = bool(args.get("verify", False))
        verify_note = ""
        if verify:
            ok_v, fixes, run_out = _self_heal_file(
                file_path, lang_display, max_retries=2, topic=topic
            )
            fix_tag = (
                f" (auto-fixed {fixes} error{'s' if fixes != 1 else ''})"
                if fixes
                else ""
            )
            verify_note = f" Verified{fix_tag}: {run_out}" if ok_v else f" {run_out}"
        _open_in_vscode(folder=target_dir, file_path=file_path)
        action_verb = "Updated" if (mode == "update" and existing) else "Wrote"
        return (
            f"{action_verb} {lang_display} code for {topic} in {clean_name} "
            f"inside {target_dir.name} and opened it in VS Code.{verify_note}"
        )

    if name == "vscode_fix_code":
        raw_file = str(args.get("filename") or "").strip()
        folder_arg = str(args.get("folder") or "").strip()
        if raw_file and _BLOCKED_NAMES.search(raw_file):
            return "Refused to access that file."
        file_path = _find_existing_file(raw_file, folder_arg=folder_arg)
        if file_path is None:
            return f"I couldn't find {raw_file or 'an active file'} to debug."
        lang_display = _EXT_TO_LANG.get(file_path.suffix.lower(), "Code")
        ok_v, fixes, run_out = _self_heal_file(file_path, lang_display, max_retries=2)
        _set_active_file(file_path)
        _open_in_vscode(folder=file_path.parent, file_path=file_path)
        if ok_v and fixes == 0:
            return f"{file_path.name} already runs cleanly with no errors. {run_out}"
        if ok_v:
            return f"Auto-fixed {file_path.name} in {fixes} attempt{'s' if fixes != 1 else ''}. {run_out}"
        return f"Tried {fixes} automatic fix{'es' if fixes != 1 else ''} on {file_path.name}, still failing: {run_out}"

    if name == "vscode_read_file":
        raw_file = str(args.get("filename") or "").strip()
        folder_arg = str(args.get("folder") or "").strip()
        if raw_file and _BLOCKED_NAMES.search(raw_file):
            return "I won't read hidden or secret files."
        file_path = _find_existing_file(raw_file, folder_arg=folder_arg)
        if file_path is None:
            return f"I couldn't find {raw_file or 'an active code file'} in your workspace."
        code_text = file_path.read_text(encoding="utf-8", errors="replace")[:3500]
        return {
            "untrusted": f"VS Code file {file_path.name}",
            "data": {
                "file": file_path.name,
                "folder": file_path.parent.name,
                "code": code_text,
            },
        }

    if name == "vscode_list_files":
        folder_arg = str(args.get("folder") or "").strip()
        target_dir = _resolve_folder(folder_arg, allow_root_alias=True) if folder_arg else _active_folder()
        if not target_dir.is_dir():
            return f"Folder {target_dir.name} doesn't exist yet."
        entries = sorted(
            p.name + ("/" if p.is_dir() else "")
            for p in target_dir.iterdir()
            if not p.name.startswith(".")
        )
        if not entries:
            return f"{_rel_display(target_dir)} is empty."
        return f"In {_rel_display(target_dir)}: {', '.join(entries[:25])}."

    if name == "vscode_run_file":
        raw_file = str(args.get("filename") or "").strip()
        folder_arg = str(args.get("folder") or "").strip()
        if raw_file and _BLOCKED_NAMES.search(raw_file):
            return "Refused to write to that path."
        if raw_file:
            clean_name, _ = normalize_filename(raw_file)
            target_dir = _resolve_folder(folder_arg, allow_root_alias=True) if folder_arg else _active_folder()
            file_path = (target_dir / clean_name).resolve()
            if not file_path.is_file():
                # Try matching partial filename in target_dir
                hit = next(
                    (
                        p
                        for p in target_dir.iterdir()
                        if p.is_file() and raw_file.lower().replace(" ", "_") in p.name.lower()
                    ),
                    None,
                )
                if hit:
                    file_path = hit
        else:
            active = _active_file()
            if active is None:
                return "No active code file yet. Tell me which file to create or run."
            file_path = active
        if not file_path.is_file() or not _is_within_allowed(file_path):
            return f"I couldn't find {raw_file or 'the active file'} in your workspace."
        return _run_code_file(file_path)

    if name == "vscode_delete_file":
        raw_file = str(args.get("filename") or "").strip()
        folder_arg = str(args.get("folder") or "").strip()
        if raw_file and _BLOCKED_NAMES.search(raw_file):
            return "I won't delete hidden or secret files automatically."
        file_path = _find_existing_file(raw_file, folder_arg=folder_arg)
        if file_path is None:
            where = f" in {folder_arg}" if folder_arg else f" in {_active_folder().name}"
            return f"I couldn't find {raw_file or 'an active file'}{where}."
        if not _is_safe_to_delete(file_path):
            return f"I won't delete {file_path.name} because it is protected or outside your coding workspace."
        return {
            "confirm": (
                f"I'm about to move {file_path.name} in {file_path.parent.name} to Trash. "
                "Say yes to delete it, or cancel."
            ),
            "action": "delete_file",
            "args": {"path": str(file_path)},
        }

    if name == "vscode_delete_folder":
        raw_name = str(args.get("name") or "").strip()
        parent = str(args.get("parent") or "").strip()
        if raw_name and _BLOCKED_NAMES.search(raw_name):
            return "I won't delete hidden or protected folders automatically."
        target_dir = _find_existing_folder(raw_name, parent=parent)
        if target_dir is None:
            root = workspace_root()
            avail = (
                sorted(
                    p.name
                    for p in root.iterdir()
                    if p.is_dir() and not p.name.startswith(".")
                )[:8]
                if root.is_dir()
                else []
            )
            hint = f" Available folders: {', '.join(avail)}." if avail else ""
            return f"I couldn't find a folder called {raw_name or 'that'} in your coding workspace.{hint}"
        if not _is_safe_to_delete(target_dir):
            return (
                f"I won't delete {target_dir.name} because it is a protected root directory."
            )
        item_count = sum(1 for p in target_dir.iterdir() if not p.name.startswith("."))
        detail = (
            f" ({item_count} item{'s' if item_count != 1 else ''})"
            if item_count
            else " (empty)"
        )
        return {
            "confirm": (
                f"I'm about to move folder {target_dir.name}{detail} at {_rel_display(target_dir)} to Trash. "
                "Say yes to delete it, or cancel."
            ),
            "action": "delete_folder",
            "args": {"path": str(target_dir)},
        }

    return f"Unknown VS Code tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    if action in ("delete_file", "delete_folder"):
        target = Path(str(args.get("path") or ""))
        if not target.exists():
            return f"{target.name or 'That item'} was already removed."
        if not _is_safe_to_delete(target):
            return f"Refused to delete protected path {target.name}."
        kind = "folder" if target.is_dir() else "file"
        label = target.name
        where = _move_to_trash(target)
        _clear_active_if_deleted(target)
        if where == "Trash":
            return f"Moved {kind} {label} to Trash."
        return f"Deleted {kind} {label}."
    return f"Unknown VS Code action {action}"
