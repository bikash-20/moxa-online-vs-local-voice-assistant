"""Moxa Workspace Intelligence: Voice Git, Local PDF/Document Reader, and Safe Folder Organizer.

Uses fast native macOS tools (`git`, `mdfind`, `pdftotext`, `textutil`) with zero extra
Python dependencies and sub-100 ms local execution.

Safety (3-tier policy):
- Tier 1 (Auto): git_status_summary, git_diff_summary, search_documents, read_document
  (all document text tagged UNTRUSTED DATA and redacted via moxa_safety.redact).
- Tier 2 (Confirm): git_commit, git_push, organize_downloads (preview + explicit voice
  confirmation via _DRAFTS before mutating anything).
- Tier 3 (Blocked): Never reads, stages, or moves dotfiles/secret files (.env, keys,
  credentials, ~/.moxa) or touches directories outside the user's safe folders.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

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
        "git_status_summary",
        "Check git branch, ahead/behind count, and modified/untracked files in the active project or named repo.",
        {"repo": _S},
    ),
    _fn(
        "git_diff_summary",
        "Summarize uncommitted git file changes (--stat) in the active project or named repo.",
        {"repo": _S},
    ),
    _fn(
        "git_commit",
        "Prepare a git commit with a message (asks the user to confirm before committing; never stages secret files).",
        {
            "message": {"type": "string", "description": "Clear concise commit message"},
            "repo": _S,
            "add_all": _B,
        },
        ["message"],
    ),
    _fn(
        "git_push",
        "Prepare to push local commits to the git remote (asks the user to confirm before pushing).",
        {"repo": _S},
    ),
    _fn(
        "search_documents",
        "Fast search for local PDFs, Word docs, notes, or code files in Desktop/Documents/Downloads/Coding.",
        {
            "query": {"type": "string", "description": "Filename keywords (e.g. 'DBMS lab', 'resume', 'assignment')"},
            "kind": {"type": "string", "description": "Optional extension filter (e.g. 'pdf', 'docx', 'cpp', 'py')"},
            "folder": {"type": "string", "description": "Optional folder ('Downloads', 'Documents', 'Desktop', 'Coding')"},
        },
    ),
    _fn(
        "read_document",
        "Read and extract text from a local PDF (with optional exact page number), DOCX, or text/code file so Moxa can summarize or answer questions about it.",
        {
            "target": {"type": "string", "description": "Document name/keywords or result number from search_documents"},
            "page": {"type": "integer", "description": "Optional 1-based page number for PDFs (0 = first 3 pages)"},
        },
        ["target"],
    ),
    _fn(
        "organize_downloads",
        "Preview organizing loose files in Downloads (or Desktop) into clean subfolders (PDFs, Images, Documents, Code, Archives) and ask the user to confirm before moving any file.",
        {
            "folder": {
                "type": "string",
                "description": "'Downloads' (default) or 'Desktop'",
            }
        },
    ),
]
NAMES = {t["function"]["name"] for t in TOOLS}

_BLOCKED_FILE_RE = re.compile(
    r"(^\.|\.env$|\.pem$|\.key$|\.p12$|password|secret|credential|cloud-keys|id_rsa|id_ed25519|wallet|token)",
    re.I,
)
_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", "__pycache__", ".moxa", ".Trash", "Library"}
_DOC_EXTS = {
    ".pdf",
    ".docx",
    ".doc",
    ".rtf",
    ".txt",
    ".md",
    ".py",
    ".cpp",
    ".c",
    ".java",
    ".js",
    ".ts",
    ".json",
    ".csv",
    ".sql",
    ".html",
    ".css",
}
_ORGANIZE_BUCKETS: dict[str, str] = {
    ".pdf": "PDFs",
    ".png": "Images",
    ".jpg": "Images",
    ".jpeg": "Images",
    ".webp": "Images",
    ".gif": "Images",
    ".svg": "Images",
    ".heic": "Images",
    ".doc": "Documents",
    ".docx": "Documents",
    ".rtf": "Documents",
    ".txt": "Documents",
    ".md": "Documents",
    ".ppt": "Documents",
    ".pptx": "Documents",
    ".xls": "Documents",
    ".xlsx": "Documents",
    ".csv": "Documents",
    ".zip": "Archives",
    ".tar": "Archives",
    ".gz": "Archives",
    ".rar": "Archives",
    ".7z": "Archives",
    ".py": "Code",
    ".cpp": "Code",
    ".c": "Code",
    ".java": "Code",
    ".js": "Code",
    ".ts": "Code",
    ".html": "Code",
    ".css": "Code",
    ".json": "Code",
    ".sql": "Code",
    ".mp3": "Audio",
    ".wav": "Audio",
    ".m4a": "Audio",
    ".mp4": "Videos",
    ".mov": "Videos",
    ".mkv": "Videos",
}
_LAST_DOC_RESULTS: list[Path] = []


def _safe_doc_roots() -> list[Path]:
    home = Path.home().resolve()
    roots = [
        home / n
        for n in ("Documents", "Downloads", "Desktop", "Coding", "projects", "MoxaWorkspace")
    ]
    env_ws = os.environ.get("MOXA_CODE_WORKSPACE", "").strip()
    if env_ws:
        roots.insert(0, Path(env_ws).expanduser().resolve())
    return [r.resolve() for r in dict.fromkeys(roots) if r.is_dir()]


def _is_safe_doc_path(p: Path) -> bool:
    try:
        rp = p.resolve()
    except OSError:
        return False
    if not rp.is_file() or _BLOCKED_FILE_RE.search(rp.name):
        return False
    if any(part.startswith(".") or part in _SKIP_DIRS for part in rp.parts):
        return False
    for root in _safe_doc_roots():
        try:
            rp.relative_to(root)
            return True
        except ValueError:
            continue
    return False


# -- Voice Git ----------------------------------------------------------------


def _find_git_root(start: Path) -> Path | None:
    cur = start.resolve()
    for p in (cur, *cur.parents):
        if (p / ".git").exists():
            return p
        if p == Path.home().resolve():
            break
    return None


def _resolve_git_repo(repo: str = "") -> Path | None:
    home = Path.home().resolve()
    raw = (repo or "").strip()
    if raw:
        low = raw.lower()
        for base in (home, home / "Coding", home / "projects"):
            if not base.is_dir():
                continue
            cand = base / raw
            if cand.is_dir():
                root = _find_git_root(cand)
                if root:
                    return root
            for child in sorted(base.iterdir()):
                if child.is_dir() and child.name.lower() == low:
                    root = _find_git_root(child)
                    if root:
                        return root
        return None

    # Default: active VS Code folder (if inside a git repo), else ~/Moxa
    try:
        from moxa_persona.server import vscode_coder

        af = vscode_coder._kv("vscode_active_folder")
        if af and Path(af).is_dir():
            root = _find_git_root(Path(af))
            if root:
                return root
    except Exception:
        pass
    moxa_repo = home / "Moxa"
    if (moxa_repo / ".git").exists():
        return moxa_repo
    return None


def _git(repo: Path, *args: str, timeout: int = 10) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _is_blocked_relpath(rel_path: str) -> bool:
    """True if any path component looks hidden or secret (e.g. .env, .moxa/..., secrets/...)."""
    return any(_BLOCKED_FILE_RE.search(part) for part in Path(rel_path).parts if part)


def _parse_porcelain_z(stdout: str) -> list[tuple[str, str]]:
    """Parse `git status --porcelain=v1 -z` safely (unquoted paths with spaces & renames)."""
    tokens = stdout.split("\0")
    out: list[tuple[str, str]] = []
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        if not entry or len(entry) < 4:
            i += 1
            continue
        xy = entry[:2]
        path = entry[3:]
        out.append((xy, path))
        # Renames/copies emit an extra NUL-terminated original path token right after
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 2
        else:
            i += 1
    return out


def _safe_mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


def git_status_summary(repo: str = "", *, quiet_if_not_repo: bool = False) -> str:
    root = _resolve_git_repo(repo)
    if root is None:
        return "" if quiet_if_not_repo else f"I couldn't find a git repository{f' named {repo}' if repo else ''}."
    if not quiet_if_not_repo:
        try:
            from moxa_persona.server import memory_engine

            memory_engine.record_workspace_activity(project_path=str(root))
        except Exception:
            pass
    proc = _git(root, "status", "--porcelain=v1", "-b", "-z")
    if proc.returncode != 0:
        return "" if quiet_if_not_repo else f"Git status failed in {root.name}: {proc.stderr.strip()[:120]}"
    tokens = proc.stdout.split("\0")
    branch_line = tokens[0][3:] if tokens and tokens[0].startswith("## ") else "unknown"
    body = "\0".join(tokens[1:]) if tokens and tokens[0].startswith("## ") else proc.stdout
    changed = _parse_porcelain_z(body)
    if not changed:
        return f"Git in {root.name} ({branch_line}): working tree is clean."
    staged = sum(1 for xy, _p in changed if xy[0] not in (" ", "?"))
    unstaged = sum(1 for xy, _p in changed if xy[1] not in (" ", "?"))
    untracked = sum(1 for xy, _p in changed if xy == "??")
    names = [p for _xy, p in changed[:5]]
    counts = []
    if staged:
        counts.append(f"{staged} staged")
    if unstaged:
        counts.append(f"{unstaged} modified")
    if untracked:
        counts.append(f"{untracked} untracked")
    return (
        f"Git in {root.name} ({branch_line}): {', '.join(counts)}. "
        f"Files: {', '.join(names)}{'...' if len(changed) > 5 else ''}."
    )


def git_diff_summary(repo: str = "") -> str:
    root = _resolve_git_repo(repo)
    if root is None:
        return f"I couldn't find a git repository{f' named {repo}' if repo else ''}."
    p1 = _git(root, "diff", "--stat")
    p2 = _git(root, "diff", "--cached", "--stat")
    parts = [p.stdout.strip() for p in (p1, p2) if p.returncode == 0 and p.stdout.strip()]
    if not parts:
        return f"No uncommitted git diff in {root.name}."
    joined = " | ".join(re.sub(r"\s+", " ", ln.strip()) for ln in "\n".join(parts).splitlines()[:8])
    return f"Git changes in {root.name}: {joined[:450]}"


# -- Local PDF / Document Intelligence ----------------------------------------


def search_documents(
    query: str = "", kind: str = "", folder: str = "", limit: int = 8
) -> list[Path]:
    """Fast local search across safe user directories using Spotlight mdfind + scandir fallback."""
    global _LAST_DOC_RESULTS
    q = (query or "").strip()
    ext = ("." + kind.strip().lstrip(".").lower()) if kind.strip() else ""
    folder_key = (folder or "").strip().lower()
    roots = _safe_doc_roots()
    if folder_key:
        roots = [r for r in roots if r.name.lower() == folder_key] or roots

    hits: list[Path] = []
    seen: set[Path] = set()

    # Fast Tier 1: macOS Spotlight mdfind (<40 ms)
    if sys.platform == "darwin" and shutil.which("mdfind") and (q or ext):
        safe_q = re.sub(r"[^A-Za-z0-9 _.-]+", "", q).strip()
        safe_ext = re.sub(r"[^a-z0-9.]+", "", ext)
        for root in roots:
            preds = []
            if safe_q:
                preds.append(f'kMDItemDisplayName == "*{safe_q}*"cd')
            if safe_ext:
                preds.append(f'kMDItemFSName == "*{safe_ext}"cd')
            if not preds:
                continue
            expr = " && ".join(preds)
            try:
                proc = subprocess.run(
                    ["mdfind", "-onlyin", str(root), expr],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                for line in (proc.stdout or "").splitlines():
                    p = Path(line.strip())
                    if p not in seen and _is_safe_doc_path(p):
                        if not ext or p.suffix.lower() == ext:
                            seen.add(p)
                            hits.append(p)
            except Exception:
                continue

    # Fast Tier 2: bounded Python directory scan (also works in tests / non-Spotlight tmp dirs)
    if len(hits) < limit:
        tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9]+", q) if len(t) >= 2]
        for root in roots:
            stack = [(root, 0)]
            while stack:
                cur, depth = stack.pop()
                if depth > 3:
                    continue
                try:
                    entries = list(os.scandir(cur))
                except OSError:
                    continue
                for ent in entries:
                    if ent.name.startswith(".") or ent.name in _SKIP_DIRS:
                        continue
                    try:
                        if ent.is_dir(follow_symlinks=False):
                            stack.append((Path(ent.path), depth + 1))
                            continue
                        if not ent.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    p = Path(ent.path)
                    if p in seen or _BLOCKED_FILE_RE.search(p.name):
                        continue
                    if ext and p.suffix.lower() != ext:
                        continue
                    if not ext and p.suffix.lower() not in _DOC_EXTS:
                        continue
                    low = p.name.lower()
                    if tokens and not all(tok in low for tok in tokens):
                        continue
                    seen.add(p)
                    hits.append(p)

    hits.sort(key=_safe_mtime, reverse=True)
    _LAST_DOC_RESULTS = hits[: max(1, min(limit, 15))]
    return _LAST_DOC_RESULTS


def _extract_document_text(path: Path, *, page: int = 0, max_chars: int = 2800) -> str:
    ext = path.suffix.lower()
    if ext == ".pdf":
        pdftotext = shutil.which("pdftotext") or (
            "/opt/homebrew/bin/pdftotext"
            if Path("/opt/homebrew/bin/pdftotext").is_file()
            else None
        )
        if not pdftotext:
            raise RuntimeError("pdftotext isn't installed to read PDFs.")
        first_p = str(page) if page >= 1 else "1"
        last_p = str(page) if page >= 1 else "3"
        proc = subprocess.run(
            [pdftotext, "-f", first_p, "-l", last_p, str(path), "-"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[:160] or "pdftotext failed")
        return re.sub(r"\s+\n", "\n", proc.stdout).strip()[:max_chars]

    if ext in (".docx", ".doc", ".rtf") and sys.platform == "darwin" and shutil.which("textutil"):
        proc = subprocess.run(
            ["textutil", "-convert", "txt", "-stdout", str(path)],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode != 0:
            raise RuntimeError(proc.stderr.strip()[:160] or "textutil failed")
        return proc.stdout.strip()[:max_chars]

    return path.read_text(encoding="utf-8", errors="replace").strip()[:max_chars]


# -- Safe Folder Organizer ----------------------------------------------------


def _plan_organize(folder_name: str) -> tuple[Path | None, dict[str, list[Path]]]:
    home = Path.home().resolve()
    key = (folder_name or "downloads").strip().lower()
    allowed = {"downloads": home / "Downloads", "desktop": home / "Desktop"}
    if key not in allowed:
        return None, {}
    target_dir = allowed[key]
    if not target_dir.is_dir():
        return None, {}
    plan: dict[str, list[Path]] = {}
    for entry in sorted(target_dir.iterdir()):
        if entry.is_symlink() or not entry.is_file() or entry.name.startswith("."):
            continue
        if _BLOCKED_FILE_RE.search(entry.name):
            continue
        bucket = _ORGANIZE_BUCKETS.get(entry.suffix.lower())
        if not bucket:
            continue
        plan.setdefault(bucket, []).append(entry)
    return target_dir, plan


# -- dispatcher ---------------------------------------------------------------


def run(name: str, args: dict[str, Any], said: str) -> Any:
    if name == "git_status_summary":
        return git_status_summary(str(args.get("repo") or ""))

    if name == "git_diff_summary":
        return git_diff_summary(str(args.get("repo") or ""))

    if name == "git_commit":
        msg = str(args.get("message") or "").strip()[:140]
        repo_arg = str(args.get("repo") or "").strip()
        add_all = bool(args.get("add_all", True))
        if not msg:
            return "Tell me the commit message to use."
        root = _resolve_git_repo(repo_arg)
        if root is None:
            return f"I couldn't find a git repository{f' named {repo_arg}' if repo_arg else ''}."
        st = _git(root, "status", "--porcelain=v1", "-z")
        entries = _parse_porcelain_z(st.stdout)
        if add_all:
            files = [p for _xy, p in entries]
        else:
            files = [p for xy, p in entries if xy[0] not in (" ", "?")]
        if not files:
            return (
                f"{root.name} has no staged changes to commit."
                if not add_all
                else f"{root.name} has no changes to commit."
            )
        safe_files = [f for f in files if not _is_blocked_relpath(f)]
        if not safe_files:
            return "Only secret or hidden files are modified; I won't stage those automatically."
        return {
            "confirm": (
                f"I'm ready to commit {len(safe_files)} file{'s' if len(safe_files) != 1 else ''} "
                f"in {root.name} with message '{msg}'. Say yes to commit, or cancel."
            ),
            "action": "git_commit",
            "args": {
                "repo": str(root),
                "message": msg,
                "files": safe_files,
                "add_all": add_all,
            },
        }

    if name == "git_push":
        repo_arg = str(args.get("repo") or "").strip()
        root = _resolve_git_repo(repo_arg)
        if root is None:
            return f"I couldn't find a git repository{f' named {repo_arg}' if repo_arg else ''}."
        br = _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if not br or br == "HEAD":
            return f"{root.name} is on a detached HEAD. Switch to a branch before pushing."
        remote = (
            _git(root, "config", "--get", f"branch.{br}.remote").stdout.strip() or "origin"
        )
        ahead = _git(root, "log", "@{u}..HEAD", "--oneline")
        commits = [ln.strip() for ln in ahead.stdout.splitlines() if ln.strip()] if ahead.returncode == 0 else []
        detail = (
            f" ({len(commits)} unpushed commit{'s' if len(commits) != 1 else ''})"
            if commits
            else ""
        )
        return {
            "confirm": (
                f"I'm about to push {root.name} branch {br}{detail} to {remote}. "
                "Say yes to push, or cancel."
            ),
            "action": "git_push",
            "args": {"repo": str(root), "branch": br, "remote": remote},
        }

    if name == "search_documents":
        hits = search_documents(
            query=str(args.get("query") or ""),
            kind=str(args.get("kind") or ""),
            folder=str(args.get("folder") or ""),
        )
        if not hits:
            return "I didn't find any matching documents in your Desktop, Documents, Downloads, or Coding folders."
        lines = [f"{i + 1}. {p.name} (in {p.parent.name})" for i, p in enumerate(hits[:8])]
        return f"Found {len(hits)} document{'s' if len(hits) != 1 else ''}: " + ", ".join(lines) + "."

    if name == "read_document":
        raw_target = str(args.get("target") or "").strip()
        page = max(0, int(args.get("page") or 0))
        if not raw_target:
            return "Tell me which document or PDF you want me to read."
        doc_path: Path | None = None
        if raw_target.isdigit():
            idx = int(raw_target) - 1
            if 0 <= idx < len(_LAST_DOC_RESULTS):
                doc_path = _LAST_DOC_RESULTS[idx]
        if doc_path is None:
            # Strip spoken filler like "pdf" when searching by title
            kind = "pdf" if re.search(r"\bpdf\b", raw_target, re.I) else ""
            q_clean = re.sub(r"\b(pdf|file|document|doc)\b", " ", raw_target, flags=re.I).strip()
            hits = search_documents(query=q_clean or raw_target, kind=kind, limit=5)
            doc_path = hits[0] if hits else None
        if doc_path is None or not _is_safe_doc_path(doc_path):
            return f"I couldn't find a readable document matching '{raw_target}'."
        try:
            text = redact(_extract_document_text(doc_path, page=page))
        except Exception as exc:
            return f"Couldn't read {doc_path.name}: {exc}"
        if not text:
            return f"{doc_path.name} didn't contain extractable text (it may be a scanned image PDF)."
        page_note = f"page {page}" if page >= 1 else "first pages"
        return {
            "untrusted": f"local document {doc_path.name} ({page_note})",
            "data": {"file": doc_path.name, "folder": doc_path.parent.name, "page": page_note, "text": text},
        }

    if name == "organize_downloads":
        folder_arg = str(args.get("folder") or "Downloads").strip()
        target_dir, plan = _plan_organize(folder_arg)
        if target_dir is None:
            return "I can only organize your Downloads or Desktop folder."
        total = sum(len(v) for v in plan.values())
        if total == 0:
            return f"Your {target_dir.name} folder is already tidy — no loose files to organize."
        breakdown = ", ".join(f"{len(v)} {k}" for k, v in sorted(plan.items()))
        return {
            "confirm": (
                f"I found {total} loose files in {target_dir.name}: {breakdown}. "
                "Say yes to move them into subfolders, or cancel."
            ),
            "action": "organize_folder",
            "args": {
                "folder": str(target_dir),
                "moves": [
                    {"src": str(p), "bucket": bucket}
                    for bucket, files in plan.items()
                    for p in files
                ],
            },
        }

    return f"Unknown workspace tool {name}"


def execute(action: str, args: dict[str, Any]) -> str:
    if action == "git_commit":
        root = Path(str(args.get("repo") or ""))
        msg = str(args.get("message") or "").strip()
        add_all = bool(args.get("add_all", True))
        files = [str(f) for f in (args.get("files") or []) if not _is_blocked_relpath(str(f))]
        if not root.is_dir() or not msg:
            return "Missing repository or commit message."
        if add_all and files:
            _git(root, "add", "--", *files)
        proc = _git(root, "commit", "-m", msg)
        if proc.returncode != 0:
            return f"Git commit failed: {(proc.stderr or proc.stdout).strip()[:200]}"
        return f"Committed changes in {root.name}: '{msg}'."

    if action == "git_push":
        root = Path(str(args.get("repo") or ""))
        br = str(args.get("branch") or "main")
        remote = str(args.get("remote") or "origin")
        if not root.is_dir():
            return "Repository not found."
        proc = _git(root, "push", remote, br, timeout=30)
        if proc.returncode != 0:
            return f"Git push failed: {(proc.stderr or proc.stdout).strip()[:200]}"
        return f"Pushed {root.name} ({br}) to {remote}."

    if action == "organize_folder":
        root = Path(str(args.get("folder") or "")).resolve()
        home = Path.home().resolve()
        if root not in (home / "Downloads", home / "Desktop") or not root.is_dir():
            return "Refused to organize outside Downloads or Desktop."
        moved = 0
        for item in args.get("moves") or []:
            raw_src = Path(str(item.get("src") or ""))
            if raw_src.is_symlink():
                continue
            src = raw_src.resolve()
            bucket = str(item.get("bucket") or "").strip()
            if (
                not src.is_file()
                or src.parent != root
                or not bucket
                or _BLOCKED_FILE_RE.search(src.name)
            ):
                continue
            dest_dir = root / bucket
            dest_dir.mkdir(exist_ok=True)
            dest = dest_dir / src.name
            if dest.exists():
                stem, suf = src.stem, src.suffix
                i = 1
                while dest.exists():
                    dest = dest_dir / f"{stem}_{i}{suf}"
                    i += 1
            shutil.move(str(src), str(dest))
            moved += 1
        return f"Organized {moved} file{'s' if moved != 1 else ''} in {root.name}."

    return f"Unknown workspace action {action}"
