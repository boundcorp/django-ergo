"""Tests for Ergonaut message tagging config loading, Django checks, APIs, and SSE stream."""

from __future__ import annotations

import json
import textwrap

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
