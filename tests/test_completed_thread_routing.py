"""Explicit completion, typed routing and the lifecycle row-lock contract."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.utils import timezone

from django_ergo.bots import archival
from django_ergo.bots import messaging
from django_ergo.bots import orchestrator
from django_ergo.bots import workers
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import ThreadMessage
from django_ergo.conversation.models import Worker
from tests.test_bots import _tool_results
from tests.test_bots import make_bot
from tests.test_bots import say
from tests.test_conversation_structured import claude_tool

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def routing(tmp_path, monkeypatch):
    queued = []
    monkeypatch.setattr(
        messaging, "dispatch", lambda mid, registry=None: queued.append(mid)
    )
    user = get_user_model().objects.create(username="routing-owner")
    bot, engine = make_bot(tmp_path, say("Done"))
    root = async_to_sync(bot.root_session)(user)
    thread = async_to_sync(bot.create_session)(
        user, parent=root, title="Finished outcome"
    )
    ctx = ToolContext(bot=bot, session=root, user=user)
    orchestrator.resolve(ctx, str(thread.pk), summary="Delivered")
    thread.refresh_from_db()
    return ctx, thread, engine, queued


def test_resolved_requests_need_intent_and_followup_keeps_destination(routing):
    ctx, thread, _, queued = routing
    with pytest.raises(ValueError, match="explicitly resolved"):
        orchestrator.ergo_thread_send(
            ctx, "Fix the delivered result", thread=str(thread.pk)
        )
    assert not ThreadMessage.objects.exists()
    assert queued == []
    result = orchestrator.ergo_thread_send(
        ctx,
        "Correct the total in the delivered result",
        thread=str(thread.pk),
        intent="followup",
    )
    thread.refresh_from_db()
    assert result["thread_id"] == str(thread.pk)
    assert thread.status == "active"
    assert "resolved_at" not in thread.metadata
    assert ThreadMessage.objects.get().metadata["lifecycle_intent"] == "followup"


def test_new_work_owns_top_level_destination_and_replays_once(routing):
    ctx, thread, _, queued = routing
    args = {
        "message": "Build a separate deliverable",
        "thread": str(thread.pk),
        "intent": "new_work",
        "request_key": "request-1",
    }
    result = orchestrator.ergo_thread_send(ctx, **args)
    replay = orchestrator.ergo_thread_send(ctx, **args)
    assert replay["replayed"]
    assert result["thread_id"] == replay["thread_id"]
    assert result["message_id"] == replay["message_id"]
    fresh = ConversationSession.objects.get(pk=result["thread_id"])
    assert fresh.parent_id is None
    assert fresh.metadata["started_by"] == str(fresh.pk)
    assert fresh.metadata["prior_thread"] == str(thread.pk)
    assert "owned top-level task" in orchestrator.chat_identity(fresh, ctx.bot)
    assert str(thread.pk) in orchestrator.chat_identity(fresh, ctx.bot)
    assert ThreadMessage.objects.get().metadata["report"] is True
    assert len(queued) == 1
    thread.refresh_from_db()
    assert archival.explicitly_resolved(thread)
    with pytest.raises(ValueError, match="different request"):
        orchestrator.ergo_thread_send(ctx, **{**args, "message": "Different work"})
    assert ThreadMessage.objects.count() == 1


@pytest.mark.parametrize(
    "metadata",
    [
        {"report": True},
        {"notification": True, "report": True},
        {"reply_mode": "record"},
    ],
)
def test_late_reports_and_records_preserve_completion(routing, metadata):
    ctx, thread, _, queued = routing
    sent = messaging.send(
        ctx.session, thread, "Delayed acknowledgement", metadata=metadata
    )
    thread.refresh_from_db()
    assert archival.explicitly_resolved(thread)
    assert sent.status == "answered"
    assert sent.metadata["reply_mode"] == "record"
    assert thread.messages.get().content_blocks.get().text == "Delayed acknowledgement"
    assert queued == []


def test_delayed_reply_and_stale_worker_event_are_records(routing):
    ctx, thread, _, queued = routing
    request = ThreadMessage.objects.create(
        sender_session=thread,
        recipient_session=ctx.session,
        text="Previous request",
        status="answered",
    )
    answer = messaging.send(ctx.session, thread, "Old answer", in_reply_to=request)
    stale_worker = Worker.objects.create(
        session=thread,
        status="completed",
        completed_at=timezone.now() - timedelta(days=1),
    )
    event = messaging.send_event(
        thread,
        "Delayed worker result",
        source=f"worker:{stale_worker.pk}",
        source_label="Worker",
        metadata={"worker": str(stale_worker.pk), "worker_finished": True},
    )
    assert answer.status == event.status == "answered"
    thread.refresh_from_db()
    assert archival.explicitly_resolved(thread)
    assert queued == []


@pytest.mark.parametrize("status", ["running", "completed"])
def test_verified_actionable_worker_events_are_delivered(routing, status):
    _, thread, _, queued = routing
    worker = Worker.objects.create(
        session=thread,
        status=status,
        completed_at=timezone.now() if status == "completed" else None,
    )
    sent = messaging.send_event(
        thread,
        "Action required",
        source=f"worker:{worker.pk}",
        source_label="Worker",
        metadata={"worker": str(worker.pk), "worker_finished": True},
    )
    thread.refresh_from_db()
    assert thread.status == "active"
    assert sent.status == "queued"
    assert queued == [str(sent.pk)]


def test_active_worker_events_still_run_a_turn(routing):
    ctx, thread, engine, queued = routing
    archival.reopen(thread)
    sent = messaging.send_event(
        thread,
        "Worker asks for a decision",
        source="worker:test",
        source_label="Worker",
    )
    assert sent.status == "queued"
    messaging.deliver(queued.pop())
    sent.refresh_from_db()
    assert sent.status == "answered"
    assert len(engine._client.calls) == 1


@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"resolved_by": "legacy owner"},
        {"archived_reason": "idle"},
        {"archived_reason": "archived by the user"},
    ],
)
def test_legacy_completion_and_direct_user_replies(routing, metadata):
    ctx, thread, _, _ = routing
    thread.metadata = {"bot_role": "thread", **metadata}
    thread.save(update_fields=["metadata"])
    if (
        metadata.get("resolved_by")
        or metadata.get("archived_reason") == "archived by the user"
    ):
        with pytest.raises(ValueError, match="explicitly resolved"):
            messaging.send(ctx.session, thread, "Untyped request")
    else:
        sent = messaging.send(ctx.session, thread, "Idle archive resumes")
        assert messaging._claim_next(thread.pk).pk == sent.pk
        ThreadMessage.objects.filter(pk=sent.pk).update(status="answered")
    # The direct user route is intentionally allowed even with explicit closure.
    thread.status = "completed"
    thread.metadata["resolved_by"] = "legacy owner"
    thread.save(update_fields=["status", "metadata"])
    messaging.send(None, thread, "User correction")
    thread.refresh_from_db()
    assert thread.status == "active"


@pytest.mark.parametrize("tool", ["ergo_thread_forward", "ergo_thread_send"])
def test_forward_new_work_preserves_authenticated_words_origin_files_and_approval(
    routing,
    tool,
):
    import json

    from django_ergo.conversation.attachments import Attachment
    from django_ergo.conversation.identity import django_user_identity

    ctx, thread, engine, queued = routing
    params = {
        "thread": str(thread.pk),
        "intent": "new_work",
        "request_key": "forward-1",
    }
    if tool == "ergo_thread_send":
        params["message"] = "Create a separate report"
    engine._client.responses = [
        claude_tool(tool, params),
        claude_tool(tool, params),
        say("Sent there"),
    ]
    words = "Yes, go ahead with the separate report; do not approve any tool calls automatically."
    async_to_sync(ctx.bot.ask)(
        ctx.session,
        words,
        attachments=[Attachment("text/plain", data=b"source", filename="source.txt")],
    )
    first, replay = [json.loads(row["content"]) for row in _tool_results(engine)[-2:]]
    assert first["message_id"] == replay["message_id"]
    sent = ThreadMessage.objects.get()
    assert sent.text == words
    assert sent.metadata["message_author"] == django_user_identity(ctx.user)
    original = ctx.session.messages.get(sequence=0)
    assert sent.metadata["message_provenance"]["origin"]["message_id"] == str(
        original.pk
    )
    assert sent.metadata["attachments"][0]["filename"] == "source.txt"
    assert len(queued) == 1
    assert ToolContext().approval_decision is None
    fresh = sent.recipient_session
    engine._client.responses = [claude_tool("add_to_list", {"item": "report"})]
    messaging.deliver(queued.pop())
    sent.refresh_from_db()
    assert (
        sent.status == "waiting"
    )  # Forwarded approval words do not bypass tool approval.
    assert fresh.structured_calls.get().status == "awaiting_approval"
    assert fresh.messages.get(sequence=0).author == original.author
    assert fresh.messages.get(sequence=0).content_blocks.get().text == words


@pytest.mark.parametrize("denial", ["creation", "privacy", "files", "depth", "target"])
def test_denied_new_work_has_no_committed_destination_or_dispatch(
    routing, monkeypatch, denial
):
    from django_ergo.conversation.inference_policy import PolicyError

    ctx, thread, _, queued = routing
    kwargs = {}
    if denial == "creation":
        monkeypatch.setattr(ctx.bot.definition, "allow_create_sessions", False)
    elif denial == "privacy":

        def refuse(*args, **kwargs):
            msg = "denied fixture privacy route"
            raise PolicyError(msg)

        monkeypatch.setattr(messaging, "_check_privacy", refuse)
    elif denial == "files":
        kwargs["attachments"] = ["missing-file"]
    elif denial == "depth":
        monkeypatch.setattr(messaging, "MAX_DEPTH", 0)
    else:
        kwargs["bot"] = "not-permitted"
    before = ConversationSession.objects.count()
    with pytest.raises((ValueError, PolicyError), match="."):
        orchestrator.ergo_thread_send(
            ctx,
            "A new deliverable",
            thread=str(thread.pk),
            intent="new_work",
            request_key="denied",
            **kwargs,
        )
    assert ConversationSession.objects.count() == before
    assert not ThreadMessage.objects.exists()
    assert queued == []


def _connection_call(fn):
    close_old_connections()
    try:
        return fn()
    finally:
        close_old_connections()


@pytest.mark.parametrize("claim", [False, True])
def test_resolve_serializes_with_enqueue_and_claim(routing, monkeypatch, claim):
    ctx, thread, _, _ = routing
    archival.reopen(thread)
    entered, release, resolving = Event(), Event(), Event()
    if claim:
        messaging.send(ctx.session, thread, "Still actionable")
        original = messaging._record_handoff

        def pause(stage, *args, **kwargs):
            if stage == "delivered":
                entered.set()
                assert release.wait(10)
            return original(stage, *args, **kwargs)

        monkeypatch.setattr(messaging, "_record_handoff", pause)

        def action():
            return messaging._claim_next(thread.pk)
    else:
        original = messaging.completion_delivery

        def pause(*args, **kwargs):
            entered.set()
            assert release.wait(10)
            return original(*args, **kwargs)

        monkeypatch.setattr(messaging, "completion_delivery", pause)

        def action():
            return messaging.send(ctx.session, thread, "Still actionable")

    def resolve():
        resolving.set()
        return orchestrator.resolve(ctx, str(thread.pk))

    with ThreadPoolExecutor(max_workers=2) as pool:
        delivery = pool.submit(_connection_call, action)
        try:
            assert entered.wait(10)
            resolution = pool.submit(_connection_call, resolve)
            assert resolving.wait(10)
            assert not resolution.done()
        finally:
            release.set()
        delivery.result(10)
        with pytest.raises(ValueError, match="isn't finished|pending messages"):
            resolution.result(10)
    thread.refresh_from_db()
    assert thread.status == "active"


def test_concurrent_new_work_retry_creates_one_destination(routing):
    ctx, thread, _, queued = routing

    def send():
        return orchestrator.ergo_thread_send(
            ctx,
            "Distinct work",
            thread=str(thread.pk),
            intent="new_work",
            request_key="concurrent",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_connection_call, send) for _ in range(2)]
        results = [f.result(20) for f in futures]
    assert results[0]["thread_id"] == results[1]["thread_id"]
    assert results[0]["message_id"] == results[1]["message_id"]
    assert ThreadMessage.objects.count() == 1
    assert len(queued) == 1


def test_worker_finish_and_notification_have_no_resolve_gap(routing, monkeypatch):
    ctx, thread, _, _ = routing
    archival.reopen(thread)
    worker = Worker.objects.create(
        session=thread, bot_name=ctx.bot.name, status="running", notify=True
    )
    entered, release = Event(), Event()

    def pause(worker):
        entered.set()
        assert release.wait(10)

    monkeypatch.setattr(workers, "_notify", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        finishing = pool.submit(
            _connection_call, lambda: workers._finish(worker, "completed", "Result", "")
        )
        try:
            assert entered.wait(10)
            resolution = pool.submit(
                _connection_call, lambda: orchestrator.resolve(ctx, str(thread.pk))
            )
            assert not resolution.done()
        finally:
            release.set()
        finishing.result(10)
        with pytest.raises(ValueError, match="isn't finished|pending messages"):
            resolution.result(10)
    assert ThreadMessage.objects.get().status == "queued"
    thread.refresh_from_db()
    assert thread.status == "active"


def test_queued_stale_legacy_delivery_cannot_reopen_and_dispatch_replay_is_noop(
    routing,
):
    ctx, thread, engine, _ = routing
    stale = ThreadMessage.objects.create(
        sender_session=ctx.session,
        recipient_session=thread,
        text="Old acknowledgement",
        metadata={"report": True},
    )
    messaging.deliver(str(stale.pk))
    messaging.deliver(str(stale.pk))
    stale.refresh_from_db()
    thread.refresh_from_db()
    assert stale.status == "answered"
    assert thread.messages.count() == 1
    assert archival.explicitly_resolved(thread)
    assert engine._client.calls == []
    untyped = ThreadMessage.objects.create(
        sender_session=ctx.session, recipient_session=thread, text="Old queued request"
    )
    messaging.deliver(str(untyped.pk))
    untyped.refresh_from_db()
    assert untyped.status == "failed"
    assert "intent=new_work" in untyped.error
    assert engine._client.calls == []


def test_new_work_worker_result_answers_at_new_owner(routing):
    ctx, thread, engine, queued = routing
    result = orchestrator.ergo_thread_send(
        ctx,
        "Separate outcome",
        thread=str(thread.pk),
        intent="new_work",
        request_key="owner-test",
    )
    fresh = ConversationSession.objects.get(pk=result["thread_id"])
    messaging.deliver(queued.pop())
    engine._client.responses = [say("Here is the worker result")]
    messaging.send_event(
        fresh,
        "Worker finished",
        source="worker:fixture",
        source_label="Worker",
        metadata={"worker_finished": True, "worker_title": "Build"},
    )
    messaging.deliver(queued.pop())
    assert queued == []
    assert not ctx.session.thread_messages.exists()
    assert not thread.thread_messages.exists()
    assert fresh.structured_calls.count() == 2
    thread.refresh_from_db()
    assert archival.explicitly_resolved(thread)


def test_private_export_and_starter_only_access_cannot_create_new_work(
    routing, tmp_path, monkeypatch
):
    from django_ergo.bots.registry import BotRegistry
    from tests.test_bots import KITCHEN_YAML

    ctx, _, _, queued = routing
    other, _ = make_bot(
        tmp_path,
        say("Other"),
        name="sysadmin",
        yaml_text=KITCHEN_YAML.replace("name: kitchen", "name: sysadmin"),
    )
    registry = BotRegistry()
    registry.add(ctx.bot)
    registry.add(other)
    target = async_to_sync(other.create_session)(ctx.user)
    before = ConversationSession.objects.count()
    monkeypatch.setattr(ctx.bot.definition, "private", True)
    with pytest.raises(ValueError, match="Private outward"):
        orchestrator.ergo_thread_send(
            ctx,
            "Separate work",
            bot=other.name,
            thread=str(target.pk),
            intent="new_work",
            request_key="export-denied",
        )
    assert ConversationSession.objects.count() == before
    monkeypatch.setattr(ctx.bot.definition, "private", False)
    monkeypatch.setattr(ctx.bot.definition, "call_bots", [])
    sender = async_to_sync(ctx.bot.create_session)(
        ctx.user, metadata={"started_by": str(target.pk), "started_by_bot": other.name}
    )
    ctx.session = sender
    assert orchestrator._target(ctx, other.name, str(target.pk)) is other
    before = ConversationSession.objects.count()
    with pytest.raises(ValueError, match="may not message"):
        orchestrator.ergo_thread_send(
            ctx,
            "Separate work",
            bot=other.name,
            thread=str(target.pk),
            intent="new_work",
            request_key="starter-denied",
        )
    assert ConversationSession.objects.count() == before
    assert not ThreadMessage.objects.exists()
    assert queued == []


def test_opposite_direction_deliveries_do_not_deadlock_foreign_keys(
    routing, monkeypatch
):
    from threading import Barrier

    ctx, thread, _, _ = routing
    archival.reopen(thread)
    both_locked = Barrier(2)
    original = messaging.lock_delivery_sessions

    def synchronized(*args, **kwargs):
        both_locked.wait(10)
        return original(*args, **kwargs)

    monkeypatch.setattr(messaging, "lock_delivery_sessions", synchronized)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(
            _connection_call, lambda: messaging.send(ctx.session, thread, "One request")
        )
        second = pool.submit(
            _connection_call,
            lambda: messaging.send(thread, ctx.session, "Another request"),
        )
        first.result(15)
        second.result(15)
    assert ThreadMessage.objects.count() == 2


def test_user_resolution_refuses_pending_work_under_lifecycle_lock(routing):
    ctx, thread, _, _ = routing
    archival.reopen(thread)
    messaging.send(ctx.session, thread, "Pending request")
    with pytest.raises(ValueError, match="pending work"):
        archival.archive(thread, resolved_by="user", check_pending=True)
    thread.refresh_from_db()
    assert thread.status == "active"


def test_user_resolution_refuses_an_outgoing_request_without_report_metadata(routing):
    ctx, thread, _, _ = routing
    archival.reopen(thread)
    messaging.send(thread, ctx.session, "Need an answer before finishing")
    with pytest.raises(ValueError, match="pending work"):
        archival.archive(thread, resolved_by="user", check_pending=True)
    thread.refresh_from_db()
    assert thread.status == "active"
