"""Unit tests for the Mode B speech-friendly readback formatter."""

from ergonaut.realtime_voice_formatter import CODE_BLOCK_PLURAL, CODE_BLOCK_SINGULAR, TRUNCATION_CUE, format_for_speech


def test_empty_and_whitespace_replies():
    assert format_for_speech("") == ""
    assert format_for_speech("   \n\t  ") == ""


def test_strips_markdown_formatting_preserving_identifiers():
    raw = (
        "# Deployment Summary\n\n"
        "> Important note here\n\n"
        "---\n\n"
        "We updated **bold_value**, __another__, *italic*, _spaced_emphasis_, and ~~old~~.\n"
        "Check `my_snake_case_fn` and see [the runbook](https://example.com/docs/runbook) "
        "plus ![architecture](https://example.com/img.png).\n"
        "- First item\n"
        "2. Second item\n"
    )
    spoken = format_for_speech(raw)
    assert spoken == (
        "Deployment Summary. Important note here We updated bold_value, another, italic, "
        "spaced_emphasis, and old. Check my_snake_case_fn and see the runbook plus architecture. "
        "First item. Second item."
    )
    assert "**" not in spoken
    assert "__" not in spoken
    assert "`" not in spoken
    assert "https://" not in spoken


def test_replaces_single_and_multiple_fenced_code_blocks():
    only_code = "```python\nprint('hello')\n```"
    assert format_for_speech(only_code) == CODE_BLOCK_SINGULAR

    with_prose = "Here is the patch:\n```diff\n-a\n+b\n```\nApply it cleanly."
    assert format_for_speech(with_prose) == f"Here is the patch: {CODE_BLOCK_SINGULAR} Apply it cleanly."

    multiple = "First:\n```sh\nls\n```\nSecond:\n```sh\npwd\n```"
    spoken = format_for_speech(multiple)
    assert CODE_BLOCK_PLURAL in spoken
    assert "ls" not in spoken and "pwd" not in spoken

    unclosed = "Started:\n```python\nx = 42"
    assert format_for_speech(unclosed) == f"Started: {CODE_BLOCK_SINGULAR}"


def test_replaces_urls_uuids_and_commit_shas_without_mangling_ordinary_words():
    raw = (
        "Merged commit 9e14efab into main (full SHA a1b2c3d4e5f6789012345678901234567890abcd). "
        "Session 550e8400-e29b-41d4-a716-446655440000 is at https://github.com/boundcorp/django-ergo/pull/515. "
        "We shipped 42 fixes on 20261229 using deadbeef and decade mode #ff00aa."
    )
    spoken = format_for_speech(raw)
    assert "9e14efab" not in spoken
    assert "a1b2c3d4e5f6789012345678901234567890abcd" not in spoken
    assert "550e8400-e29b-41d4-a716-446655440000" not in spoken
    assert "https://" not in spoken
    assert "a link to github.com" in spoken
    assert "that ID" in spoken
    assert "that commit" in spoken
    # Ordinary words, dates, numbers, and hex colors stay untouched.
    assert "42 fixes" in spoken
    assert "20261229" in spoken
    assert "deadbeef" in spoken
    assert "decade" in spoken
    assert "#ff00aa" in spoken


def test_small_and_wide_markdown_tables():
    small = "| Service | Status |\n| --- | --- |\n| Web | Healthy |\n| Bridge | Ready |"
    assert format_for_speech(small) == "Web: Healthy; Bridge: Ready."

    wide = (
        "| Pod | CPU | Memory | Restarts | Status |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| web-1 | 120m | 512Mi | 0 | Running |\n"
        "| bridge-1 | 80m | 256Mi | 1 | Running |"
    )
    assert format_for_speech(wide) == "I shared a 2-row, 5-column table in the chat."


def test_truncates_cleanly_at_sentence_boundary_with_cue():
    text = "First sentence is short. Second sentence explains the details clearly. Third sentence has much more data."
    spoken = format_for_speech(text, max_chars=90)
    assert len(spoken) <= 90
    assert spoken.endswith(TRUNCATION_CUE)
    assert "First sentence is short." in spoken
    assert "Third sentence" not in spoken


def test_truncates_single_long_run_at_word_boundary():
    text = "word " * 80
    spoken = format_for_speech(text, max_chars=100)
    assert len(spoken) <= 100
    assert spoken.endswith(TRUNCATION_CUE)
