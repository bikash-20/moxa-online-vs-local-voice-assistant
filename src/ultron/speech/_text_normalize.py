"""Clean assistant text into natural spoken prose before TTS synthesis."""

from __future__ import annotations

import re

_FENCED_CODE_RE = re.compile(r"```[^\n`]*\n.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)]+\)")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((?:https?://|mailto:|file://)[^)]+\)")
_BARE_URL_RE = re.compile(r"https?://\S+")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$", re.MULTILINE)
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$", re.MULTILINE)
_TABLE_SEP_RE = re.compile(
    r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$", re.MULTILINE
)
_BLOCKQUOTE_RE = re.compile(r"^\s*>\s?", re.MULTILINE)
_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|(?:\d+[.)]))\s+", re.MULTILINE)
_BOLD_ITALIC_RE = re.compile(r"(\*{1,3}|_{1,3}|~~)(.+?)\1", re.DOTALL)
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_MULTI_NEWLINE_RE = re.compile(r"\n{2,}")

_NEEDS_CLEANUP_RE = re.compile(r"[`*_~#>\[\]|]|https?://|\n|•")


def normalize_for_speech(text: str) -> str:
    """Convert Markdown-formatted LLM output into clean, natural spoken text.

    Plain prose without Markdown syntax or newlines is returned unchanged.
    """
    if not text or not _NEEDS_CLEANUP_RE.search(text):
        return text

    cleaned = text
    cleaned = _FENCED_CODE_RE.sub(
        " I have included a code snippet on screen. ", cleaned
    )
    cleaned = _MD_IMAGE_RE.sub(lambda m: m.group(1).strip(), cleaned)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _BARE_URL_RE.sub("", cleaned)
    cleaned = _HR_RE.sub("\n", cleaned)
    cleaned = _TABLE_SEP_RE.sub("", cleaned)

    def _heading(match: re.Match[str]) -> str:
        title = match.group(1).strip()
        if title and title[-1] not in ".!?…:":
            title += "."
        return title

    cleaned = _HEADING_RE.sub(_heading, cleaned)
    cleaned = _BLOCKQUOTE_RE.sub("", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)

    for _ in range(2):
        cleaned = _BOLD_ITALIC_RE.sub(r"\2", cleaned)

    lines: list[str] = []
    for raw_line in cleaned.splitlines():
        line = raw_line.strip()
        if not line:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        if "|" in line and line.count("|") >= 2:
            cells = [
                cell.strip() for cell in line.strip("|").split("|") if cell.strip()
            ]
            line = ", ".join(cells)
        else:
            was_bullet = bool(_BULLET_RE.match(line))
            line = _BULLET_RE.sub("", line).strip()
            if was_bullet and line and line[-1] not in ".!?…:;":
                line += "."
        if line:
            lines.append(line)

    parts: list[str] = []
    for line in lines:
        if not line:
            if parts and parts[-1][-1] not in ".!?…":
                parts[-1] += "."
            continue
        if parts and parts[-1][-1] not in ".!?…,:;":
            parts[-1] += "."
        parts.append(line)

    result = " ".join(parts)
    result = _MULTI_NEWLINE_RE.sub(" ", result)
    result = _MULTI_SPACE_RE.sub(" ", result)
    result = re.sub(r"\s+([.,!?;:])", r"\1", result)
    result = re.sub(r"\.{2,}(?!\.)", ".", result)
    return result.strip()


__all__ = ["normalize_for_speech"]
