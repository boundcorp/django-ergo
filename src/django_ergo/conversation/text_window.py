"""Bounded, losslessly resumable text windows for model-facing reads.

Units are explicit everywhere. Lines are 1-based and end at ``\\n`` only (a
``\\r`` before it is not part of the line's text), the same rule the attachment
edit receipts use. Byte offsets are 0-based offsets into the UTF-8 file, and a
window ``bytes a:b`` is half-open, like a Python slice, so the next window starts
at ``start_byte=b`` with nothing skipped and nothing repeated. A window never
splits a multi-byte character; the character budget is counted in characters.
"""

from __future__ import annotations

from bisect import bisect_left
from bisect import bisect_right

DEFAULT_MAX_CHARS = 50_000
_UTF8_MAX_CHAR_BYTES = 4


def split_lines(text: str) -> list[str]:
    """Lines of ``text`` as read windows and edit receipts count them."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _validate(start_line, end_line, start_byte, max_chars):
    if start_line is not None and start_line < 1:
        msg = "start_line must be at least 1"
        raise ValueError(msg)
    if end_line is not None and end_line < (start_line or 1):
        msg = "end_line must be at least start_line"
        raise ValueError(msg)
    if start_byte is not None and start_byte < 0:
        msg = "start_byte must be at least 0"
        raise ValueError(msg)
    if start_byte is not None and start_line is not None:
        msg = "give start_line or start_byte, not both"
        raise ValueError(msg)
    if start_byte is not None and end_line is not None:
        msg = "end_line cannot be combined with start_byte"
        raise ValueError(msg)
    if max_chars < 1:
        msg = "max_chars must be positive"
        raise ValueError(msg)


def _check_boundary(data: bytes, index: int, offset: int):
    """``index`` into ``data`` (absolute ``offset``) must start a character."""
    if index < len(data) and (data[index] & 0xC0) == 0x80:  # noqa: PLR2004
        back = 0
        while back < _UTF8_MAX_CHAR_BYTES - 1 and (data[index - back] & 0xC0) == 0x80:  # noqa: PLR2004
            back += 1
        msg = (
            f"start_byte {offset} is inside a multi-byte character; "
            f"the nearest earlier boundary is {offset - back}"
        )
        raise ValueError(msg)


def _meta(sha256, version):
    out = f" · sha256 {sha256[:12]}" if sha256 else ""
    if version is not None:
        out += f" · version {version}"
    return out


def _footer(pos, total, sha256, version, line=None):
    cursor = f"start_byte={pos}"
    if line is not None:
        cursor += f" (or start_line={line})"
    if sha256:
        cursor += f" expected_sha256={sha256[:12]}"
    elif version is not None:
        cursor += f" expected_version={version}"
    return f"[truncated at byte {pos} of {total}; read on with {cursor}]"


def read_window(  # noqa: C901, PLR0912, PLR0913, PLR0915
    data: bytes,
    label: str,
    *,
    start_line=None,
    end_line=None,
    start_byte=None,
    max_chars=DEFAULT_MAX_CHARS,
    sha256="",
    version=None,
):
    """Window over a whole UTF-8 file held in ``data``.

    Short text with no range comes back unchanged. Otherwise the result is a
    numbered window whose header states the lines and the ``bytes a:b of N``
    covered, and, when it stopped early, a footer with the exact cursor to
    continue. A line longer than the budget is cut in characters and continued
    from the byte where it was cut, so no byte is ever skipped or repeated.

    ``data`` must be valid UTF-8 unless the whole text fits the budget
    unranged (then it is decoded leniently, as before).
    """
    _validate(start_line, end_line, start_byte, max_chars)
    total = len(data)
    if start_line is None and end_line is None and start_byte is None:
        # Bytes bound characters from above, so this cheap check can't miss.
        if total <= max_chars:
            return data.decode("utf-8", errors="replace")
    try:
        data.decode("utf-8")
    except UnicodeDecodeError as exc:
        msg = (
            f"{label} is not valid UTF-8 (first bad byte {exc.start}), so it can't "
            "be windowed exactly"
        )
        raise ValueError(msg) from exc
    if start_line is None and end_line is None and start_byte is None:
        text = data.decode("utf-8")
        if len(text) <= max_chars:
            return text
    starts = [0]
    at = data.find(b"\n")
    while at != -1:
        starts.append(at + 1)
        at = data.find(b"\n", at + 1)
    if starts[-1] == total and len(starts) > 1:
        starts.pop()
    if not total:
        starts = []
    count = len(starts)
    if start_byte is not None:
        if start_byte >= total:
            return f"{label} has {total} bytes; nothing at start_byte={start_byte}"
        _check_boundary(data, start_byte, start_byte)
        first = bisect_right(starts, start_byte)
        begin = start_byte
    else:
        first = start_line or 1
        if first > count:
            return f"{label} has {count} lines"
        begin = starts[first - 1]
    last_wanted = min(end_line or count, count)
    stop = starts[last_wanted] if last_wanted < count else total
    rendered: list[str] = []
    remaining = max_chars
    pos = begin
    last = first
    for number in range(first, last_wanted + 1):
        line_start = starts[number - 1]
        a = max(line_start, pos)
        b = starts[number] if number < count else total
        segment = data[a:b].decode("utf-8")
        complete = segment.endswith("\n")
        shown = segment[:-1] if complete else segment
        if complete and shown.endswith("\r"):
            shown = shown[:-1]
        prefix = f"{number}: " if a == line_start else f"{number}+{a - line_start}: "
        if len(prefix) + len(shown) > remaining:
            if rendered:
                break
            keep = max(1, remaining - len(prefix))
            chunk = shown[:keep]
            rendered.append(prefix + chunk)
            # Whole (rest of the) line when it is no longer than the minimum
            # progress of one character: its terminator goes with it.
            pos = b if keep >= len(shown) else a + len(chunk.encode("utf-8"))
            last = number
            break
        rendered.append(prefix + shown)
        remaining -= len(prefix) + len(shown) + 1
        pos = b
        last = number
    header = (
        f"{label} lines {first}-{last} of {count}{_meta(sha256, version)}"
        f" · bytes {begin}:{pos} of {total}"
    )
    out = [header, *rendered]
    if pos < stop:
        i = bisect_left(starts, pos)
        line = i + 1 if i < count and starts[i] == pos else None
        out.append(_footer(pos, total, sha256, version, line))
    return "\n".join(out)


def read_chunk(  # noqa: PLR0913
    data: bytes,
    label: str,
    *,
    start_byte: int,
    total: int,
    max_chars=DEFAULT_MAX_CHARS,
    sha256="",
    version=None,
):
    """Window over a file too large to hold: ``data`` is the slice that starts at
    ``start_byte`` (read with room for ``max_chars`` characters). No line numbers
    here; counting them would scan the whole file."""
    _validate(None, None, start_byte, max_chars)
    if start_byte >= total:
        return f"{label} has {total} bytes; nothing at start_byte={start_byte}"
    _check_boundary(data, 0, start_byte)
    end = len(data)
    # The slice may end inside a character; drop an incomplete tail only.
    while end > 0:
        try:
            text = data[:end].decode("utf-8")
            break
        except UnicodeDecodeError as exc:
            if exc.start >= len(data) - (_UTF8_MAX_CHAR_BYTES - 1) and exc.start < end:
                end = exc.start
                continue
            msg = (
                f"{label} is not valid UTF-8 (first bad byte {start_byte + exc.start}), "
                "so it can't be windowed exactly"
            )
            raise ValueError(msg) from exc
    else:
        text = ""
    chunk = text[:max_chars]
    pos = start_byte + len(chunk.encode("utf-8"))
    header = f"{label}{_meta(sha256, version)} · bytes {start_byte}:{pos} of {total}"
    out = [header, chunk]
    if pos < total:
        out.append(_footer(pos, total, sha256, version))
    return "\n".join(out)
