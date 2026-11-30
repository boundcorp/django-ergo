"""Whole-file replacement (``ergo_attachments_update``, the page writer) is
serialised under a row lock, versioned, and can carry a stale-write guard."""

from __future__ import annotations

import hashlib
import threading

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.db import transaction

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


def rewrite_then_fail(row):
    with transaction.atomic():
        replace_session_file(row, b"three\n")
        msg = "boom"
        raise RuntimeError(msg)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def category(exc: ToolError) -> str:
    return exc.fields["category"]


@pytest.mark.django_db
def test_replace_refuses_private_exports_and_foreign_rows(world):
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
    for call in (
        lambda: plugin.update(ctx, str(snap.id), "x"),
        lambda: replace_session_file(snap, b"x"),
    ):
        with pytest.raises(ValueError, match="immutable"):
            call()
    snap.refresh_from_db()
    assert snap.sha256 == sha and (snap.metadata or {}).get("version", 1) == 1
    # The lock re-checks the row, not the caller's possibly stale copy.
    live = save_session_file(world["mine"], "live.txt", b"live\n")
    stale_copy = ConversationAttachment.objects.get(pk=live.pk)
    live.private_export = receipt
    live.save(update_fields=["private_export"])
    with pytest.raises(ToolError, match="immutable"):
        replace_session_file(stale_copy, b"x")
    assert ConversationAttachment.objects.get(pk=live.pk).file.read() == b"live\n"
    other = save_session_file(world["older"], "other.txt", b"x\n")
    with pytest.raises(ValueError, match="read-only"):
        plugin.update(ctx, str(other.id), "y")
    secret = save_session_file(world["theirs"], "secret.txt", b"classified\n")
    with pytest.raises(ValueError, match="No file"):
        plugin.update(ctx, str(secret.id), "y")
    assert (
        ConversationAttachment.objects.get(pk=secret.pk).file.read() == b"classified\n"
    )


@pytest.mark.django_db
def test_update_precondition_and_version_contract(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "n.txt", b"v1\n")
    first = plugin.update(ctx, str(row.id), "v2\n")  # no precondition: as before
    assert first["version"] == 2 and first["sha256"] == sha(b"v2\n")
    with pytest.raises(ToolError) as caught:
        plugin.update(ctx, str(row.id), "lost\n", expected_sha256=row.sha256[:12])
    assert category(caught.value) == "stale_version"
    assert caught.value.fields["current_sha256"] == first["sha256"]
    assert caught.value.fields["current_version"] == 2
    assert "v2" not in str(caught.value)  # identity only, no content
    with pytest.raises(ToolError, match="changed since"):
        plugin.update(ctx, str(row.id), "lost\n", expected_version=1)
    with pytest.raises(ToolError, match="at least 12"):
        plugin.update(ctx, str(row.id), "lost\n", expected_sha256="abc")
    ok = plugin.update(ctx, str(row.id), "v3\n", expected_sha256=first["sha256"][:12])
    assert ok["version"] == 3
    row.refresh_from_db()
    assert row.file.read() == b"v3\n" and row.sha256 == sha(b"v3\n")


@pytest.mark.django_db
def test_replace_keeps_metadata_another_writer_stored(world):
    row = save_session_file(world["mine"], "k.txt", b"", metadata={"mine": 1})
    stale_copy = ConversationAttachment.objects.get(pk=row.pk)
    ConversationAttachment.objects.filter(pk=row.pk).update(
        metadata={"mine": 1, "other_writer": [1, 2], "version": 5}
    )
    replace_session_file(stale_copy, b"fresh\n", metadata={"added": True})
    fresh = ConversationAttachment.objects.get(pk=row.pk)
    assert fresh.metadata == {
        "mine": 1,
        "other_writer": [1, 2],
        "added": True,
        "version": 6,
    }
    assert stale_copy.metadata["version"] == 6  # caller's copy refreshed in place


