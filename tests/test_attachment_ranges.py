"""Byte-exact continuation of attachment reads, and one locking contract for
every writer (``update``/``edit``/``append`` and the page writer)."""

from __future__ import annotations

import hashlib
import itertools
import re
import threading

import pytest
from django.contrib.auth import get_user_model
from django.db import connection

from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.attachments import replace_session_file
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.models import ConversationAttachment
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import PrivateExport
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.tool_dispatch import ToolError
from tests.test_bot_plugins import files_bot

User = get_user_model()


@pytest.fixture
def world(tmp_path, settings):
    settings.MEDIA_ROOT = str(tmp_path / "media")
    bot, _, plugin = files_bot(tmp_path, config="max_bytes: 400")
    lee = User.objects.create(username="lee-range")
    other = User.objects.create(username="other-range")
    mine = ConversationSession.objects.create(user=lee, bot_name="filer")
    older = ConversationSession.objects.create(user=lee, bot_name="filer")
    theirs = ConversationSession.objects.create(user=other, bot_name="filer")
    return {
        "plugin": plugin,
        "ctx": ToolContext(bot=bot, session=mine, user=lee),
        "mine": mine,
        "older": older,
        "theirs": theirs,
        "lee": lee,
    }


def follow(plugin, ctx, ref, total, **first):
    """Read the way a model would: carry ``start_byte`` and the sha forward."""
    pieces, cursor, kwargs = [], None, dict(first)
    for _ in range(10_000):
        out = plugin.read(ctx, ref, **kwargs)
        header = out.split("\n", 3)
        assert header[0].startswith("# ")
        body = out.split("\n", 2)[2]
        match = re.search(r"bytes (\d+):(\d+) of (\d+)", body)
        assert match and int(match[3]) == total
        a, b = int(match[1]), int(match[2])
        assert a == (cursor if cursor is not None else a) and b > a
        pieces.append((a, b))
        cursor = b
        if b >= total:
            return pieces
        sha = re.search(r"expected_sha256=([0-9a-f]{12})", body)[1]
        kwargs = {"start_byte": b, "expected_sha256": sha}
    pytest.fail("no progress")


@pytest.mark.django_db
def test_single_giant_line_is_read_without_loss_or_overlap(world):
    plugin, ctx = world["plugin"], world["ctx"]
    text = "é😀" * 90  # one line, 630 bytes: over max_bytes -> chunked path
    row = save_session_file(world["mine"], "giant.txt", text.encode())
    assert row.size > 400
    spans = follow(plugin, ctx, str(row.id), row.size)
    assert spans[0][0] == 0 and spans[-1][1] == row.size
    assert all(x[1] == y[0] for x, y in itertools.pairwise(spans))


@pytest.mark.django_db
def test_line_window_over_budget_continues_inside_the_line(world, tmp_path):
    _, _, plugin = files_bot(tmp_path / "wide", config="max_bytes: 200000")
    ctx = world["ctx"]
    row = save_session_file(
        world["mine"], "one.txt", ("é" * 60_000 + "\nend\n").encode()
    )
    out = plugin.read(ctx, str(row.id), start_line=1)
    assert "lines 1-1 of 2" in out and "· bytes 0:" in out
    assert "(or start_line" not in out  # cut mid-line: only a byte cursor is exact
    spans = follow(plugin, ctx, str(row.id), row.size)
    assert len(spans) >= 2 and spans[-1][1] == row.size
    assert all(x[1] == y[0] for x, y in itertools.pairwise(spans))


@pytest.mark.django_db
def test_receipts_carry_units_version_and_next_cursor(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "big.txt", b"y" * 60_000)
    out = plugin.read(ctx, str(row.id))
    assert f"sha256 {row.sha256[:12]}" in out and "version 1" in out
    assert "bytes 0:50000 of 60000" in out
    assert f"start_byte=50000 expected_sha256={row.sha256[:12]}" in out
    out = plugin.read(ctx, str(row.id), start_byte=50_000, expected_version=1)
    assert "bytes 50000:60000 of 60000" in out and "truncated" not in out


