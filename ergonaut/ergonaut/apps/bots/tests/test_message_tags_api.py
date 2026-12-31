"""Tests for Ergonaut message tagging config loading, Django checks, APIs, and SSE stream."""

from __future__ import annotations

import json
import textwrap
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django_ergo.bots import webhooks
from django_ergo.bots.registry import BotRegistry
from django_ergo.conversation.models import ConversationSession, MessageTag, SessionMessage

from ergonaut.apps.bots.checks import message_tags_config_check
from ergonaut.apps.bots.loading import Setup, _add_message_tag_config, load_registry
from ergonaut.apps.bots.tests.fakes import fake_registry, say
from ergonaut.apps.users.models import ApiKey

BOT_YAML = """\
name: studio
description: Creative media assistant
engine: {type: claude}
orchestration: true
message_tagging_enabled: true
message_tags:
  - slug: audiographic
    label: AudioGraphic
    description: Audio-reactive visuals, waveforms, and music videos.
    icon: "🎵"
    aliases: [audio-viz, waveform]
  - slug: storyboard
    label: Storyboard
    description: Scene breakdowns, camera angles, and shot lists.
    icon: "🎬"
    aliases: [shots]
"""


@pytest.fixture(autouse=True)
def isolated_decisions_credentials(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setenv("GOOGLE_API_KEY", "")


@pytest.fixture
def studio_folder(tmp_path):
    folder = tmp_path / "studio"
    folder.mkdir(parents=True)
    (folder / "agents.md").write_text("You help plan media projects.")
    (folder / "bot.yaml").write_text(BOT_YAML)
    return folder


@pytest.fixture
def use_studio(studio_folder):
    def install(*responses):
        registry, client = fake_registry(studio_folder, *responses)
        webhooks.set_registry(registry)
        return client

    yield install
    webhooks.set_registry(
        webhooks.load_default_registry
        if hasattr(webhooks, "load_default_registry")
        else __import__("ergonaut.apps.bots.loading", fromlist=["load_registry"]).load_registry
    )


@pytest.fixture
def creator(client):
    user = get_user_model().objects.create_user("creator", "creator@example.com", "pw")
    resp = client.post(
        "/api/auth/login",
        json.dumps({"username": "creator", "password": "pw"}),
        content_type="application/json",
    )
    assert resp.status_code == 200
    return user


def _post(client, url, data=None, **headers):
    return client.post(url, json.dumps(data or {}), content_type="application/json", **headers)


def _patch(client, url, data=None, **headers):
    return client.patch(url, json.dumps(data or {}), content_type="application/json", **headers)


def test_loading_and_system_check_validate_message_tags(tmp_path):
    good = tmp_path / "bots" / "good"
    good.mkdir(parents=True)
    (good / "agents.md").write_text("Hi.")
    (good / "bot.yaml").write_text(BOT_YAML)

    loaded = load_registry(Setup(folders=[good]))
    bot = loaded.get("studio")
    assert bot is not None
    assert bot.definition.message_tagging_enabled is True
    assert bot.definition.message_tags.slugs() == ("audiographic", "storyboard")
    assert bot.definition.message_tags.normalize("waveform") == "audiographic"

    webhooks.set_registry(loaded)
    try:
        assert message_tags_config_check(None) == []
    finally:
        webhooks.set_registry(load_registry)

    bad = tmp_path / "bad_bots" / "broken"
    bad.mkdir(parents=True)
    (bad / "agents.md").write_text("Hi.")
    (bad / "bot.yaml").write_text(
        textwrap.dedent(
            """\
            name: broken
            description: Broken tag config
            engine: {type: claude}
            message_tags:
              - slug: Bad Slug!
                label: Broken
                description: Invalid slug format
            """
        )
    )
    with pytest.raises(Exception):
        BotRegistry.from_paths([bad], skip_broken=False)

    # Host-level ergonaut.yaml invalid message_tags populates setup.failed and triggers E001
    bad_setup = Setup(folders=[good])
    _add_message_tag_config(
        bad_setup,
        {"message_tagging_enabled": "yes", "message_tags": [{"slug": "Bad Slug!", "label": "X", "description": "Y"}]},
        tmp_path / "ergonaut.yaml",
    )
    bad_registry = load_registry(bad_setup)
    webhooks.set_registry(bad_registry)
    try:
        errors = message_tags_config_check(None)
    finally:
        webhooks.set_registry(load_registry)
    assert len(errors) >= 1
    assert any(e.id == "ergonaut_bots.E001" for e in errors)


@pytest.mark.django_db(transaction=True)
def test_bot_and_session_message_tags_api_and_toggling(client, creator, use_studio):
    use_studio(say("Welcome to Studio!"), say("Waveform ready."))

    # Bot listing & detail expose catalog metadata and message_tagging_enabled
    bots = client.get("/api/bots").json()
    assert len(bots) == 1
    assert bots[0]["message_tagging_enabled"] is True
    assert [t["slug"] for t in bots[0]["message_tags"]] == ["audiographic", "storyboard"]

    bot_detail = client.get("/api/bots/studio").json()
    assert bot_detail["message_tagging_enabled"] is True
    assert bot_detail["message_tags"][0]["aliases"] == ["audio-viz", "waveform"]

    catalog_resp = client.get("/api/bots/studio/message-tags")
    assert catalog_resp.status_code == 200
    assert catalog_resp.json()["message_tags"][1]["slug"] == "storyboard"

    # Root (main) session defaults to message_tagging_enabled=True
    root = _post(client, "/api/bots/studio/root").json()
    assert root["message_tagging_enabled"] is True

    # Toggle works on main (and with ApiKey Bearer auth too — no human_only gate!)
    _, raw_key = ApiKey.issue(creator, "cli-agent")
    auth_headers = {"HTTP_AUTHORIZATION": f"Bearer {raw_key}"}

    off = _post(client, f"/api/sessions/{root['id']}/message-tagging", {"enabled": False}, **auth_headers)
    assert off.status_code == 200
    assert off.json()["message_tagging_enabled"] is False
    assert ConversationSession.objects.get(pk=root["id"]).message_tagging_enabled is False

    on = _post(client, f"/api/sessions/{root['id']}/message-tagging", {"enabled": True})
    assert on.status_code == 200
    assert on.json()["message_tagging_enabled"] is True

    # Send first turn WITHOUT tag lens, second turn WITH active_tag_scope=["waveform"] (alias -> audiographic)
    t1 = _post(client, f"/api/sessions/{root['id']}/messages", {"text": "Hello studio"})
    assert t1.status_code == 200

    # Unknown tag in active_tag_scope returns 400
    bad_scope = _post(
        client,
        f"/api/sessions/{root['id']}/messages",
        {"text": "Nope", "active_tag_scope": ["not-in-catalog"]},
    )
    assert bad_scope.status_code == 400

    t2 = _post(
        client,
        f"/api/sessions/{root['id']}/messages",
        {"text": "Pulse bars on the bass", "active_tag_scope": ["waveform"]},
    )
    assert t2.status_code == 200

    # Human conversational messages (filter out tool_result role='user' rows)
    human_msgs = [
        m
        for m in SessionMessage.objects.filter(session_id=root["id"], role="user").order_by("sequence")
        if m.content_blocks.filter(block_type="text").exists()
    ]
    assert len(human_msgs) == 2
    assert human_msgs[1].tags == ["audiographic"]
    lens_row = MessageTag.objects.get(message=human_msgs[1], key="audiographic", removed_at__isnull=True)
    assert lens_row.source == "lens"

    # Message filtering on GET /sessions/{id}?tag=... and /sessions/{id}/messages?tag=... (with alias!)
    filtered_detail = client.get(f"/api/sessions/{root['id']}?tag=audio-viz").json()
    filtered_seqs = [m["line"] for m in filtered_detail["messages"]]
    assert human_msgs[1].sequence in filtered_seqs
    assert human_msgs[0].sequence not in filtered_seqs

    msg_list = client.get(f"/api/sessions/{root['id']}/messages?tag=audiographic").json()
    assert [m["line"] for m in msg_list] == [human_msgs[1].sequence]
    assert msg_list[0]["tags"] == ["audiographic"]

    # Files directly attached to a message follow the same tag scope.
    from django_ergo.conversation.attachments import save_session_file

    session = ConversationSession.objects.get(pk=root["id"])
    untagged = save_session_file(session, "untagged.txt", b"old")
    tagged = save_session_file(session, "tagged.txt", b"new")
    untagged.message_sequence = human_msgs[0].sequence
    untagged.save(update_fields=["message_sequence"])
    tagged.message_sequence = human_msgs[1].sequence
    tagged.save(update_fields=["message_sequence"])
    off_topic = save_session_file(session, "off-topic.txt", b"other", source="bot")
    off_topic.created_at = human_msgs[0].created_at + timedelta(microseconds=1)
    off_topic.save(update_fields=["created_at"])
    bot_file = save_session_file(session, "bot.txt", b"generated", source="bot")
    bot_file.created_at = human_msgs[1].created_at + timedelta(microseconds=1)
    bot_file.save(update_fields=["created_at"])
    files = client.get(f"/api/sessions/{root['id']}/attachments?tag=audio-viz")
    assert files.status_code == 200
    assert {row["id"] for row in files.json()} == {str(tagged.id), str(bot_file.id)}

    # Patch & delete message tags as user (via ApiKey or session cookie)
    first_line = human_msgs[0].sequence
    patched = _patch(
        client,
        f"/api/sessions/{root['id']}/messages/{first_line}/tags",
        {"add": ["shots"], "reason": "Manual fix"},
        **auth_headers,
    )
    assert patched.status_code == 200
    assert patched.json()["tags"] == ["storyboard"]
    assert patched.json()["entries"][0]["source"] == "user"

    bad_tag = _post(
        client,
        f"/api/sessions/{root['id']}/messages/{first_line}/tags",
        {"tags": ["invented-tag"]},
    )
    assert bad_tag.status_code == 400

    # Inventory endpoint shows counts and catalog metadata
    inv = client.get(f"/api/sessions/{root['id']}/message-tags").json()
    by_slug = {item["slug"]: item for item in inv}
    assert by_slug["audiographic"]["count"] >= 1
    assert by_slug["audiographic"]["label"] == "AudioGraphic"
    assert by_slug["storyboard"]["count"] == 1

    # Remove tag via DELETE
    removed = client.delete(f"/api/sessions/{root['id']}/messages/{first_line}/tags/shots")
    assert removed.status_code == 200
    assert removed.json()["tags"] == []
    assert SessionMessage.objects.get(session_id=root["id"], sequence=first_line).tags == []


@pytest.mark.django_db(transaction=True)
def test_stream_snapshot_includes_tags(client, creator, use_studio):
    from ergonaut.api.stream import _snapshot

    use_studio(say("Done."))
    root = _post(client, "/api/bots/studio/root").json()
    _post(
        client,
        f"/api/sessions/{root['id']}/messages",
        {"text": "Make shot list", "active_tag_scope": ["storyboard"]},
    )
    messages, *_ = _snapshot(root["id"], 0, {})
    assert any("storyboard" in (m.get("tags") or []) for m in messages)


@pytest.mark.django_db(transaction=True)
def test_message_tag_endpoints_enforce_session_owner_and_conversational_rows(client, creator, use_studio):
    use_studio(say("Done."))
    root = _post(client, "/api/bots/studio/root").json()
    assert _post(client, f"/api/sessions/{root['id']}/messages", {"text": "Hello"}).status_code == 200
    session = ConversationSession.objects.get(pk=root["id"])
    human = session.messages.filter(role="user").first()
    tool = SessionMessage.objects.create(session=session, role="assistant", sequence=100)
    from django_ergo.conversation.models import MessageBlock

    MessageBlock.objects.create(message=tool, sequence=0, block_type="tool_use", tool_use_id="t1", tool_name="lookup")
    rejected = _patch(client, f"/api/sessions/{root['id']}/messages/100/tags", {"add": ["audiographic"]})
    assert rejected.status_code == 400
    assert not MessageTag.objects.filter(message=tool).exists()

    other = get_user_model().objects.create_user("other-owner", "other@example.com", "pw")
    client.force_login(other)
    url = f"/api/sessions/{root['id']}"
    for suffix in ("", "/messages?tag=audiographic", "/message-tags"):
        assert client.get(url + suffix).status_code == 404
    assert _post(client, url + "/message-tagging", {"enabled": False}).status_code == 404
    endpoint = url + f"/messages/{human.sequence}/tags"
    assert _post(client, endpoint, {"tags": ["audiographic"]}).status_code == 404
    assert _patch(client, endpoint, {"add": ["audiographic"]}).status_code == 404
    assert client.delete(endpoint + "/audiographic").status_code == 404
    assert not MessageTag.objects.filter(message=human).exists()


@pytest.mark.django_db(transaction=True)
def test_stream_snapshot_propagates_message_tagging_toggle(client, creator, use_studio):
    from ergonaut.api.stream import _snapshot

    use_studio()
    root = _post(client, "/api/bots/studio/root").json()
    seen = {}
    assert _snapshot(root["id"], -1, seen)[5]["message_tagging_enabled"] is True
    ConversationSession.objects.filter(pk=root["id"]).update(message_tagging_enabled=False)
    assert _snapshot(root["id"], -1, seen)[5]["message_tagging_enabled"] is False
    assert "message_tagging_enabled" not in _snapshot(root["id"], -1, seen)[5]


@pytest.mark.django_db(transaction=True)
def test_inbox_keeps_lenses_in_separate_batches_and_defers_scope_changes(client, creator, use_studio):
    from ergonaut.apps.bots import tasks

    use_studio()
    root = _post(client, "/api/bots/studio/root").json()
    session = ConversationSession.objects.get(pk=root["id"])
    tasks.push_message(session.id, "Audio one", active_tag_scope=["audiographic"])
    tasks.push_message(session.id, "Audio two", active_tag_scope=["audiographic"])
    tasks.push_message(session.id, "Shots", active_tag_scope=["storyboard"])
    tasks.push_message(session.id, "Unfiltered")
    assert [item["text"] for item in tasks.drain_inbox(session.id)] == ["Audio one", "Audio two"]
    session.active_tag_scope = ("audiographic",)
    assert tasks.InboxControl(session)._check().stop is True
    assert [item["text"] for item in tasks.peek_inbox(session.id)] == ["Shots", "Unfiltered"]
    assert [item["text"] for item in tasks.drain_inbox(session.id)] == ["Shots"]
    assert [item["text"] for item in tasks.drain_inbox(session.id)] == ["Unfiltered"]


@pytest.mark.django_db(transaction=True)
def test_scoped_midturn_message_keeps_lens_stamp(client, creator, use_studio):
    from ergonaut.apps.bots import tasks
    from ergonaut.apps.bots.tests.fakes import tool_call
    from ergonaut.apps.bots.tests.test_turn_control import during_first_call

    fake = use_studio(tool_call("lookup", {}), say("Waveform ready"))
    root = _post(client, "/api/bots/studio/root").json()
    during_first_call(fake, lambda: tasks.push_message(root["id"], "More audio", active_tag_scope=["audiographic"]))
    response = _post(
        client, f"/api/sessions/{root['id']}/messages", {"text": "Audio", "active_tag_scope": ["audiographic"]}
    )
    assert response.status_code == 200
    session = ConversationSession.objects.get(pk=root["id"])
    human = [
        m
        for m in session.messages.filter(role="user")
        if m.content_blocks.filter(block_type="text", text="More audio").exists()
    ]
    assert len(human) == 1
    assert human[0].tags == ["audiographic"]
    assert MessageTag.objects.get(message=human[0], removed_at__isnull=True).source == "lens"


@pytest.mark.django_db(transaction=True)
def test_sparse_tag_queries_and_inventory(client, creator, use_studio, django_assert_max_num_queries):
    from unittest.mock import patch

    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django_ergo.conversation.models import ConversationAttachment, MessageBlock, StructuredCall

    use_studio()
    root = _post(client, "/api/bots/studio/root").json()
    session = ConversationSession.objects.get(pk=root["id"])
    messages = [
        SessionMessage(session=session, role="user", sequence=i, tags=["audiographic"] if i in (5, 299) else [])
        for i in range(300)
    ]
    SessionMessage.objects.bulk_create(messages)
    MessageBlock.objects.bulk_create(
        [MessageBlock(message=m, sequence=0, block_type="text", text=f"message {m.sequence}") for m in messages]
    )
    StructuredCall.objects.bulk_create(
        [StructuredCall(session=session, kind="test", first_sequence=i, last_sequence=i) for i in range(300)]
        + [StructuredCall(session=session, kind="span", first_sequence=4, last_sequence=5)]
    )
    ConversationAttachment.objects.create(
        session=session, message_sequence=5, kind="image", media_type="image/png", filename="selected.png"
    )
    tool = SessionMessage.objects.create(session=session, role="user", sequence=301, tags=["audiographic"])
    MessageBlock.objects.create(message=tool, sequence=0, block_type="tool_result", tool_result_for="x")
    context = SessionMessage.objects.create(session=session, role="user", sequence=302, tags=["audiographic"])
    MessageBlock.objects.create(message=context, sequence=0, block_type="text", text="  <system-reminder>internal")
    url = f"/api/sessions/{session.id}"
    with django_assert_max_num_queries(40), CaptureQueriesContext(connection) as queries:
        response = client.get(url + "?tag=audiographic")
    assert response.status_code == 200
    result = response.json()
    assert [m["line"] for m in result["messages"]] == [5, 299, 301, 302]
    assert {c["first_sequence"] for c in result["calls"]} == {4, 5, 299}
    assert any("message_sequence" in q["sql"] and " IN (" in q["sql"] for q in queries.captured_queries)
    with django_assert_max_num_queries(20), CaptureQueriesContext(connection) as empty_queries:
        result = client.get(url + "/messages?tag=storyboard").json()
    assert result == []
    assert not any(
        "django_ergo_messageblock" in q["sql"] or "django_ergo_conversationattachment" in q["sql"]
        for q in empty_queries.captured_queries
    )
    with (
        django_assert_max_num_queries(40),
        patch("ergonaut.api.bots.calls_in") as calls_in,
        patch("ergonaut.api.bots.calls_at_sequences") as calls_at_sequences,
    ):
        empty_detail = client.get(url + "?tag=storyboard").json()
    assert empty_detail["messages"] == [] and empty_detail["calls"] == []
    calls_in.assert_not_called()
    calls_at_sequences.assert_not_called()
    with django_assert_max_num_queries(20), CaptureQueriesContext(connection) as queries:
        inventory = client.get(url + "/message-tags").json()
    item = next(item for item in inventory if item["slug"] == "audiographic")
    assert item["count"] == 2
    from django.utils.dateparse import parse_datetime

    expected = messages[299].created_at
    assert parse_datetime(item["last_used"]) == expected.replace(microsecond=expected.microsecond // 1000 * 1000)
    assert not any('SELECT "django_ergo_messageblock".' in q["sql"] for q in queries.captured_queries)


@pytest.mark.django_db
def test_shared_files_follow_delivery_turn_and_uploads_follow_next_turn(client, creator, use_studio):
    from asgiref.sync import async_to_sync
    from django.utils import timezone
    from django_ergo.conversation.attachments import save_session_file
    from django_ergo.conversation.messages import add_message
    from django_ergo.conversation.models import ThreadMessage

    use_studio()
    recipient = ConversationSession.objects.create(user=creator, bot_name="studio", engine_type="claude")
    source = ConversationSession.objects.create(user=creator, bot_name="studio", engine_type="claude")
    base = timezone.now() - timedelta(minutes=5)

    def turn(text, tags, seconds, provenance=None):
        row = async_to_sync(add_message)(
            recipient, "user", [{"block_type": "text", "text": text}], tags=tags, provenance=provenance or {}
        )
        SessionMessage.objects.filter(pk=row.pk).update(created_at=base + timedelta(seconds=seconds))
        return row

    first = turn("Earlier", ["storyboard"], 1)
    collision = save_session_file(source, "collision.txt", b"one")
    collision.message_sequence = first.sequence
    collision.save(update_fields=["message_sequence"])
    missing = save_session_file(source, "missing.txt", b"two")
    missing.message_sequence = 9999
    missing.save(update_fields=["message_sequence"])
    share = ThreadMessage.objects.create(
        sender_session=source,
        recipient_session=recipient,
        text="Share",
        metadata={"attachments": [{"id": str(collision.id)}, {"id": str(missing.id)}]},
    )
    ThreadMessage.objects.filter(pk=share.pk).update(created_at=base + timedelta(seconds=2))
    intervening = turn("Intervening", ["storyboard"], 2.5)
    delivery = turn(
        "Delivered",
        ["audiographic"],
        3,
        {"kind": "forwarded", "attachments": [{"id": str(collision.id)}, {"id": str(missing.id)}]},
    )
    upload = save_session_file(recipient, "upload.txt", b"upload", source="upload")
    type(upload).objects.filter(pk=upload.pk).update(created_at=base + timedelta(seconds=2.75))
    url = f"/api/sessions/{recipient.id}/attachments"

    def ids(tag):
        response = client.get(f"{url}?tag={tag}")
        assert response.status_code == 200
        return {row["id"] for row in response.json()}

    assert ids("audiographic") == {str(collision.id), str(missing.id), str(upload.id)}
    assert ids("storyboard") == set()
    # A later delivery of the same files belongs to both tagged turns.
    second_share = ThreadMessage.objects.create(
        sender_session=source,
        recipient_session=recipient,
        text="Share again",
        metadata={"attachments": [{"id": str(collision.id)}, {"id": str(missing.id)}]},
    )
    ThreadMessage.objects.filter(pk=second_share.pk).update(created_at=base + timedelta(seconds=3.5))
    reshared = turn(
        "Shared again", ["storyboard"], 4, {"attachments": [{"id": str(collision.id)}, {"id": str(missing.id)}]}
    )
    assert ids("audiographic") == {str(collision.id), str(missing.id), str(upload.id)}
    assert ids("storyboard") == {str(collision.id), str(missing.id)}
    reshared.delete()
    second_share.delete()
    # Recorded deliveries may carry only the thread message ID.
    SessionMessage.objects.filter(pk=delivery.pk).update(provenance={"thread_message_id": str(share.id)})
    assert ids("audiographic") == {str(collision.id), str(missing.id), str(upload.id)}
    assert ids("storyboard") == set()
    # Legacy rows without an explicit delivery ID still select the following turn.
    SessionMessage.objects.filter(pk=delivery.pk).update(provenance={})
    assert ids("storyboard") == {str(collision.id), str(missing.id)}
    intervening.delete()
    assert ids("audiographic") == {str(collision.id), str(missing.id), str(upload.id)}
    SessionMessage.objects.filter(pk=delivery.pk).update(tags=["storyboard"])
    assert ids("audiographic") == set()
    assert ids("storyboard") == {str(collision.id), str(missing.id), str(upload.id)}


@pytest.mark.django_db
def test_sparse_attachment_tags_do_not_load_history(client, creator, use_studio, django_assert_max_num_queries):
    from unittest.mock import patch

    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from django.utils import timezone
    from django_ergo.conversation.models import ConversationAttachment, MessageBlock, ThreadMessage

    use_studio()
    session = ConversationSession.objects.create(user=creator, bot_name="studio", engine_type="claude")
    source = ConversationSession.objects.create(user=creator, bot_name="studio", engine_type="claude")
    base = timezone.now() - timedelta(minutes=10)
    messages = [
        SessionMessage(session=session, role="user", sequence=i, tags=["audiographic"] if i in (5, 299) else [])
        for i in range(305)
    ]
    for i in (300, 301, 302, 304):
        messages[i].role = "assistant" if i in (302, 304) else "user"
    SessionMessage.objects.bulk_create(messages)
    MessageBlock.objects.bulk_create(
        [
            MessageBlock(
                message=m,
                sequence=0,
                block_type="tool_result" if m.sequence == 300 else "text",
                text="<system-reminder>internal" if m.sequence == 301 else "message",
                tool_result_for="x" if m.sequence == 300 else "",
            )
            for m in messages
        ]
    )
    for m in messages:
        SessionMessage.objects.filter(pk=m.pk).update(created_at=base + timedelta(seconds=m.sequence))
    inherited = ConversationAttachment.objects.create(
        session=session, message_sequence=302, kind="image", filename="inherited.png"
    )
    excluded = ConversationAttachment.objects.create(
        session=session, message_sequence=304, kind="image", filename="excluded.png"
    )
    upload = ConversationAttachment.objects.create(session=session, source="upload", kind="file", filename="upload.txt")
    ConversationAttachment.objects.filter(pk=upload.pk).update(
        created_at=base + timedelta(seconds=298, milliseconds=500)
    )
    shared = ConversationAttachment.objects.create(session=source, kind="file", filename="shared.txt")
    share = ThreadMessage.objects.create(
        sender_session=source,
        recipient_session=session,
        text="Share",
        metadata={"attachments": [{"id": str(shared.id)}]},
    )
    SessionMessage.objects.filter(pk=messages[302].pk).update(provenance={"thread_message_id": str(share.id)})
    # Compile the nested correlation for both supported SQL dialects. The
    # scalar subquery must select only the sequence column on each backend.
    from django.db.backends.sqlite3.base import DatabaseWrapper
    from django.db.models import Exists, OuterRef, Subquery

    from ergonaut.api.bots import _message_visibility_predicates

    attachments, _, user_text = _message_visibility_predicates()
    conv = session.messages.filter(role="user").filter(Exists(attachments) | Exists(user_text))
    previous = conv.filter(sequence__lte=OuterRef("sequence")).order_by("-sequence").values("sequence")[:1]
    query = (
        session.messages.filter(sequence__in=[302])
        .annotate(turn_user_seq=Subquery(previous))
        .values("sequence", "turn_user_seq")
    )
    sqlite = DatabaseWrapper({"NAME": ":memory:", "ENGINE": "django.db.backends.sqlite3"}, alias="sql_compile")
    for db in (connection, sqlite):
        sql, params = query.query.get_compiler(connection=db).as_sql()
        assert "SELECT" in sql and "EXISTS" in sql and params

    url = f"/api/sessions/{session.id}/attachments"
    with (
        django_assert_max_num_queries(25),
        CaptureQueriesContext(connection) as queries,
        patch("ergonaut.api.bots.SessionSource") as history,
    ):
        response = client.get(url + "?tag=audiographic")
    assert response.status_code == 200
    assert {row["id"] for row in response.json()} == {str(inherited.id), str(upload.id), str(shared.id)}
    assert str(excluded.id) not in {row["id"] for row in response.json()}
    history.assert_not_called()
    assert not any('SELECT "django_ergo_messageblock".' in q["sql"] for q in queries.captured_queries)
    with django_assert_max_num_queries(15), CaptureQueriesContext(connection) as queries:
        response = client.get(url + "?tag=storyboard")
    assert response.json() == []
    assert not any("django_ergo_messageblock" in q["sql"] for q in queries.captured_queries)