def run_threads(jobs):
    results = []
    barrier = threading.Barrier(len(jobs))

    def gated(job):
        try:
            barrier.wait(timeout=10)
            results.append(job())
        except Exception as exc:  # noqa: BLE001
            results.append(exc)
        finally:
            connection.close()

    threads = [threading.Thread(target=gated, args=(j,)) for j in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    return results


@pytest.mark.django_db(transaction=True)
def test_concurrent_updates_with_the_same_precondition_only_one_wins(world):
    plugin, ctx = world["plugin"], world["ctx"]
    row = save_session_file(world["mine"], "pre.txt", b"start\n")
    pk, start = str(row.id), row.sha256
    results = run_threads(
        [
            lambda t=t: plugin.update(ctx, pk, f"{t}\n", expected_sha256=start)
            for t in "AB"
        ]
    )
    wins = [r for r in results if isinstance(r, dict)]
    losses = [r for r in results if isinstance(r, ToolError)]
    assert len(wins) == 1 and len(losses) == 1
    assert category(losses[0]) == "stale_version"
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
    data = fresh.file.read()
    assert fresh.sha256 == sha(data) and fresh.size == len(data)
    assert fresh.metadata["version"] == 7
    assert [r["sha256"] for r in results].count(fresh.sha256) == 1


@pytest.mark.django_db(transaction=True)
def test_replaced_file_is_deleted_only_after_commit(world):
    row = save_session_file(world["mine"], "d.txt", b"one\n")
    old, storage = row.file.name, row.file.storage
    updated = replace_session_file(row, b"two\n")
    assert updated.file.name != old
    assert not storage.exists(old) and storage.exists(updated.file.name)
    with pytest.raises(RuntimeError, match="boom"):
        rewrite_then_fail(updated)
    fresh = ConversationAttachment.objects.get(pk=row.pk)
    assert fresh.file.read() == b"two\n" and fresh.metadata["version"] == 2


@pytest.mark.django_db(transaction=True)
def test_outer_rollback_leaves_no_new_file_and_keeps_the_old_one(world):
    row = save_session_file(world["mine"], "r.txt", b"one\n")
    old, storage = row.file.name, row.file.storage
    before = set(storage.listdir(old.rsplit("/", 1)[0])[1]) if "/" in old else None
    with pytest.raises(RuntimeError, match="boom"):
        rewrite_then_fail(ConversationAttachment.objects.get(pk=row.pk))
    fresh = ConversationAttachment.objects.get(pk=row.pk)
    assert fresh.file.name == old and storage.exists(old)
    assert fresh.file.read() == b"one\n"
    assert fresh.sha256 == sha(b"one\n") and fresh.metadata.get("version", 1) == 1
    if before is not None:
        assert set(storage.listdir(old.rsplit("/", 1)[0])[1]) == before


@pytest.mark.django_db(transaction=True)
def test_savepoint_rollback_removes_only_the_inner_write(world):
    row = save_session_file(world["mine"], "s.txt", b"one\n")
    storage = row.file.storage
    with transaction.atomic():
        first = replace_session_file(row, b"two\n")
        kept = first.file.name
        with pytest.raises(RuntimeError, match="boom"):
            rewrite_then_fail(first)
        assert storage.exists(kept)
    fresh = ConversationAttachment.objects.get(pk=row.pk)
    assert fresh.file.read() == b"two\n" and storage.exists(fresh.file.name)
    folder = fresh.file.name.rsplit("/", 1)[0] if "/" in fresh.file.name else ""
    assert len(storage.listdir(folder)[1]) == 1


@pytest.mark.django_db(transaction=True)
def test_commit_keeps_the_new_file_and_removes_the_old_one(world):
    row = save_session_file(world["mine"], "c.txt", b"one\n")
    old, storage = row.file.name, row.file.storage
    with transaction.atomic():
        updated = replace_session_file(row, b"two\n")
        assert storage.exists(old) and storage.exists(updated.file.name)
    assert not storage.exists(old) and storage.exists(updated.file.name)
    assert ConversationAttachment.objects.get(pk=row.pk).file.read() == b"two\n"