@pytest.mark.django_db
def test_stale_continuation_is_refused_with_current_identity_only(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "s.txt", b"one\ntwo\n")
    old = row.sha256
    plugin.append(ctx, str(row.id), "three")
    with pytest.raises(ToolError) as caught:
        plugin.read(ctx, str(row.id), start_byte=4, expected_sha256=old[:12])
    err = caught.value
    assert err.category == "stale_version"
    assert err.fields["current_version"] == 2
    assert "three" not in str(err) and "three" not in str(err.fields)
    with pytest.raises(ToolError, match="changed since"):
        plugin.read(ctx, str(row.id), expected_version=1)
    with pytest.raises(ToolError, match="at least 12"):
        plugin.read(ctx, str(row.id), expected_sha256="abc")
    assert "three" in plugin.read(ctx, str(row.id), expected_version=2)


@pytest.mark.django_db
def test_bad_cursors_are_refused(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "u.txt", "a€b\n".encode())
    with pytest.raises(ValueError, match="multi-byte"):
        plugin.read(ctx, str(row.id), start_byte=2)
    with pytest.raises(ValueError, match="not both"):
        plugin.read(ctx, str(row.id), start_line=1, start_byte=0)
    assert "nothing at start_byte=99" in plugin.read(ctx, str(row.id), start_byte=99)
    big = save_session_file(world["mine"], "b.txt", ("é" * 300).encode())
    with pytest.raises(ValueError, match="multi-byte"):
        plugin.read(ctx, str(big.id), start_byte=1)
    with pytest.raises(ValueError, match="start_byte"):
        plugin.read(ctx, str(big.id), start_line=1)  # message points at start_byte
    photo = save_session_file(
        world["mine"], "p.png", b"\x89PNG", media_type="image/png"
    )
    with pytest.raises(ValueError, match="not a text file"):
        plugin.read(ctx, str(photo.id), start_byte=0)


@pytest.mark.django_db
def test_read_reaches_no_further_than_one_window_of_a_large_file(world, monkeypatch):
    from django.core.files.storage import FileSystemStorage

    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "huge.txt", b"z" * 500_000)
    sizes = []
    real = FileSystemStorage._open

    def spy(self, name, mode="rb"):
        handle = real(self, name, mode)

        class Spy:
            def __getattr__(self, attr):
                return getattr(handle, attr)

            def read(self, size=-1):
                sizes.append(size)
                return handle.read(size)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return handle.__exit__(*exc)

        return Spy()

    monkeypatch.setattr(FileSystemStorage, "_open", spy)
    out = plugin.read(ctx, str(row.id), start_byte=1000)
    assert "bytes 1000:51000 of 500000" in out
    assert sizes and -1 not in sizes and max(sizes) <= 200_000


@pytest.mark.django_db
def test_authorization_and_private_exports_apply_to_ranged_reads(world):
    plugin, ctx = world["plugin"], world["ctx"]
    secret = save_session_file(world["theirs"], "secret.txt", b"classified\n")
    for kwargs in ({}, {"start_byte": 0}, {"start_line": 1}):
        with pytest.raises(ValueError, match="No file"):
            plugin.read(ctx, str(secret.id), **kwargs)
        with pytest.raises(ValueError, match="No session"):
            plugin.read(ctx, "secret.txt", str(world["theirs"].id), **kwargs)
    # Another chat of the same user is readable (ranged too) unless the bot
    # turned other_sessions off.
    mine_elsewhere = save_session_file(world["older"], "old.txt", b"older\n")
    assert "bytes 2:6 of 6" in plugin.read(ctx, str(mine_elsewhere.id), start_byte=2)
    plugin.other_sessions = False
    with pytest.raises(ValueError, match="own session"):
        plugin.read(ctx, str(mine_elsewhere.id), start_byte=0)
    plugin.other_sessions = True
    # A private export snapshot is destination-only.
    receipt = PrivateExport.objects.create(
        source=world["theirs"],
        destination=world["older"],
        call=StructuredCall.objects.create(kind="fixture", user=world["lee"]),
        authorization_id="a",
        actor_id="1",
        tool_use_id="t",
        manifest_sha256="0" * 64,
    )
    snap = save_session_file(world["older"], "snap.txt", b"snapshot\n")
    snap.private_export = receipt
    snap.save(update_fields=["private_export"])
    with pytest.raises(ValueError, match="No file"):
        plugin.read(ctx, str(snap.id), start_byte=0)


