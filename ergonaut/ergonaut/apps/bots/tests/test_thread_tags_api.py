import json
import textwrap

import pytest
from django.contrib.auth import get_user_model
from django_ergo.bots import webhooks
from django_ergo.bots.tags import set_tags
from django_ergo.conversation.models import ConversationSession, ThreadTag

from ergonaut.apps.bots.loading import find_setup, load_registry
from ergonaut.apps.bots.tests.fakes import fake_registry

BOT_YAML = """
name: kitchen
description: Runs the kitchen
engine: {type: claude}
orchestration: true
tags:
  keys:
    kind:
      description: Work kind
      exclusive: true
      values:
        fix: Bug fix
        feature: Feature work
    urgent:
      description: Urgent item
"""


def _login(client, username="tagger"):
    user = get_user_model().objects.create_user(username, f"{username}@example.com", "pw")
    res = client.post(
        "/api/auth/login",
        json.dumps({"username": username, "password": "pw"}),
        content_type="application/json",
    )
    assert res.status_code == 200
    return user


@pytest.fixture
def tagged_bot(tmp_path):
    folder = tmp_path / "kitchen"
    folder.mkdir()
    (folder / "agents.md").write_text("You run the kitchen.")
    (folder / "bot.yaml").write_text(textwrap.dedent(BOT_YAML))
    registry, _ = fake_registry(folder)
    webhooks.set_registry(registry)
    yield registry
    webhooks.set_registry(load_registry)


@pytest.mark.django_db(transaction=True)
def test_loading_merges_ergonaut_yaml_tag_hints(tmp_path):
    bot_dir = tmp_path / "helper"
    bot_dir.mkdir()
    (bot_dir / "agents.md").write_text("Helpful")
    (bot_dir / "bot.yaml").write_text(
        textwrap.dedent(
            """
            name: helper
            tags:
              keys:
                kind:
                  values: [fix, feature]
            """
        )
    )
    (tmp_path / "ergonaut.yaml").write_text(
        textwrap.dedent(
            """
            bots: [helper]
            tags:
              keys:
                project:
                  description: Project tag
            """
        )
    )
    setup = find_setup([tmp_path])
    reg = load_registry(setup)
    assert [k.key for k in reg.tag_hints.keys] == ["project"]
    assert reg.get("helper").definition.tags.keys[0].key == "kind"


@pytest.mark.django_db(transaction=True)
def test_api_tag_endpoints_filtering_hints_and_ownership(client, tagged_bot):
    owner = _login(client, "owner1")
    other = get_user_model().objects.create_user("other1", "other1@example.com", "pw")

    s1 = ConversationSession.objects.create(
        user=owner,
        bot_name="kitchen",
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata={"bot_role": "thread", "title": "Fix bug"},
    )
    s2 = ConversationSession.objects.create(
        user=owner,
        bot_name="kitchen",
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata={"bot_role": "thread", "title": "Ops task"},
    )
    theirs = ConversationSession.objects.create(
        user=other,
        bot_name="kitchen",
        engine_type="claude",
        transport_type="api",
        status="active",
        metadata={"bot_role": "thread", "title": "Not yours"},
    )

    # Bot detail and bot tags endpoint expose hints.
    detail = client.get("/api/bots/kitchen")
    assert detail.status_code == 200
    assert detail.json()["tags"]["strict"] is False
    assert [k["key"] for k in detail.json()["tags"]["keys"]] == ["kind", "urgent"]
    hints = client.get("/api/bots/kitchen/tags")
    assert hints.status_code == 200
    assert hints.json()["keys"][0]["values"][0]["value"] == "fix"

    # PATCH adds ad-hoc and hinted tags as user; returns tags + entries.
    res = client.patch(
        f"/api/sessions/{s1.id}/tags",
        json.dumps({"add": ["project:storytime", "kind:fix", "custom:freeform"]}),
        content_type="application/json",
    )
    assert res.status_code == 200
    body = res.json()
    assert body["tags"] == ["custom:freeform", "kind:fix", "project:storytime"]
    assert all(entry["source"] == "user" for entry in body["entries"])

    # PATCH remove + exclusive add.
    res = client.patch(
        f"/api/sessions/{s1.id}/tags",
        json.dumps({"add": ["kind:feature"], "remove": ["custom:freeform"]}),
        content_type="application/json",
    )
    assert res.status_code == 200
    assert res.json()["tags"] == ["kind:feature", "project:storytime"]

    # POST replaces active tags cleanly (even overriding derived/agent tags).
    set_tags(s2, add=["kind:ops", "project:pds"], source="derived", actor="orca")
    res = client.post(
        f"/api/sessions/{s2.id}/tags",
        json.dumps({"tags": ["kind:ops", "urgent"]}),
        content_type="application/json",
    )
    assert res.status_code == 200
    assert res.json()["tags"] == ["kind:ops", "urgent"]
    assert ThreadTag.objects.filter(session=s2, key="project", removed_at__isnull=False).exists()

    # SessionOut includes tags in GET /sessions and GET /sessions/{id}.
    listed = client.get("/api/sessions?tag=project:storytime")
    assert listed.status_code == 200
    assert [row["id"] for row in listed.json()] == [str(s1.id)]
    assert listed.json()[0]["tags"] == ["kind:feature", "project:storytime"]

    # Repeated tag params are ANDed; comma is OR; negation works.
    or_res = client.get("/api/sessions?tag=kind:feature,kind:ops")
    assert {row["id"] for row in or_res.json()} == {str(s1.id), str(s2.id)}
    and_res = client.get("/api/sessions?tag=kind:*&tag=-kind:ops")
    assert [row["id"] for row in and_res.json()] == [str(s1.id)]

    # SessionDetailOut carries tags on session.
    one = client.get(f"/api/sessions/{s1.id}")
    assert one.status_code == 200
    assert one.json()["session"]["tags"] == ["kind:feature", "project:storytime"]

    # Validation errors return 400.
    assert client.get("/api/sessions?tag=bad:").status_code == 400
    assert (
        client.patch(
            f"/api/sessions/{s1.id}/tags",
            json.dumps({"add": ["BadKey:val"]}),
            content_type="application/json",
        ).status_code
        == 400
    )

    # Non-owner cannot view or mutate tags (404).
    assert (
        client.post(
            f"/api/sessions/{theirs.id}/tags",
            json.dumps({"tags": ["kind:fix"]}),
            content_type="application/json",
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/sessions/{theirs.id}/tags",
            json.dumps({"add": ["kind:fix"]}),
            content_type="application/json",
        ).status_code
        == 404
    )
