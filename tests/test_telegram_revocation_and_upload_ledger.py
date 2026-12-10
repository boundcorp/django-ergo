"""Closure tests for the PR #453 runtime review at 43e3c2c.

P0: a queued worker (or background task) started for a Telegram actor never
runs a step once that actor's provenance is stale (policy bump, removal,
demotion); it fails with a clear reason that is posted to the origin
room/topic. P1: a media upload is claimed durably before it is sent, so an
uncertain upload (lost response, interrupted process, concurrent duplicate)
is never sent again automatically.

Synthetic only: Telegram's API is faked, no network and no model calls.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from asgiref.sync import async_to_sync
from django.utils import timezone

from django_ergo.bots import background
from django_ergo.bots import workers
from django_ergo.bots.policy_review import STALE_ACTOR_REFUSAL
from django_ergo.bots.policy_review import current_envelope
from django_ergo.bots.tools import FunctionToolkit
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.models import ConversationSession
from django_ergo.conversation.models import StructuredCall
from django_ergo.conversation.models import StructuredCallStatus
from django_ergo.conversation.models import TelegramMediaDelivery
from django_ergo.conversation.models import TelegramNotice
from django_ergo.conversation.models import Worker
from django_ergo.conversation.structured import current_call
from django_ergo.plugins.telegram import TelegramDeliveryUncertainError
from django_ergo.plugins.telegram import TelegramPlugin
from django_ergo.plugins.telegram import TelegramRejectedError
from tests.test_telegram_policy_trust_boundary import GABE_ID
from tests.test_telegram_policy_trust_boundary import LEE_ID
from tests.test_telegram_policy_trust_boundary import QA_CHAT_ID
from tests.test_telegram_policy_trust_boundary import RYAN_ID
from tests.test_telegram_policy_trust_boundary import _bot
from tests.test_telegram_policy_trust_boundary import _msg
from tests.test_telegram_policy_trust_boundary import lee  # noqa: F401

TOPIC = 44


def _topic_env(bot, user_id: str) -> dict:
    """The envelope of a message from ``user_id`` in the QA room's topic 44."""
    tg: TelegramPlugin = bot.plugin("telegram")
    message = {
        **_msg(QA_CHAT_ID, user_id),
        "message_thread_id": TOPIC,
        "is_topic_message": True,
    }
    room = tg.rooms["qa"]
    return {
        "telegram_actor": tg.actor_envelope_for(message, room=room),
        "telegram_reply_target": tg.reply_target_for_message(message, room=room),
    }


class FakeTelegram:
    """Records sendMessage calls (runtime notices) and uploads."""

    def __init__(self):
        self.token = "12345:TEST"
        self.messages: list[dict] = []
        self.uploads: list[dict] = []
        self.upload_behavior = None

    async def call(self, method, **params):
        if method == "sendMessage":
            self.messages.append(params)
            return {"message_id": 7000 + len(self.messages)}
        return {}

    async def upload(self, method, field, filename, media_type, data, **params):
        self.uploads.append({"method": method, "filename": filename, **params})
        if self.upload_behavior is not None:
            return await self.upload_behavior()
        return {"message_id": 9000 + len(self.uploads)}


def _bump_policy(tg: TelegramPlugin) -> None:
    """A policy rollover (new version and text): not a revocation."""
    tg.policy = replace(
        tg.policy,
        version="2026-12-09.9",
        roles={**tg.policy.roles, "writer": tg.policy.roles["writer"] + " Revised."},
        sha256="",
    )


def _revoke(tg: TelegramPlugin, change: str) -> None:
    if change == "role_dropped":
        tg.policy = replace(
            tg.policy,
            roles={k: v for k, v in tg.policy.roles.items() if k != "writer"},
            sha256="",
        )
    elif change == "removed":
        del tg.user_entries[GABE_ID]
    elif change == "demoted":
        tg.user_entries[RYAN_ID] = replace(tg.user_entries[RYAN_ID], role="writer")
    else:  # pragma: no cover
        raise AssertionError(change)


