"""Deterministic speech-friendly readback formatter for Mode B voice replies.

Transforms markdown-heavy assistant replies into clean spoken prose without
mutating the rich markdown stored in the originating chat thread.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

DEFAULT_MAX_SPOKEN_CHARS = 1200
TRUNCATION_CUE = "The full details are in the chat."
CODE_BLOCK_SINGULAR = "I shared a code block in the chat."
CODE_BLOCK_PLURAL = "I shared code blocks in the chat."

_CODE_BLOCK_PLACEHOLDER = "\x00CODEBLOCK\x00"
_FENCE_OPEN_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})(.*)$")
_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\([^)\n]+\)")
_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)\n]+\)")
_URL_RE = re.compile(r"https?://[^\s<>()\[\]]+")
_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_SHA_RE = re.compile(
    r"(?:(?i:\bcommit\s+))?(?<![#$/])\b(?=[0-9a-fA-F]*[0-9])(?=[0-9a-fA-F]*[a-fA-F])(?:[0-9a-f]{7,64}|[0-9A-F]{7,64})\b"
)
_INLINE_CODE_RE = re.compile(r"`+([^`\n]+?)`+")
_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_BLOCKQUOTE_RE = re.compile(r"^\s{0,3}>\s?")
_HR_RE = re.compile(r"^\s*(?:[-*_]\s*){3,}$")
_LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(?:\|\s*:?-{3,}:?\s*)+\|?\s*$")
_STRONG_STAR_RE = re.compile(r"\*\*\*([^\n]+?)\*\*\*|\*\*([^\n]+?)\*\*")
_STRONG_UNDER_RE = re.compile(
    r"(?:^|(?<=\s))___([^\n]+?)___(?=\s|[.,!?;:]|$)|(?:^|(?<=\s))__([^\n]+?)__(?=\s|[.,!?;:]|$)"
)
_EM_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)")
_EM_UNDER_RE = re.compile(r"(?:^|(?<=\s))_([^\n]+?)_(?=\s|[.,!?;:]|$)")
_STRIKE_RE = re.compile(r"~~([^~\n]+?)~~")


def _split_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _looks_like_table_row(line: str) -> bool:
    return "|" in line and len(_split_table_row(line)) >= 2


def _summarize_table(header: list[str], rows: list[list[str]]) -> str:
    cols = len(header)
    row_count = len(rows)
    if cols <= 2 and 1 <= row_count <= 3:
        parts = []
        for row in rows:
            padded = [*row, *([""] * max(0, cols - len(row)))]
            cleaned_cells = [_clean_inline(c) for c in padded[:cols]]
            if cols == 2 and cleaned_cells[0] and cleaned_cells[1]:
                parts.append(f"{cleaned_cells[0]}: {cleaned_cells[1]}")
            else:
                parts.append(", ".join(c for c in cleaned_cells if c))
        summary = "; ".join(p for p in parts if p)
        if summary and len(summary) <= 180:
            return summary + ("" if summary.endswith((".", "!", "?")) else ".")
    if row_count == 0:
        return "I shared a table in the chat."
    return f"I shared a {row_count}-row, {cols}-column table in the chat."


def _replace_tables(text: str) -> str:
    lines = text.splitlines()
    out: list[str] = []
    i = 0
    while i < len(lines):
        if i + 1 < len(lines) and _looks_like_table_row(lines[i]) and _TABLE_SEP_RE.match(lines[i + 1]):
            header = _split_table_row(lines[i])
            j = i + 2
            rows: list[list[str]] = []
            while j < len(lines) and _looks_like_table_row(lines[j]) and not _TABLE_SEP_RE.match(lines[j]):
                rows.append(_split_table_row(lines[j]))
                j += 1
            out.append(_summarize_table(header, rows))
            i = j
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def _replace_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    trailing = ""
    while raw and raw[-1] in ".,;:!?\"'":
        trailing = raw[-1] + trailing
        raw = raw[:-1]
    host = ""
    try:
        host = (urlsplit(raw).hostname or "").lower()
    except ValueError:
        host = ""
    if host.startswith("www."):
        host = host[4:]
    spoken = f"a link to {host}" if host and "." in host else "a link in the chat"
    return f"{spoken}{trailing}"


def _clean_inline(text: str) -> str:
    text = _IMAGE_RE.sub(lambda m: m.group(1).strip(), text)
    text = _LINK_RE.sub(lambda m: m.group(1).strip(), text)
    text = _INLINE_CODE_RE.sub(lambda m: m.group(1), text)
    text = _URL_RE.sub(_replace_url, text)
    text = _UUID_RE.sub("that ID", text)
    text = _SHA_RE.sub("that commit", text)
    text = _STRONG_STAR_RE.sub(lambda m: m.group(1) if m.group(1) is not None else m.group(2), text)
    text = _STRONG_UNDER_RE.sub(lambda m: m.group(1) if m.group(1) is not None else m.group(2), text)
    text = _EM_STAR_RE.sub(lambda m: m.group(1), text)
    text = _EM_UNDER_RE.sub(lambda m: m.group(1), text)
    text = _STRIKE_RE.sub(lambda m: m.group(1), text)
    return text


def _truncate_for_speech(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(TRUNCATION_CUE) + 2:
        return TRUNCATION_CUE[:max_chars].rstrip()
    budget = max_chars - len(TRUNCATION_CUE) - 1
    window = text[:budget].rstrip()
    # Prefer ending on a complete sentence when at least a third of the budget is kept.
    sentence_ends = [m.end() for m in re.finditer(r"[.!?](?=\s|$)", window)]
    if sentence_ends and sentence_ends[-1] >= max(20, budget // 3):
        prefix = window[: sentence_ends[-1]].rstrip()
        return f"{prefix} {TRUNCATION_CUE}"
    word_cut = window.rfind(" ")
    if word_cut >= max(20, budget // 3):
        window = window[:word_cut].rstrip(",;:-")
    else:
        window = window.rstrip(",;:-")
    if not window:
        return TRUNCATION_CUE[:max_chars]
    if not window.endswith((".", "!", "?")):
        window += "."
    return f"{window} {TRUNCATION_CUE}"


def _is_closing_fence(line: str, fence_char: str, open_len: int) -> bool:
    stripped = line.lstrip(" \t").rstrip(" \t")
    return len(stripped) >= open_len and stripped == fence_char * len(stripped)


def _replace_code_fences(text: str) -> tuple[str, int]:
    """Replace fenced code blocks using linear-time CommonMark-style fence matching."""
    out: list[str] = []
    code_blocks = 0
    fence_char: str | None = None
    open_len = 0

    for line in text.replace("\r\n", "\n").splitlines():
        if fence_char is None:
            match = _FENCE_OPEN_RE.match(line)
            if match:
                fence = match.group(1)
                info = match.group(2)
                char = fence[0]
                # CommonMark: backtick fence info strings cannot contain backticks.
                if char != "`" or "`" not in info:
                    fence_char = char
                    open_len = len(fence)
                    continue
            out.append(line)
        elif _is_closing_fence(line, fence_char, open_len):
            out.append(_CODE_BLOCK_PLACEHOLDER)
            code_blocks += 1
            fence_char = None
            open_len = 0

    if fence_char is not None:
        out.append(_CODE_BLOCK_PLACEHOLDER)
        code_blocks += 1

    return "\n".join(out), code_blocks


def format_for_speech(text: str, *, max_chars: int = DEFAULT_MAX_SPOKEN_CHARS) -> str:
    """Convert rich markdown/code/URL/ID replies into concise spoken text."""
    if not isinstance(text, str) or not text.strip():
        return ""

    placeholder = _CODE_BLOCK_PLACEHOLDER
    cleaned, code_blocks = _replace_code_fences(text)
    cleaned = _replace_tables(cleaned)

    lines: list[str] = []
    for raw_line in cleaned.splitlines():
        line = _BLOCKQUOTE_RE.sub("", raw_line)
        if _HR_RE.match(line):
            continue
        heading = _HEADING_RE.match(line)
        if heading:
            heading_text = _clean_inline(heading.group(1)).strip()
            if heading_text:
                if not heading_text.endswith((".", "!", "?", ":")):
                    heading_text += "."
                lines.append(heading_text)
            continue
        is_list = bool(_LIST_ITEM_RE.match(line))
        if is_list:
            line = _LIST_ITEM_RE.sub("", line, count=1)
        line = _clean_inline(line).strip()
        if not line:
            continue
        if is_list and not line.endswith((".", "!", "?", ",", ";", ":")):
            line += "."
        lines.append(line)

    joined = " ".join(lines)
    # Collapse consecutive code-block markers into one spoken cue.
    if code_blocks:
        cue = CODE_BLOCK_PLURAL if code_blocks > 1 else CODE_BLOCK_SINGULAR
        joined = re.sub(rf"(?:\s*{re.escape(placeholder)}\s*)+", f" {cue} ", joined)
        # If there were multiple non-adjacent blocks, normalize duplicated cues too.
        if code_blocks > 1 and joined.count(cue) > 1:
            first = True

            def _dedup(_m: re.Match[str]) -> str:
                nonlocal first
                if first:
                    first = False
                    return cue
                return ""

            joined = re.sub(re.escape(cue), _dedup, joined)

    joined = re.sub(r"\s+", " ", joined).strip()
    joined = re.sub(r"\s+([.,!?;:])", r"\1", joined)
    if not joined:
        return ""
    return _truncate_for_speech(joined, max_chars)
