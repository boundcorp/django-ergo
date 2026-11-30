import pytest

from django_ergo.conversation.text_window import read_chunk
from django_ergo.conversation.text_window import read_window
from django_ergo.conversation.text_window import split_lines


def window(text, **kw):
    return read_window(text.encode(), "x", **kw)


def test_short_text_is_unchanged():
    assert window("é\nworld") == "é\nworld"


def test_range_and_continuation():
    result = window(
        "one\ntwo\nthree\nfour",
        start_line=2,
        max_chars=8,
        sha256="abcdef1234567890",
        version=3,
    )
    assert (
        "x lines 2-2 of 4 · sha256 abcdef123456 · version 3 · bytes 4:8 of 18" in result
    )
    assert "2: two" in result
    assert (
        "[truncated at byte 8 of 18; read on with start_byte=8 (or start_line=3)"
        in result
    )
    assert "expected_sha256=abcdef123456" in result
    assert window("a\nb", start_line=3) == "x has 2 lines"


def test_invalid_ranges():
    for args in (
        {"start_line": 0},
        {"start_line": 3, "end_line": 2},
        {"start_byte": -1},
        {"start_line": 1, "start_byte": 0},
        {"end_line": 1, "start_byte": 0},
        {"max_chars": 0},
    ):
        with pytest.raises(ValueError):  # noqa: PT011
            window("a", **args)


def reassemble(text, max_chars):
    """Follow the cursors the way a model would; return the recovered text."""
    data = text.encode()
    pieces, cursor, hops = [], 0, 0
    while cursor < len(data):
        out = read_window(data, "x", start_byte=cursor, max_chars=max_chars)
        header, *rest = out.split("\n")
        assert f"of {len(data)}" in header
        a, b = header.rsplit("bytes ", 1)[1].split(" of ")[0].split(":")
        assert int(a) == cursor and int(b) > cursor  # progress, no gap, no overlap
        pieces.append(data[int(a) : int(b)])
        cursor = int(b)
        hops += 1
        assert hops < 10_000
    return b"".join(pieces).decode()


@pytest.mark.parametrize("budget", [1, 2, 3, 7, 40])
def test_giant_lines_multibyte_and_crlf_reassemble_exactly(budget):
    text = "é" * 50 + "\n" + "😀x" * 20 + "\r\n" + "plain\n\n" + "tail-no-newline-€"
    assert reassemble(text, budget) == text


def test_giant_single_line_cut_is_continued_not_dropped():
    text = "ab" * 30
    first = window(text, start_line=1, max_chars=10)
    assert "1: " in first and "start_byte=7" in first and "of 60" in first
    assert "(or start_line" not in first  # mid-line: no line boundary to offer
    second = window(text, start_byte=7, max_chars=10)
    assert "1+7: " in second and "bytes 7:12 of 60" in second


def test_start_byte_inside_a_character_is_refused():
    with pytest.raises(ValueError, match="nearest earlier boundary is 1"):
        window("a€b", start_byte=2)
    with pytest.raises(ValueError, match="nearest earlier boundary is 1"):
        window("a€b", start_byte=3)
    assert "bytes 4:5 of 5" in window("a€b", start_byte=4)


def test_start_byte_at_end_and_beyond():
    assert window("abc\n", start_byte=4) == "x has 4 bytes; nothing at start_byte=4"
    assert "nothing at" in window("abc\n", start_byte=99)


def test_line_rules_match_edit_receipts():
    text = "a\u2028b\r\nc\x0cd\n"
    assert split_lines(text) == ["a\u2028b", "c\x0cd"]
    out = window(text, start_line=1, end_line=2)
    assert "lines 1-2 of 2" in out and "2: c\x0cd" in out and "1: a\u2028b\n" in out


def test_invalid_utf8_is_refused_when_it_needs_exact_offsets():
    with pytest.raises(ValueError, match="not valid UTF-8"):
        read_window(b"ok\n\xff\n", "x", start_line=1)
    assert read_window(b"ok\xff", "x") == "ok�"  # short unranged stays lenient


def test_budget_never_exceeded_by_more_than_headers():
    text = "\n".join(f"line {n}" for n in range(500))
    out = window(text, start_line=1, max_chars=100)
    body = out.split("\n", 1)[1].rsplit("\n", 1)[0]
    assert len(body) <= 100


def test_read_chunk_trims_partial_tail_and_reports_next():
    data = ("é" * 10).encode()  # 20 bytes
    out = read_chunk(data[:7], "x", start_byte=0, total=20, max_chars=100)
    assert "bytes 0:6 of 20" in out and "start_byte=6" in out
    out = read_chunk(data[6:], "x", start_byte=6, total=20, max_chars=3)
    assert "bytes 6:12 of 20" in out
    with pytest.raises(ValueError, match="inside a multi-byte"):
        read_chunk(data[1:], "x", start_byte=1, total=20)
