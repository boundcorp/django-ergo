"""Thread tag vocabulary, the one writer, and the library filter."""

from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model

from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.definition import BotDefinitionError
from django_ergo.bots.tags import TagError
from django_ergo.bots.tags import apply_overlay
from django_ergo.bots.tags import canonical
from django_ergo.bots.tags import default_vocabulary
from django_ergo.bots.tags import display_form
from django_ergo.bots.tags import filter_sessions
from django_ergo.bots.tags import load_tags
from django_ergo.bots.tags import parse_bot_tags
from django_ergo.bots.tags import parse_tags_yaml
from django_ergo.bots.tags import set_tags
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import ThreadTag

FILE = """
families:
  kind:
    exclusive: true
    display: bare
    decider: thread-kind
    values:
      fix: Repair
      feature: Build
  project:
    exclusive: true
    values_from: projects
projects:
  - slug: 321-meditate
    aliases: [meditate]
    repos: [boundcorp/321-meditate]
    tier: revenue
  - slug: storytime
    name: Storytime studio
"""


def test_defaults_drop_paused_and_keep_project_exclusive():
    vocab = default_vocabulary()
    priority = vocab.family("priority")
    project = vocab.family("project")
    assert priority is not None and project is not None
    assert "paused" not in dict(priority.values)
    assert priority.set_by == ("user", "agent")
    assert project.exclusive is True
    assert vocab.family("kind").display == "bare"


def test_tags_yaml_rejects_unknown_keys_and_mixed_value_sources():
    with pytest.raises(TagError, match="Unknown"):
        parse_tags_yaml("families: {}\nextra: 1\n")
    with pytest.raises(TagError, match="both values and values_from"):
        parse_tags_yaml(
            "families:\n  project:\n    values: [a]\n    values_from: projects\n"
        )


def test_project_aliases_are_unique_and_normalize():
    vocab = parse_tags_yaml(FILE)
    assert canonical("project:meditate", vocab) == "project:321-meditate"
    assert canonical("fix", vocab) == "kind:fix"
    assert display_form("kind:fix", vocab) == "fix"
    with pytest.raises(TagError, match="already used"):
        parse_tags_yaml("projects:\n  - {slug: a, aliases: [b]}\n  - {slug: b}\n")


def test_bot_overlay_extends_excludes_and_rejects_a_repeat(tmp_path):
    (tmp_path / "tags.yaml").write_text(FILE)
    base = load_tags([tmp_path])
    overlay = parse_bot_tags(
        {
            "exclude": ["project"],
            "extend": {"kind": {"values": {"question": "Quick ask"}}},
            "families": {"ficsit": {"values": ["blueprint"], "open": True}},
        }
    )
    seen = apply_overlay(base, overlay)
    assert seen.family("project") is None
    assert "question" in dict(seen.family("kind").values)
    assert seen.family("ficsit").open is True
    with pytest.raises(TagError, match="already exists"):
        apply_overlay(base, parse_bot_tags({"families": {"kind": {"values": ["x"]}}}))
    with pytest.raises(BotDefinitionError, match="Unknown tags keys"):
        BotDefinition.from_dict({"name": "kitchen", "tags": {"nope": 1}})


def test_missing_tags_file_is_the_defaults(tmp_path):
    assert load_tags([tmp_path]).family("kind") is not None
    assert load_tags([tmp_path]).source == "DEFAULT_TAGS"


@pytest.fixture
def session(db):
    user = get_user_model().objects.create_user(username="tag-lee")
    return ConversationSession.objects.create(
        user=user,
        engine_type="claude",
        transport_type="api",
        status="active",
    )


@pytest.fixture
def vocab():
    return parse_tags_yaml(FILE)


def test_set_tags_keeps_history_precedence_and_updated_at(session, vocab):
    before = session.updated_at
    set_tags(
        session,
        add=["fix", "project:meditate"],
        source="user",
        actor="lee",
        vocabulary=vocab,
    )
    session.refresh_from_db()
    assert session.tags == ["kind:fix", "project:321-meditate"]
    assert session.updated_at == before
    with pytest.raises(TagError, match="cannot replace"):
        set_tags(session, add=["feature"], source="decider", vocabulary=vocab)
    with pytest.raises(TagError, match="cannot replace"):
        set_tags(session, add=["feature"], source="agent", vocabulary=vocab)
    set_tags(session, add=["feature"], source="user", actor="lee", vocabulary=vocab)
    session.refresh_from_db()
    assert session.tags == ["kind:feature", "project:321-meditate"]
    removed = ThreadTag.objects.get(session=session, value="fix")
    assert removed.removed_at is not None
    assert removed.removed_by == "lee"
    live = ThreadTag.objects.get(
        session=session, value="feature", removed_at__isnull=True
    )
    assert live.source == "user"
    with pytest.raises(TagError, match="cannot remove"):
        set_tags(session, remove=["kind:feature"], source="agent", vocabulary=vocab)
    with pytest.raises(TagError, match="cannot be set by decider"):
        set_tags(
            session,
            add=["priority:high"],
            source="decider",
            vocabulary=default_vocabulary(),
        )


def test_user_can_open_a_family_and_accept_upgrades_source(session, vocab):
    overlay = apply_overlay(
        vocab,
        parse_bot_tags(
            {"families": {"ficsit": {"values": ["blueprint"], "open": True}}}
        ),
    )
    set_tags(session, add=["ficsit:widget"], source="user", vocabulary=overlay)
    with pytest.raises(TagError, match="Unknown"):
        set_tags(session, add=["ficsit:other"], source="agent", vocabulary=overlay)
    set_tags(
        session, add=["kind:fix"], source="decider", vocabulary=vocab, confidence=0.4
    )
    set_tags(session, add=["kind:fix"], source="user", actor="lee", vocabulary=vocab)
    row = ThreadTag.objects.get(
        session=session, family="kind", value="fix", removed_at__isnull=True
    )
    assert row.source == "user"
    assert row.confidence is None


def test_filter_ands_ors_and_family_wildcards(session, vocab):
    other = ConversationSession.objects.create(
        user=session.user,
        engine_type="claude",
        transport_type="api",
        status="active",
    )
    set_tags(session, add=["fix", "project:storytime"], source="user", vocabulary=vocab)
    set_tags(other, add=["feature"], source="user", vocabulary=vocab)
    qs = ConversationSession.objects.filter(user=session.user)
    both = filter_sessions(qs, ["kind:fix,kind:feature"], vocabulary=vocab)
    assert set(both) == {session, other}
    story = filter_sessions(qs, ["project:storytime", "fix"], vocabulary=vocab)
    assert list(story) == [session]
    assert list(filter_sessions(qs, ["project:*"], vocabulary=vocab)) == [session]
    assert list(filter_sessions(qs, ["-project:*"], vocabulary=vocab)) == [other]
    assert session not in filter_sessions(qs, not_tags=["kind:fix"], vocabulary=vocab)
    set_tags(session, add=["feature"], source="user", vocabulary=vocab)
    session.refresh_from_db()
    assert session.tags == ["kind:feature", "project:storytime"]