@pytest.mark.django_db
def test_every_writer_refuses_private_exports_and_foreign_rows(world):
    plugin, ctx = world["plugin"], world["ctx"]
    receipt = PrivateExport.objects.create(
        source=world["theirs"],
        destination=world["mine"],
        call=StructuredCall.objects.create(kind="fixture", user=world["lee"]),
        authorization_id="a",
        actor_id="1",
        tool_use_id="t2",
        manifest_sha256="0" * 64,
    )
    snap = save_session_file(world["mine"], "snap.txt", b"snapshot\n")
    snap.private_export = receipt
    snap.save(update_fields=["private_export"])
    sha = snap.sha256
    calls = (
        lambda: plugin.update(ctx, str(snap.id), "x"),
        lambda: plugin.edit(ctx, str(snap.id), "snapshot", "x", False, sha),
        lambda: plugin.append(ctx, str(snap.id), "x"),
        lambda: replace_session_file(snap, b"x"),
    )
    for call in calls:
        with pytest.raises(ValueError, match="immutable"):
            call()
    snap.refresh_from_db()
    assert snap.sha256 == sha and (snap.metadata or {}).get("version", 1) == 1
    other = save_session_file(world["older"], "other.txt", b"x\n")
    for call in (
        lambda: plugin.update(ctx, str(other.id), "y"),
        lambda: plugin.edit(ctx, str(other.id), "x", "y", False, other.sha256),
        lambda: plugin.append(ctx, str(other.id), "y"),
    ):
        with pytest.raises(ValueError, match="read-only|own session|No file"):
            call()


@pytest.mark.django_db
def test_update_precondition_and_version_contract(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "n.txt", b"v1\n")
    first = plugin.update(ctx, str(row.id), "v2\n")  # no precondition: as before
    assert first["version"] == 2
    with pytest.raises(ToolError) as caught:
        plugin.update(ctx, str(row.id), "lost\n", expected_sha256=row.sha256[:12])
    assert caught.value.category == "stale_version"
    assert caught.value.fields["current_sha256"] == first["sha256"]
    with pytest.raises(ToolError, match="changed since"):
        plugin.update(ctx, str(row.id), "lost\n", expected_version=1)
    ok = plugin.update(ctx, str(row.id), "v3\n", expected_sha256=first["sha256"][:12])
    assert ok["version"] == 3
    row.refresh_from_db()
    assert row.file.read() == b"v3\n"
    assert row.sha256 == hashlib.sha256(b"v3\n").hexdigest()


@pytest.mark.django_db
def test_update_does_not_clobber_append_keys_or_other_metadata(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "k.txt", b"")
    plugin.append(ctx, str(row.id), "a", idempotency_key="key-1")
    stale_copy = ConversationAttachment.objects.get(pk=row.pk)  # holds old metadata
    plugin.append(ctx, str(row.id), "b", idempotency_key="key-2")
    replace_session_file(stale_copy, b"fresh\n")  # caller's copy is stale
    row.refresh_from_db()
    keys = [k["key"] for k in row.metadata["append_keys"]]
    assert keys == ["key-1", "key-2"]
    assert row.metadata["version"] == 4
    # A retried append still replays instead of re-applying after the replace.
    replay = plugin.append(ctx, str(row.id), "b", idempotency_key="key-2")
    assert replay["replayed"] is True
    assert ConversationAttachment.objects.get(pk=row.pk).file.read() == b"fresh\n"