def _start_worker(bot, session, env, function="task:probe", args=None):
    token = current_envelope.set(env)
    try:
        worker = workers.start(bot, session, function, args or {"note": "x"})
    finally:
        current_envelope.reset(token)
    Worker.objects.filter(pk=worker.pk).update(status="queued")
    return worker


# -- P0: workers and tasks revalidate the live actor before every step --------


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["role_dropped", "removed", "demoted"])
def test_worker_never_runs_after_its_actor_is_revoked(tmp_path, lee, change):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    ran = []
    bot.tasks["probe"] = lambda ctx, note="": ran.append(note) or {"note": note}
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    actor = RYAN_ID if change == "demoted" else GABE_ID
    worker = _start_worker(bot, qa, _topic_env(bot, actor))

    _revoke(tg, change)
    status = workers.run(str(worker.pk), registry=bot.registry)

    worker.refresh_from_db()
    assert ran == []  # the task function never executed
    assert status == worker.status == "failed"
    assert STALE_ACTOR_REFUSAL in worker.error
    # A background failure stays out of the partner room (logged, settled).
    assert tg.api.messages == []
    (notice,) = TelegramNotice.objects.all()
    assert notice.notice == "suppressed" and "Stopped before running" in notice.text
    assert notice.notice_target["chat_id"] == QA_CHAT_ID
    # A replayed step is not re-run and not re-announced.
    workers.run(str(worker.pk), registry=bot.registry)
    assert ran == []
    assert tg.api.messages == []
    assert TelegramNotice.objects.count() == 1


