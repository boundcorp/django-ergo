"""Refused thread sends and forwards leave one typed RoutingDenial each."""

import logging
import uuid
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model

from django_ergo.bots import messaging
from django_ergo.bots import orchestrator
from django_ergo.bots import routing_denials
from django_ergo.bots.registry import BotRegistry
from django_ergo.bots.self_health import report
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import RoutingDenial
from django_ergo.conversation.models import RoutingDenialKind
from django_ergo.conversation.models import SessionMessage
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import ThreadMessage
from tests.test_bots import write_bot
from tests.test_conversation_structured import claude_engine

pytestmark = pytest.mark.django_db(transaction=True)

SECRET = "synthetic secret brief 7f3a"


@pytest.fixture
def world(tmp_path, settings):
    settings.DJANGO_ERGO = {
        **getattr(settings, "DJANGO_ERGO", {}),
        "THREAD_MESSAGE_RUNNER": "tests.test_bots.record_message",
    }
    user = get_user_model().objects.create_user(username="routing-user")
    folder = write_bot(
        tmp_path,
        "name: hub\norchestration: true\nself_health: {scope: non_personal}\n"
        "permissions: {call_bots: [worker, locked]}\n",
        name="hub",
    )
    worker_folder = write_bot(
        folder, "name: worker\nthreads: {allow_create: true}\n", name="worker"
    )
    # worker's sub-bot: not hub's, and not in its call_bots.
    write_bot(worker_folder, "name: outsider\n", name="outsider")
    write_bot(
        folder, "name: locked\npermissions: {users: [someone-else]}\n", name="locked"
    )
    write_bot(
        folder,
        "name: personal\nprivate: true\npermissions: {call_bots: [worker]}\n",
        name="personal",
    )
    registry = BotRegistry.discover(folder, engine_factory=claude_engine)
    hub, worker, personal = (registry.get(n) for n in ("hub", "worker", "personal"))
    session = async_to_sync(hub.root_session)(user)
    private = async_to_sync(personal.root_session)(user)
    return SimpleNamespace(
        user=user,
        registry=registry,
        hub=hub,
        worker=worker,
        session=session,
        ctx=ToolContext(bot=hub, session=session, user=user),
        private_ctx=ToolContext(bot=personal, session=private, user=user),
    )


def _at_hop_limit(session):
    """Make ``session``'s running turn answer a message already at MAX_DEPTH."""
    other = ConversationSession.objects.create(
        user=session.user, bot_name="worker", metadata={"bot_role": "root"}
    )
    handling = ThreadMessage.objects.create(
        sender_session=other,
        recipient_session=session,
        text="deep",
        depth=messaging.MAX_DEPTH,
        status="claimed",
    )
    StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        status="in_progress",
        metadata={"thread_message": str(handling.id)},
    )


def _only_denial():
    rows = list(RoutingDenial.objects.all())
    assert len(rows) == 1, rows
    row = rows[0]
    for value in (row.target_bot, row.target_thread, row.source_bot, row.tool_name):
        assert SECRET not in value
    return row


@pytest.mark.parametrize(
    ("kind", "bot", "thread", "match"),
    [
        ("route_denied", "outsider", "main", "may not message 'outsider'"),
        ("target_not_found", "ghost", "main", "may not message 'ghost'"),
        ("permission_denied", "locked", "main", "may not message 'locked'"),
        ("target_not_found", "worker", str(uuid.UUID(int=7)), "No thread"),
        ("route_denied", "", "new", "may not start threads"),
        ("self_target", "", "main", "That is this chat"),
    ],
)
def test_send_denial_records_one_event_and_still_refuses(
    world, kind, bot, thread, match
):
    before = ThreadMessage.objects.count(), ConversationSession.objects.count()
    with pytest.raises(ValueError, match=match):
        orchestrator.ergo_thread_send(world.ctx, SECRET, bot=bot, thread=thread)
    assert (ThreadMessage.objects.count(), ConversationSession.objects.count()) == (
        before
    )
    row = _only_denial()
    assert row.kind == kind
    assert row.tool_name == "ergo_thread_send"
    assert row.source_session_id == world.session.pk
    assert row.source_bot == "hub"
    assert row.target_bot == (bot or "hub")
    assert row.target_thread == thread
    assert row.hop_count is None
    if kind == "self_target":
        assert row.target_session_id == world.session.pk


def test_hop_limit_records_hop_count_and_target(world):
    target = async_to_sync(world.worker.root_session)(world.user)
    _at_hop_limit(world.session)
    with pytest.raises(ValueError, match="Too many hops"):
        orchestrator.ergo_thread_send(world.ctx, SECRET, bot="worker", thread="main")
    row = _only_denial()
    assert row.kind == "delegation_hop_limit"
    assert row.hop_count == messaging.MAX_DEPTH + 1
    assert row.target_session_id == target.pk


def test_hop_limit_on_a_new_thread_keeps_no_rolled_back_target(world):
    _at_hop_limit(world.session)
    sessions = ConversationSession.objects.count()
    with pytest.raises(ValueError, match="Too many hops"):
        orchestrator.ergo_thread_send(world.ctx, SECRET, bot="worker", thread="new")
    assert ConversationSession.objects.count() == sessions
    row = _only_denial()
    assert row.kind == "delegation_hop_limit"
    assert row.target_session_id is None
    assert row.target_thread == "new"


