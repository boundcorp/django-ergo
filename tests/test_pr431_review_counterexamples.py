"""Reviewer counterexamples for the completed-thread lifecycle."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from django_ergo.bots import archival
from django_ergo.bots import messaging
from django_ergo.bots import orchestrator
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.identity import thread_message_identity
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import Worker
from tests import test_completed_thread_routing as routing_fixtures
from tests.test_bots import say
from tests.test_completed_thread_routing import _connection_call
from tests.test_conversation_structured import claude_tool

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def routing(tmp_path, monkeypatch):
    return routing_fixtures.routing.__wrapped__(tmp_path, monkeypatch)


def test_legacy_stale_worker_event_does_not_reopen(routing):
    ctx, thread, engine, _ = routing
    stale_worker = Worker.objects.create(
        session=thread,
        status="completed",
        completed_at=timezone.now() - timedelta(days=1),
    )
    stale = ThreadMessage.objects.create(
        recipient_session=thread,
        text="Old worker acknowledgement",
        metadata={"worker": str(stale_worker.pk), "worker_finished": True},
    )
    assert thread_message_identity(stale)[1]["kind"] == "event"
    messaging.deliver(str(stale.pk))
    thread.refresh_from_db()
    assert archival.explicitly_resolved(thread)
    assert not engine._client.calls


@pytest.mark.parametrize("via_tool", [False, True])
@pytest.mark.parametrize("resolve_first", [False, True])
def test_outgoing_enqueue_cannot_race_successful_resolution(
    routing, monkeypatch, via_tool, resolve_first
):
    ctx, thread, _, _ = routing
    archival.reopen(thread)
    entered, release, contender = Event(), Event(), Event()
    original_archive = archival.archive
    original_delivery = messaging.completion_delivery
    original_lock = messaging.lock_delivery_sessions

    def pause_archive(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original_archive(*args, **kwargs)

    def pause_delivery(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return original_delivery(*args, **kwargs)

    def lock(*args, **kwargs):
        if resolve_first:
            contender.set()
        return original_lock(*args, **kwargs)

    def send():
        if via_tool:
            return orchestrator.ergo_thread_send(
                ToolContext(bot=ctx.bot, session=thread, user=ctx.user),
                "Need an answer before finishing",
                thread=str(ctx.session.pk),
                ask=True,
            )
        return messaging.send(thread, ctx.session, "Need an answer before finishing")

    def resolve():
        if not resolve_first:
            contender.set()
        return orchestrator.resolve(ctx, str(thread.pk))

    monkeypatch.setattr(messaging, "lock_delivery_sessions", lock)
    monkeypatch.setattr(
        archival, "archive", pause_archive if resolve_first else original_archive
    )
    monkeypatch.setattr(
        messaging,
        "completion_delivery",
        original_delivery if resolve_first else pause_delivery,
    )
    # The original reproducer sent synchronously while archive was paused. A
    # serialized sender now needs a second connection so the test can release
    # resolution instead of timing out its held lock.
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_connection_call, resolve if resolve_first else send)
        try:
            assert entered.wait(10)
            second = pool.submit(_connection_call, send if resolve_first else resolve)
            assert contender.wait(10)
            assert not second.done()
        finally:
            release.set()
        first.result(10)
        with pytest.raises(
            ValueError,
            match="sender is explicitly resolved"
            if resolve_first
            else "waiting on a reply",
        ):
            second.result(10)
    thread.refresh_from_db()
    assert archival.explicitly_resolved(thread) == resolve_first
    assert ThreadMessage.objects.count() == (0 if resolve_first else 1)


def test_new_work_send_preserves_current_authenticated_request(routing):
    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.identity import django_user_identity

    ctx, thread, engine, _ = routing
    words = "Create a separate report. Approved scope is only the attached fixture; do not contact anyone."
    engine._client.responses = [
        claude_tool(
            "ergo_thread_send",
            {
                "message": "Create a separate report",
                "thread": str(thread.pk),
                "intent": "new_work",
                "request_key": "review-authenticated",
            },
        ),
        say("Routed"),
    ]
    async_to_sync(ctx.bot.ask)(
        ctx.session,
        words,
        attachments=[Attachment("text/plain", data=b"source", filename="source.txt")],
    )
    sent = ThreadMessage.objects.get()
    assert sent.text == words
    assert sent.metadata["message_author"] == django_user_identity(ctx.user)
    assert sent.metadata["attachments"][0]["filename"] == "source.txt"


@pytest.mark.parametrize("metadata", [{"report": True}, {"reply_mode": "record"}])
def test_opposite_stale_reports_do_not_deadlock(routing, monkeypatch, metadata):
    from threading import Barrier

    ctx, first, _, _ = routing
    second = async_to_sync(ctx.bot.create_session)(
        ctx.user, title="Other finished task"
    )
    orchestrator.resolve(ctx, str(second.pk))
    both_locked = Barrier(2)
    original = messaging.completion_delivery

    def synchronized(*args, **kwargs):
        both_locked.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(messaging, "completion_delivery", synchronized)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(
            _connection_call,
            lambda: messaging.send(first, second, "Old report one", metadata=metadata),
        )
        two = pool.submit(
            _connection_call,
            lambda: messaging.send(second, first, "Old report two", metadata=metadata),
        )
        one.result(15)
        two.result(15)
    assert ThreadMessage.objects.count() == 2
    assert set(ThreadMessage.objects.values_list("status", flat=True)) == {"answered"}
    first.refresh_from_db()
    second.refresh_from_db()
    assert archival.explicitly_resolved(first) and archival.explicitly_resolved(second)
    assert first.messages.count() == second.messages.count() == 1


@pytest.mark.parametrize(
    "metadata", [{"schedule": "daily"}, {"pull_request": "https://example.com/pr/1"}]
)
def test_legacy_schedule_and_pr_events_do_not_reopen(routing, metadata):
    _, thread, engine, _ = routing
    stale = ThreadMessage.objects.create(
        recipient_session=thread, text="Old event", metadata=metadata
    )
    messaging.deliver(str(stale.pk))
    messaging.deliver(str(stale.pk))
    thread.refresh_from_db()
    stale.refresh_from_db()
    assert archival.explicitly_resolved(thread)
    assert stale.status == "answered"
    assert thread.messages.get().author["kind"] == "system"
    assert thread.messages.get().provenance["kind"] == "event"
    assert not engine._client.calls


def test_opposite_tool_requests_lock_both_ends_in_order(routing, monkeypatch):
    from threading import Barrier
    from threading import local

    ctx, thread, _, _ = routing
    archival.reopen(thread)
    starting = Barrier(2)
    seen = local()
    original = messaging.lock_delivery_sessions

    def synchronized(*args, **kwargs):
        # _send and durable enqueue both take the same locks in one transaction.
        if not getattr(seen, "started", False):
            seen.started = True
            starting.wait(10)
        return original(*args, **kwargs)

    def send(sender, recipient):
        return orchestrator.ergo_thread_send(
            ToolContext(bot=ctx.bot, session=sender, user=ctx.user),
            "An actionable request",
            thread=str(recipient.pk),
            ask=True,
        )

    monkeypatch.setattr(messaging, "lock_delivery_sessions", synchronized)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(_connection_call, lambda: send(ctx.session, thread))
        two = pool.submit(_connection_call, lambda: send(thread, ctx.session))
        one.result(15)
        two.result(15)
    assert ThreadMessage.objects.count() == 2
    assert set(ThreadMessage.objects.values_list("status", flat=True)) == {"queued"}