@pytest.mark.django_db
def test_worker_is_revalidated_before_every_step(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    steps = []

    def probe(ctx, note=""):
        steps.append(note)
        return workers.Again(seconds=1)

    bot.tasks["probe"] = probe
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    worker = _start_worker(bot, qa, _topic_env(bot, GABE_ID))
    assert workers.run(str(worker.pk), registry=bot.registry) == "running"
    assert steps == ["x"]

    # A policy rollover between steps is not a revocation: the step runs.
    _bump_policy(tg)
    Worker.objects.filter(pk=worker.pk).update(next_poll_at=timezone.now())
    assert workers.run(str(worker.pk), registry=bot.registry) == "running"
    assert steps == ["x", "x"]
    assert tg.api.messages == []

    _revoke(tg, "removed")
    Worker.objects.filter(pk=worker.pk).update(next_poll_at=timezone.now())
    workers.run(str(worker.pk), registry=bot.registry)
    worker.refresh_from_db()
    assert steps == ["x", "x"]  # the third step never ran
    assert worker.status == "failed"
    assert STALE_ACTOR_REFUSAL in worker.error
    assert tg.api.messages == []  # kept out of the room
    assert TelegramNotice.objects.get().notice == "suppressed"


@pytest.mark.django_db
def test_lee_workers_are_unchanged(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    ran = []
    bot.tasks["probe"] = lambda ctx, note="": ran.append(note) or {"note": note}
    prod = ConversationSession.objects.create(user=lee, bot_name=bot.name)
    qa = ConversationSession.objects.create(
        user=lee, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    # Lee in Ergonaut: no envelope, so a policy change does not touch it.
    plain = _start_worker(bot, prod, {}, args={"note": "ergonaut"})
    # Lee on Telegram under the current policy keeps full capability.
    lee_tg = _start_worker(bot, qa, _topic_env(bot, LEE_ID), args={"note": "tg"})
    workers.run(str(lee_tg.pk), registry=bot.registry)
    _revoke(tg, "removed")  # Gabe removed: irrelevant to Lee
    tg.policy = replace(tg.policy, version="2026-12-09.1")
    workers.run(str(plain.pk), registry=bot.registry)
    plain.refresh_from_db()
    lee_tg.refresh_from_db()
    assert ran == ["tg", "ergonaut"]
    assert plain.status == "completed"
    assert lee_tg.status == "completed"
    assert tg.api.messages == []


@pytest.mark.django_db
@pytest.mark.parametrize("change", ["role_dropped", "removed", "demoted"])
def test_background_task_never_runs_after_its_actor_is_revoked(
    tmp_path,
    lee,  # noqa: F811
    change,
):
    from django_ergo.settings import api_settings

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    ran = []
    bot.tasks["probe"] = lambda: ran.append(1) or "ok"
    recorded: dict = {}
    previous = api_settings.BOT_TASK_RUNNER
    api_settings.BOT_TASK_RUNNER = lambda b, n, a, kw: (
        recorded.update(kw) or SimpleNamespace(wait=lambda **_: None)
    )
    actor = RYAN_ID if change == "demoted" else GABE_ID
    token = current_envelope.set(_topic_env(bot, actor))
    try:
        background.BotTasks(bot).start("probe")
    finally:
        current_envelope.reset(token)
        api_settings.BOT_TASK_RUNNER = previous

    _revoke(tg, change)
    with pytest.raises(PermissionError, match="Telegram access"):
        background.execute(bot.name, "probe", [], dict(recorded), registry=bot.registry)
    assert ran == []
    assert tg.api.messages == []  # kept out of the room
    assert TelegramNotice.objects.get().notice_target["chat_id"] == QA_CHAT_ID


@pytest.mark.django_db
def test_background_task_runs_after_a_policy_rollover(tmp_path, lee):  # noqa: F811
    """Same-bot work stamped before a policy bump (the ``bots`` process stamps,
    Celery runs with the reloaded checkout) still runs for an unchanged actor."""
    from django_ergo.settings import api_settings

    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    ran = []
    bot.tasks["probe"] = lambda: ran.append(1) or "ok"
    recorded: dict = {}
    previous = api_settings.BOT_TASK_RUNNER
    api_settings.BOT_TASK_RUNNER = lambda b, n, a, kw: (
        recorded.update(kw) or SimpleNamespace(wait=lambda **_: None)
    )
    token = current_envelope.set(_topic_env(bot, GABE_ID))
    try:
        background.BotTasks(bot).start("probe")
    finally:
        current_envelope.reset(token)
        api_settings.BOT_TASK_RUNNER = previous

    _bump_policy(tg)
    background.execute(bot.name, "probe", [], dict(recorded), registry=bot.registry)
    assert ran == [1]
    assert tg.api.messages == []


@pytest.mark.django_db
def test_refusal_notice_only_goes_to_a_configured_room(tmp_path, lee):  # noqa: F811
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    target = _topic_env(bot, GABE_ID)["telegram_reply_target"]
    assert async_to_sync(tg.notify_reply_target)(target, "hi") is True
    assert not async_to_sync(tg.notify_reply_target)({**target, "room_id": "gone"}, "x")
    assert not async_to_sync(tg.notify_reply_target)({**target, "chat_id": -1}, "x")
    # A private chat must belong to a configured user.
    assert not async_to_sync(tg.notify_reply_target)({"chat_id": 4242}, "x")
    assert len(tg.api.messages) == 1


def test_user_entry_for_is_the_live_role_check(tmp_path):
    """Contract 3.5: the no-turn "is N still role R" check reads live config."""
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    entry = tg.user_entry_for(int(RYAN_ID))
    assert (entry.telegram_id, entry.role, entry.label) == (RYAN_ID, "owner", "Ryan")
    assert tg.user_entry_for(RYAN_ID) == entry
    for bad in (None, True, "", "abc", "0", "-5", "1087968824", "999"):
        assert tg.user_entry_for(bad) is None
    tg.user_entries[RYAN_ID] = replace(entry, role="writer")
    assert tg.user_entry_for(RYAN_ID).role == "writer"
    del tg.user_entries[RYAN_ID]
    assert tg.user_entry_for(RYAN_ID) is None
    assert tg.is_super_admin_role("super_admin") is True
    assert tg.is_super_admin_role("owner") is False


# -- P1: media uploads are claimed durably and never resent when uncertain ----


def _media_setup(tmp_path, lee_user, monkeypatch):
    bot = _bot(tmp_path)
    tg: TelegramPlugin = bot.plugin("telegram")
    tg.api = FakeTelegram()
    monkeypatch.setattr(
        tg,
        "_prepare_media",
        lambda **kw: (b"video", "cut.mp4", "video/mp4", "source-hash", False),
    )
    qa = ConversationSession.objects.create(
        user=lee_user, bot_name=bot.name, metadata={"telegram_room": "qa"}
    )
    env = _topic_env(bot, GABE_ID)
    ctx = ToolContext(bot=bot, session=qa, user=lee_user, turn=env)
    call = StructuredCall.objects.create(
        session=qa,
        user=lee_user,
        kind="chat_reply",
        status=StructuredCallStatus.COMPLETED,
        request="send the cut",
    )
    return bot, tg, qa, ctx, call


def _upload_notes(bot, user) -> list[str]:
    """The owner's main-chat notes about uncertain uploads kept internal."""
    main = async_to_sync(bot.main_session)(user)
    return [
        block.text
        for m in main.messages.filter(role="user")
        for block in m.content_blocks.all()
        if "uncertain upload" in (block.text or "")
    ]


def _deliver(tg, ctx, call, **kw):
    token = current_call.set(call)
    try:
        return async_to_sync(tg.deliver_media)(ctx, file_path="/tmp/cut.mp4", **kw)
    finally:
        current_call.reset(token)


def _ledger(session) -> dict:
    """The conversation's durable upload records, by operation key."""
    return {
        row.operation_key: {
            "state": row.state,
            "message_id": row.message_id,
            "notice": row.notice,
        }
        for row in TelegramMediaDelivery.objects.filter(session=session)
    }


@pytest.mark.django_db
def test_upload_timeout_after_accept_is_uncertain_and_not_resent(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    bot, tg, qa, ctx, call = _media_setup(tmp_path, lee, monkeypatch)

    async def lost_response():
        msg = "response lost after Telegram accepted the bytes"
        raise TimeoutError(msg)

    tg.api.upload_behavior = lost_response
    with pytest.raises(TelegramDeliveryUncertainError, match="may already") as first:
        _deliver(tg, ctx, call)
    assert first.value.state == "uncertain"
    assert first.value.told is False
    assert "group room is not told" in str(first.value)
    assert isinstance(first.value.__cause__, TimeoutError)
    [entry] = _ledger(qa).values()
    assert entry["state"] == "uncertain"
    # A group room is never told (background failures stay internal); its
    # notice is settled under the operation key and the owner noted once.
    assert tg.api.messages == []
    assert TelegramMediaDelivery.objects.get().notice == "suppressed"
    assert len(_upload_notes(bot, lee)) == 1

    # The same operation again (a retry, a resumed turn): no second upload.
    tg.api.upload_behavior = None
    with pytest.raises(TelegramDeliveryUncertainError) as again:
        _deliver(tg, ctx, call)
    assert again.value.operation_key == first.value.operation_key
    assert again.value.told is False
    assert len(tg.api.uploads) == 1
    assert tg.api.messages == []
    assert async_to_sync(tg.sweep_media_deliveries)() == 0
    assert len(_upload_notes(bot, lee)) == 1  # noted once


@pytest.mark.django_db
def test_upload_timeout_in_a_private_chat_tells_it_once(tmp_path, lee, monkeypatch):  # noqa: F811
    """Private chats keep the honest "may already be here" notice."""
    bot, tg, _qa, ctx, call = _media_setup(tmp_path, lee, monkeypatch)

    async def lost_response():
        raise TimeoutError

    tg.api.upload_behavior = lost_response
    dm = {"chat_id": int(LEE_ID)}
    with pytest.raises(TelegramDeliveryUncertainError) as first:
        _deliver(tg, ctx, call, reply_target=dm)
    assert first.value.told is True
    [notice] = tg.api.messages
    assert notice["chat_id"] == int(LEE_ID)
    assert "may already be here" in notice["text"]
    tg.api.upload_behavior = None
    with pytest.raises(TelegramDeliveryUncertainError):
        _deliver(tg, ctx, call, reply_target=dm)
    assert len(tg.api.uploads) == 1
    assert len(tg.api.messages) == 1
    assert _upload_notes(bot, lee) == []


@pytest.mark.django_db
def test_upload_tool_caller_reports_uncertainty_and_does_not_resend(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    _, tg, qa, ctx, call = _media_setup(tmp_path, lee, monkeypatch)
    row = save_session_file(qa, "cut.mp4", b"video", media_type="video/mp4")

    async def lost_response():
        raise TimeoutError

    tg.api.upload_behavior = lost_response
    toolkit = FunctionToolkit(tg._tools(), ctx)
    token = current_call.set(call)
    try:
        for _ in range(2):
            with pytest.raises(TelegramDeliveryUncertainError, match="Do not retry"):
                toolkit.execute_tool(
                    "ergo_telegram_file", {"attachment_id": str(row.id)}
                )
    finally:
        current_call.reset(token)
    assert len(tg.api.uploads) == 1


@pytest.mark.django_db
def test_upload_interrupted_between_claim_and_result(tmp_path, lee, monkeypatch):  # noqa: F811
    _, tg, qa, ctx, call = _media_setup(tmp_path, lee, monkeypatch)

    async def process_dies():
        raise asyncio.CancelledError  # the worker process is killed mid-upload

    tg.api.upload_behavior = process_dies
    with pytest.raises(asyncio.CancelledError):
        _deliver(tg, ctx, call)
    [(key, entry)] = _ledger(qa).items()
    assert entry["state"] == "sending"  # the claim survived the interruption

    # A restarted step soon after: still possibly in flight, never re-uploaded.
    tg.api.upload_behavior = None
    with pytest.raises(TelegramDeliveryUncertainError) as soon:
        _deliver(tg, ctx, call)
    assert soon.value.state == "sending"
    assert tg.api.messages == []

    # Later, the stale claim is settled as uncertain; the group room is not
    # told (the owner is noted once), and nothing is uploaded again.
    TelegramMediaDelivery.objects.filter(operation_key=key).update(
        claimed_at=timezone.now() - timedelta(hours=1)
    )
    with pytest.raises(TelegramDeliveryUncertainError) as later:
        _deliver(tg, ctx, call)
    assert later.value.state == "uncertain"
    assert _ledger(qa)[key]["state"] == "uncertain"
    assert tg.api.messages == []
    with pytest.raises(TelegramDeliveryUncertainError):
        _deliver(tg, ctx, call)
    assert len(tg.api.uploads) == 1
    assert tg.api.messages == []
    assert TelegramMediaDelivery.objects.get().notice == "suppressed"


@pytest.mark.django_db(transaction=True)
def test_concurrent_duplicate_uploads_send_once(tmp_path, lee, monkeypatch):  # noqa: F811
    _, tg, qa, ctx, call = _media_setup(tmp_path, lee, monkeypatch)
    release = started = None

    async def slow_accept():
        started.set()
        await release.wait()
        return {"message_id": 9100}

    tg.api.upload_behavior = slow_accept

    async def both():
        nonlocal release, started
        release, started = asyncio.Event(), asyncio.Event()
        token = current_call.set(call)
        try:
            first = asyncio.ensure_future(
                tg.deliver_media(ctx, file_path="/tmp/cut.mp4")
            )
            await started.wait()  # the first upload is in flight
            second = await asyncio.gather(
                tg.deliver_media(ctx, file_path="/tmp/cut.mp4"),
                return_exceptions=True,
            )
            release.set()
            return await first, second[0]
        finally:
            current_call.reset(token)

    receipt, duplicate = async_to_sync(both)()
    assert receipt["sent_message_id"] == 9100
    assert receipt["repeated"] is False
    assert isinstance(duplicate, TelegramDeliveryUncertainError)
    assert duplicate.state == "sending"
    assert len(tg.api.uploads) == 1

    # Once it is confirmed, a repeat returns the recorded receipt, no upload.
    again = _deliver(tg, ctx, call)
    assert again["repeated"] is True
    assert again["sent_message_id"] == 9100
    assert len(tg.api.uploads) == 1
    [entry] = _ledger(qa).values()
    assert entry["state"] == "sent"
    assert entry["message_id"] == 9100


@pytest.mark.django_db
def test_rejected_upload_may_retry_and_a_new_request_is_a_new_operation(
    tmp_path,
    lee,  # noqa: F811
    monkeypatch,
):
    _, tg, qa, ctx, call = _media_setup(tmp_path, lee, monkeypatch)

    async def rejected():
        msg = "Telegram sendVideo failed: Bad Request"
        raise TelegramRejectedError(msg)

    tg.api.upload_behavior = rejected
    with pytest.raises(TelegramRejectedError):
        _deliver(tg, ctx, call)
    assert tg.api.messages == []  # nothing may have arrived: no uncertainty notice
    tg.api.upload_behavior = None
    assert _deliver(tg, ctx, call)["repeated"] is False
    assert len(tg.api.uploads) == 2
    # A later request (a new turn) sending the same file is a new operation.
    call2 = StructuredCall.objects.create(
        session=qa,
        user=lee,
        kind="chat_reply",
        status=StructuredCallStatus.COMPLETED,
        request="send it again",
    )
    assert _deliver(tg, ctx, call2)["repeated"] is False
    assert len(tg.api.uploads) == 3


@pytest.mark.django_db
def test_sessionless_upload_without_scope_refuses_before_sending(monkeypatch, tmp_path):
    """No conversation row, turn or worker: nothing to hold an at-most-once
    record by, so it fails closed before any upload (never process-local)."""
    plugin = TelegramPlugin(bot=None)
    attempts = []

    async def upload(*args, **kwargs):
        attempts.append(kwargs["chat_id"])
        return {"message_id": 1}

    plugin.api = SimpleNamespace(upload=upload)
    monkeypatch.setattr(
        plugin,
        "_prepare_media",
        lambda **kw: (b"video-sessionless", "x.mp4", "video/mp4", tmp_path.name, False),
    )
    with pytest.raises(ValueError, match="nothing was sent"):
        async_to_sync(plugin.deliver_media)(
            SimpleNamespace(session=None),
            file_path=tmp_path / "x.mp4",
            reply_target={"chat_id": -1005632426809, "room_id": "qa"},
        )
    assert attempts == []
    assert not TelegramMediaDelivery.objects.exists()


@pytest.mark.django_db
def test_sessionless_upload_in_a_worker_is_durable_and_not_resent(
    monkeypatch, tmp_path
):
    """The review's held-out shape: no conversation row, lost response. Scoped
    by the running worker, the claim is a durable row, not process memory."""
    from django_ergo.bots.workers import current_worker

    plugin = TelegramPlugin(bot=None)
    attempts = []

    async def upload(*args, **kwargs):
        attempts.append(kwargs["chat_id"])
        msg = "response lost after upload"
        raise TimeoutError(msg)

    plugin.api = SimpleNamespace(upload=upload)
    monkeypatch.setattr(
        plugin,
        "_prepare_media",
        lambda **kw: (b"video-sessionless", "x.mp4", "video/mp4", tmp_path.name, False),
    )
    ctx = SimpleNamespace(session=None)
    target = {"chat_id": int(LEE_ID)}  # a private chat keeps upload notices
    monkeypatch.setattr(plugin, "user_entry_for", lambda chat_id: None)
    token = current_worker.set("worker-sessionless")
    try:
        for _ in range(2):
            with pytest.raises(TelegramDeliveryUncertainError) as exc:
                async_to_sync(plugin.deliver_media)(
                    ctx, file_path=tmp_path / "x.mp4", reply_target=target
                )
            # No configured chat to tell: the error must not claim it was told.
            assert exc.value.told is False
            assert "has not been told" in str(exc.value)
    finally:
        current_worker.reset(token)
    assert attempts == [int(LEE_ID)]
    row = TelegramMediaDelivery.objects.get()
    assert (row.state, row.session_id) == ("uncertain", None)
    assert row.notice == "due"  # nowhere to post it yet; never re-uploaded