def run_threads(jobs):
    results = []

    def runner(job):
        try:
            results.append(job())
        except Exception as exc:  # noqa: BLE001
            results.append(exc)
        finally:
            connection.close()

    barrier = threading.Barrier(len(jobs))

    def gated(job):
        barrier.wait(timeout=10)
        runner(job)

    threads = [threading.Thread(target=gated, args=(j,)) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


@pytest.mark.django_db(transaction=True)
def test_concurrent_update_edit_append_serialise_and_versions_do_not_skip(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "mix.txt", b"base\n")
    pk = str(row.id)
    jobs = [
        lambda: plugin.update(ctx, pk, "replaced\n"),
        lambda: plugin.edit(ctx, pk, "base", "edited", False, row.sha256),
        lambda: plugin.append(ctx, pk, "appended", idempotency_key="k"),
        lambda: plugin.append(ctx, pk, "appended", idempotency_key="k"),
    ]
    results = run_threads(jobs)
    assert len(results) == 4
    errors = [r for r in results if isinstance(r, Exception)]
    assert all(
        isinstance(e, ToolError) and e.category == "stale_version" for e in errors
    )
    fresh = ConversationAttachment.objects.get(pk=row.pk)
    applied = [r for r in results if isinstance(r, dict) and not r.get("replayed")]
    # Exactly one version per applied write, no skips or duplicates.
    assert sorted(r["version"] for r in applied) == list(range(2, 2 + len(applied)))
    assert fresh.metadata["version"] == 1 + len(applied)
    data = fresh.file.read()
    assert fresh.sha256 == hashlib.sha256(data).hexdigest()
    assert fresh.size == len(data)
    assert data.count(b"appended") <= 1


@pytest.mark.django_db(transaction=True)
def test_concurrent_updates_with_the_same_precondition_only_one_wins(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "pre.txt", b"start\n")
    pk, sha = str(row.id), row.sha256
    results = run_threads(
        [
            lambda t=t: plugin.update(ctx, pk, f"{t}\n", expected_sha256=sha)
            for t in "AB"
        ]
    )
    wins = [r for r in results if isinstance(r, dict)]
    losses = [r for r in results if isinstance(r, ToolError)]
    assert len(wins) == 1 and len(losses) == 1
    assert losses[0].category == "stale_version"
    fresh = ConversationAttachment.objects.get(pk=row.pk)
    assert fresh.metadata["version"] == 2 and fresh.file.read() in (b"A\n", b"B\n")


@pytest.mark.django_db(transaction=True)
def test_unconditional_updates_each_count_and_the_file_matches_the_row(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "u.txt", b"0\n")
    pk = str(row.id)
    results = run_threads(
        [lambda n=n: plugin.update(ctx, pk, f"{n}\n") for n in range(6)]
    )
    assert all(isinstance(r, dict) for r in results)
    assert sorted(r["version"] for r in results) == [2, 3, 4, 5, 6, 7]
    fresh = ConversationAttachment.objects.get(pk=row.pk)
    assert fresh.sha256 == hashlib.sha256(fresh.file.read()).hexdigest()
    assert fresh.metadata["version"] == 7


@pytest.mark.django_db(transaction=True)
def test_replaced_files_are_deleted_only_after_commit(world):
    row = save_session_file(world["mine"], "d.txt", b"one\n")
    old = row.file.name
    storage = row.file.storage
    updated = replace_session_file(row, b"two\n")
    assert updated.file.name != old
    assert not storage.exists(old) and storage.exists(updated.file.name)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "required", "optional"),
    [
        (
            "read",
            {"attachment_id"},
            {
                "start_line",
                "end_line",
                "start_byte",
                "expected_sha256",
                "expected_version",
            },
        ),
        (
            "update",
            {"attachment_id", "content"},
            {"expected_sha256", "expected_version"},
        ),
        (
            "edit",
            {"attachment_id", "old_text", "new_text"},
            {"expected_sha256", "expected_version", "replace_all"},
        ),
        (
            "append",
            {"attachment_id", "content"},
            {"expected_sha256", "expected_version", "separator", "idempotency_key"},
        ),
    ],
)
def test_registered_tool_schema_matches_callable(world, name, required, optional):
    import inspect

    tool = next(
        t for t in world["plugin"]._tools() if t.name == f"ergo_attachments_{name}"
    )
    schema = tool.json_schema()
    assert schema["type"] == "object"
    assert all(
        value["type"] in {"string", "integer", "boolean"}
        for value in schema["properties"].values()
    )
    assert set(schema["required"]) == required
    assert required | optional <= set(schema["properties"])
    assert set(schema["properties"]) <= set(inspect.signature(tool.function).parameters)