def test_message_up_hop_limit(world):
    thread = async_to_sync(world.hub.create_session)(
        world.user, parent=world.session, title="t"
    )
    _at_hop_limit(thread)
    ctx = ToolContext(bot=world.hub, session=thread, user=world.user)
    with pytest.raises(ValueError, match="Too many hops"):
        orchestrator.ergo_message_up(ctx, SECRET, to="main")
    row = _only_denial()
    assert row.tool_name == "ergo_message_up"
    assert row.kind == "delegation_hop_limit"
    assert (row.target_bot, row.target_thread) == ("hub", "main")
    assert row.target_session_id == world.session.pk


def test_privacy_denial(world):
    with pytest.raises(ValueError, match="require ergo_private_export"):
        orchestrator.ergo_thread_send(
            world.private_ctx, SECRET, bot="worker", thread="main"
        )
    row = _only_denial()
    assert row.kind == "privacy_denied"
    assert row.source_bot == "personal"
    assert row.target_bot == "worker"


def test_forward_denial_records_once(world, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "user_message",
        lambda session: {
            "text": SECRET,
            "author": {"kind": "django_user"},
            "origin": {},
            "attachments": [],
        },
    )
    with pytest.raises(ValueError, match="may not message 'outsider'"):
        orchestrator.ergo_thread_forward(world.ctx, thread="main", bot="outsider")
    row = _only_denial()
    assert row.kind == "route_denied"
    assert row.tool_name == "ergo_thread_forward"


def test_new_work_send_through_forward_records_once(world, monkeypatch):
    monkeypatch.setattr(
        orchestrator,
        "user_message",
        lambda session: {
            "text": SECRET,
            "author": {"kind": "django_user"},
            "origin": {},
            "attachments": [],
        },
    )
    with pytest.raises(ValueError, match="No thread"):
        orchestrator.ergo_thread_send(
            world.ctx,
            SECRET,
            bot="worker",
            thread=str(uuid.UUID(int=9)),
            intent="new_work",
            request_key="k1",
        )
    assert _only_denial().tool_name == "ergo_thread_send"


def test_validation_errors_are_not_routing_denials(world):
    with pytest.raises(ValueError, match="reply_mode must be"):
        orchestrator.ergo_thread_send(
            world.ctx, SECRET, bot="worker", reply_mode="bogus"
        )
    assert not RoutingDenial.objects.exists()


def test_recording_failure_never_breaks_the_refusal(world, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError(SECRET)

    monkeypatch.setattr(RoutingDenial.objects, "create", broken)
    with (
        caplog.at_level(logging.WARNING, logger=routing_denials.__name__),
        pytest.raises(ValueError, match="may not message 'outsider'"),
    ):
        orchestrator.ergo_thread_send(world.ctx, SECRET, bot="outsider")
    assert "Could not record a routing denial (RuntimeError)" in caplog.text
    assert SECRET not in caplog.text


def test_mark_keeps_the_first_kind():
    exc = routing_denials.mark(ValueError("x"), "route_denied")
    assert routing_denials.mark(exc, "privacy_denied") is exc
    assert getattr(exc, routing_denials.ATTRIBUTE)["kind"] == "route_denied"


def _denial(session, kind, at):
    row = RoutingDenial.objects.create(
        kind=kind,
        tool_name="ergo_thread_send",
        source_session=session,
        source_bot=session.bot_name,
    )
    RoutingDenial.objects.filter(pk=row.pk).update(created_at=at)


def test_self_health_counts_denials_by_kind_in_scope_and_window(world):
    end = datetime.now(UTC) + timedelta(seconds=1)
    start = end - timedelta(days=7)
    session = world.session
    SessionMessage.objects.create(session=session, role="user", sequence=1)
    _denial(session, "route_denied", start)
    _denial(session, "route_denied", end - timedelta(seconds=2))
    _denial(session, "delegation_hop_limit", end - timedelta(seconds=2))
    _denial(session, "route_denied", end)  # outside: the end is exclusive
    _denial(session, "route_denied", start - timedelta(seconds=1))
    # Out of scope: a private bot's session and another user's session.
    _denial(world.private_ctx.session, "privacy_denied", end - timedelta(seconds=2))
    stranger = get_user_model().objects.create_user(username="stranger")
    other = async_to_sync(world.hub.root_session)(stranger)
    SessionMessage.objects.create(session=other, role="user", sequence=1)
    _denial(other, "route_denied", end - timedelta(seconds=2))

    result = report(world.ctx, end.isoformat())
    denials = result["routing_denials"]
    assert set(denials["by_kind"]) == set(RoutingDenialKind.values)
    assert denials["by_kind"]["route_denied"] == 2
    assert denials["by_kind"]["delegation_hop_limit"] == 1
    assert denials["by_kind"]["privacy_denied"] == 0
    assert denials["total"] == 3
    assert routing_denials.MIGRATION in denials["basis"]
    # The test database applied the migration just now, inside the window.
    assert denials["recording_since"]
    assert denials["coverage"].startswith("partial")

    explicit = report(world.ctx, end.isoformat(), [str(session.pk)])
    assert explicit["routing_denials"]["total"] == 3


def test_self_health_coverage_unknown_without_migration_record(world, monkeypatch):
    from django_ergo.bots import self_health

    monkeypatch.setattr(self_health, "_recording_since", lambda: None)
    result = report(world.ctx, datetime.now(UTC).isoformat())
    assert result["routing_denials"]["recording_since"] is None
    assert result["routing_denials"]["coverage"].startswith("unknown")


def test_self_health_coverage_complete_after_recording_began(world, monkeypatch):
    from django_ergo.bots import self_health

    end = datetime.now(UTC)
    monkeypatch.setattr(
        self_health, "_recording_since", lambda: end - timedelta(days=30)
    )
    result = report(world.ctx, end.isoformat())
    assert result["routing_denials"]["coverage"].startswith("complete")
