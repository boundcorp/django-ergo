"""Host consumer fencing and the deliberately closed rollout boundary."""

import asyncio
from datetime import timedelta
from threading import Event

import pytest
from asgiref.sync import async_to_sync, sync_to_async
from celery.exceptions import Retry
from django_ergo.bots import admission_drain as drain
from django_ergo.conversation.models import AdmissionDrain, ConversationSession, Worker

from ergonaut import upgrades
from ergonaut.apps.bots import tasks
from ergonaut.apps.bots.management.commands import wait_idle
from ergonaut.apps.users.factories import UserFactory

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def enabled(settings, monkeypatch):
    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "ADMISSION_DRAIN_ENABLED": True}
    AdmissionDrain.objects.get_or_create(pk=1)
    monkeypatch.setattr(tasks, "redis_client", lambda: None)
    tasks._local_inboxes.clear()
    tasks._local_pending.clear()
    yield
    tasks._local_inboxes.clear()
    tasks._local_pending.clear()


@pytest.fixture
def session():
    return ConversationSession.objects.create(user=UserFactory(), bot_name="test")


def lease():
    return drain.acquire(timedelta(seconds=30), timedelta(seconds=60))


def test_inbox_preserved_and_sweep_requeues(session, monkeypatch):
    sid = str(session.pk)
    tasks.push_message(sid, "keep this")
    consumed = []
    monkeypatch.setattr(tasks, "answer_inbox", lambda s: consumed.extend(tasks.drain_inbox(str(s.pk))))
    monkeypatch.setattr(tasks, "queue_waiting", lambda *a: None)
    token = lease()
    tasks.run_turn.run(sid)
    assert tasks.peek_inbox(sid)[0]["text"] == "keep this" and consumed == []
    drain.release(token)
    dispatched = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *a: dispatched.append(a))
    assert sid in tasks.redispatch_inboxes(older_than=-1)
    assert dispatched
    tasks.run_turn.run(sid)
    assert consumed[0]["text"] == "keep this" and not tasks.inbox_waiting(sid)


@pytest.mark.parametrize("kind", ["approval", "revalidation"])
def test_approval_tasks_retry_before_consumption(kind, session, monkeypatch):
    sid = str(session.pk)
    lease()
    monkeypatch.setattr(tasks, "answer_approval", lambda *a, **k: pytest.fail("approval consumed"))
    with pytest.raises(Retry):
        if kind == "approval":
            tasks.run_turn.run(sid, approve=True, approval_ids=["original-id"])
        else:
            tasks.revalidate_pending.run(sid, "call-id", "digest")


@pytest.mark.parametrize("cancel", [False, True])
def test_channel_deferral_and_cleanup(session, cancel):
    ran = Event()

    async def run(control):
        ran.set()
        assert await sync_to_async(drain.executions_active)()
        if cancel:
            await asyncio.Event().wait()
        return "finished"

    async def scenario():
        token = await sync_to_async(lease)()
        task = asyncio.create_task(tasks.run_channel_turn(session, run))
        await asyncio.sleep(0.15)
        assert not ran.is_set()
        await sync_to_async(drain.release)(token)
        if cancel:
            for _ in range(100):
                if ran.is_set():
                    break
                await asyncio.sleep(0.01)
            assert ran.is_set()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await asyncio.wait_for(task, 3) == "finished"
        assert not await sync_to_async(drain.executions_active)()

    async_to_sync(scenario)()


def test_idle_retains_queued_workers_but_waits_running(session):
    queued = Worker.objects.create(session=session, bot_name="test", function="task:test", title="queued")
    assert wait_idle.active_workers(draining=True) == []
    queued.status = "running"
    queued.save(update_fields=["status"])
    assert wait_idle.active_workers(draining=True) == ["test: queued"]


def test_preparation_never_crosses_unimplemented_handoff(monkeypatch):
    observations = []
    original = wait_idle.busy

    def observe(**kwargs):
        with drain.execution() as admitted:
            observations.append(admitted)
        return original(**kwargs)

    monkeypatch.setattr(wait_idle, "busy", observe)
    result = upgrades.prepare_drain(wait_timeout=1, quiet_for=0, poll=0.01, workers=True, log=lambda *a: None)
    assert "fenced rollout handoff is not implemented" in result
    assert observations == [False]
    assert AdmissionDrain.objects.get(pk=1).owner is None


def test_preparation_timeout_and_exception_release():
    with drain.execution() as admitted:
        assert admitted
        result = upgrades.prepare_drain(wait_timeout=0.02, quiet_for=0, poll=0.01, workers=True, log=lambda *a: None)
        assert "timed out" in result
    assert AdmissionDrain.objects.get(pk=1).owner is None
    with drain.execution():
        with pytest.raises(RuntimeError, match="log failed"):
            upgrades.prepare_drain(
                wait_timeout=1,
                quiet_for=0,
                poll=0.01,
                workers=True,
                log=lambda *a: (_ for _ in ()).throw(RuntimeError("log failed")),
            )
    assert AdmissionDrain.objects.get(pk=1).owner is None


def test_upgrade_entrypoint_does_not_call_legacy_upgrader(monkeypatch, tmp_path):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE, Recorder
    from ergonaut.upgrades import github

    Recorder.calls = []
    monkeypatch.setattr(upgrades, "_state_path", lambda: tmp_path / "upgrade.json")
    monkeypatch.setattr(github, "latest", lambda *a: RELEASE)
    monkeypatch.setattr(github, "compare", lambda *a: "ahead")
    monkeypatch.setattr(upgrades, "load_upgrader", lambda: Recorder())
    assert "fenced rollout handoff" in upgrades.run(wait_timeout=1, quiet_for=0, poll=0.01)
    assert Recorder.calls == []
    assert AdmissionDrain.objects.get(pk=1).owner is None


def test_external_agent_watcher_is_never_treated_as_deferred_queue(session):
    Worker.objects.create(session=session, bot_name="test", function="agent:local", title="launched")
    assert wait_idle.active_workers(draining=True) == ["test: launched"]


def test_existing_inbox_turn_finishes_but_next_batch_defers(session, monkeypatch):
    sid = str(session.pk)
    tasks.push_message(sid, "first")
    completed = []

    class Bot:
        async def ask(self, session, message, **kwargs):
            completed.append(message)
            # A coordinator acquired the lease during this admitted turn.
            await sync_to_async(lease)()
            tasks.push_message(sid, "next")

    monkeypatch.setattr(tasks, "loaded_bot", lambda *a: Bot())
    tasks.answer_inbox(session)
    assert completed == ["first"]
    assert tasks.peek_inbox(sid)[0]["text"] == "next"
    assert not drain.executions_active()


def test_telegram_durable_source_claim_waits_for_host_admission(session, settings):
    from django_ergo.conversation.models import BotJob
    from django_ergo.plugins.telegram import TelegramPlugin

    settings.DJANGO_ERGO = {**settings.DJANGO_ERGO, "CHANNEL_TURN_RUNNER": tasks.run_channel_turn}
    job = BotJob.objects.create(bot_name="test", name="update", target="telegram:update", args={})

    async def claimed_run(control):
        await TelegramPlugin._claim([job], session)
        assert await sync_to_async(drain.executions_active)()
        await TelegramPlugin._complete([job])

    async def scenario():
        token = await sync_to_async(lease)()
        task = asyncio.create_task(TelegramPlugin.with_session_lock(None, session, claimed_run))
        await asyncio.sleep(0.15)
        await job.arefresh_from_db()
        assert job.status == "pending" and job.started_at is None
        await sync_to_async(drain.release)(token)
        await asyncio.wait_for(task, 3)
        await job.arefresh_from_db()
        assert job.status == "completed"

    async_to_sync(scenario)()


@pytest.mark.parametrize("kind", ["task", "schedule"])
def test_deferred_celery_consumers_retry_without_consuming(kind, monkeypatch):
    from django_ergo.bots import background, schedules

    lease()
    monkeypatch.setattr(background, "execute", lambda *a: pytest.fail("task consumed"))
    monkeypatch.setattr(schedules, "run_actions", lambda *a: pytest.fail("schedule consumed"))
    with pytest.raises(Retry):
        if kind == "task":
            tasks.run_bot_task.run("test", "task", ["original"], {"arg": "preserved"})
        else:
            tasks.run_schedule.run(123)


def test_gate_losing_lease_during_observation_preserves_replacement(monkeypatch):
    from django.utils import timezone

    replacement = []

    def replaced(**kwargs):
        AdmissionDrain.objects.filter(pk=1).update(expires_at=timezone.now() - timedelta(seconds=1))
        replacement.append(lease())
        return []

    monkeypatch.setattr(wait_idle, "busy", replaced)
    result = upgrades.prepare_drain(wait_timeout=1, quiet_for=0, poll=0.01, workers=True, log=lambda *a: None)
    assert "lease expired" in result
    assert AdmissionDrain.objects.get(pk=1).owner == replacement[0]
    drain.release(replacement[0])


def test_voice_sessions_block_idle_and_refuse_admission_while_draining(session, settings, monkeypatch):
    from types import SimpleNamespace

    from django.utils import timezone
    from ninja.errors import HttpError

    from ergonaut.api import realtime_voice
    from ergonaut.apps.bots.models import RealtimeVoiceSession

    settings.REALTIME_VOICE_ENABLED = True
    settings.REALTIME_VOICE_STANDBY_ENABLED = True
    settings.REALTIME_VOICE_USERS = {session.user.get_username()}
    monkeypatch.setenv("OPENAI_API_KEY", "test-offline-openai")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "test-offline-elevenlabs")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    bot = SimpleNamespace(
        name="test",
        definition=SimpleNamespace(private=False, engine_type="openai", engine_config={}),
        private_pool=None,
        providers=None,
    )
    monkeypatch.setattr(realtime_voice, "get_bot", lambda *a: bot)
    monkeypatch.setattr("ergonaut.api.bots.get_bot", lambda *a: bot)

    voice = RealtimeVoiceSession.objects.create(chat=session, user=session.user, state={})
    # Claim before drain: active live bridge must block busy(draining=True).
    assert realtime_voice.claim_bridge(voice.id, "claim-1") is True
    assert f"voice {voice.id}" in wait_idle.busy(workers=False, draining=True)

    # Acquire drain lease: existing call remains visible, new claims & API admissions fail closed.
    token = lease()
    assert f"voice {voice.id}" in wait_idle.busy(workers=False, draining=True)
    second = RealtimeVoiceSession.objects.create(chat=session, user=session.user, state={})
    assert realtime_voice.claim_bridge(second.id, "claim-2") is False

    class FakeRequest:
        auth = session.user

    # Session creation refused with 503 while draining.
    with pytest.raises(HttpError) as create_exc:
        realtime_voice.create_session(FakeRequest(), realtime_voice.CreateIn(chat_id=str(session.id)))
    assert create_exc.value.status_code == 503

    # Token issuance refused with 503 while draining.
    with pytest.raises(HttpError) as exc_info:
        realtime_voice.token(FakeRequest(), str(second.id))
    assert exc_info.value.status_code == 503

    # Standby voice session does not block drain (no live bridge), and resume is refused while draining.
    RealtimeVoiceSession.objects.filter(pk=voice.pk).update(standby_state="standby", standby_at=timezone.now())
    assert f"voice {voice.id}" not in wait_idle.busy(workers=False, draining=True)
    with pytest.raises(HttpError) as resume_exc:
        realtime_voice.resume_session(FakeRequest(), str(voice.id))
    assert resume_exc.value.status_code == 503

    # Expired bridge lease no longer blocks idle.
    RealtimeVoiceSession.objects.filter(pk=voice.pk).update(
        standby_state="live",
        state={
            "_voice_bridge_lease": {
                "claim_id": "claim-1",
                "seen_at": (timezone.now() - timedelta(minutes=5)).isoformat(),
            }
        },
    )
    assert f"voice {voice.id}" not in wait_idle.busy(workers=False, draining=True)

    # After release, claim_bridge succeeds again.
    assert drain.release(token)
    assert realtime_voice.claim_bridge(second.id, "claim-2") is True


def test_voice_claim_bridge_serializes_concurrently_with_drain_acquire(session, settings):
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    from ergonaut.api import realtime_voice
    from ergonaut.apps.bots.models import RealtimeVoiceSession

    settings.REALTIME_VOICE_ENABLED = True
    settings.REALTIME_VOICE_USERS = {session.user.get_username()}

    for idx in range(5):
        voice = RealtimeVoiceSession.objects.create(chat=session, user=session.user, state={})

        def try_claim(vid=voice.id, cid=f"c-{idx}"):
            close_old_connections()
            try:
                return realtime_voice.claim_bridge(vid, cid)
            finally:
                close_old_connections()

        def try_acquire():
            close_old_connections()
            try:
                return drain.acquire(timedelta(seconds=30), timedelta(seconds=60))
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            f_claim = pool.submit(try_claim)
            f_acq = pool.submit(try_acquire)
            claimed = f_claim.result(timeout=5)
            token = f_acq.result(timeout=5)
        assert token is not None
        try:
            active = wait_idle.active_voice_sessions(draining=True)
            if claimed:
                # If claim won before lease acquisition, idle observer MUST see it.
                assert str(voice.id) in active
            else:
                # If lease won first, claim MUST have been refused and bridge_started_at left None.
                voice.refresh_from_db()
                assert voice.bridge_started_at is None
                assert str(voice.id) not in active
        finally:
            drain.release(token)
            RealtimeVoiceSession.objects.filter(pk=voice.pk).update(status="ended")


def test_sessionless_call_illustration_and_queued_dispatches_detected_by_wait_idle(session, monkeypatch):
    from django_ergo.conversation.models import StructuredCall

    from ergonaut.apps.bots.models import IllustrationJob

    call = StructuredCall.objects.create(kind="standalone", session=None, user_id=session.user_id, request="work")
    assert f"call {call.id}" in wait_idle.busy(workers=False, draining=True)
    call.status = "completed"
    call.save(update_fields=["status"])
    assert f"call {call.id}" not in wait_idle.busy(workers=False, draining=True)

    job = IllustrationJob.objects.create(
        session=session,
        user=session.user,
        request_key="rk-1",
        snapshot_digest="d" * 64,
        as_of_line=1,
        evidence={},
        status=IllustrationJob.Status.RUNNING,
    )
    assert f"illustration {job.id}" in wait_idle.busy(workers=False, draining=True)
    job.status = IllustrationJob.Status.SUCCEEDED
    job.save(update_fields=["status"])
    assert f"illustration {job.id}" not in wait_idle.busy(workers=False, draining=True)

    class FakeRedis:
        def __init__(self, keys):
            self.keys = keys

        def exists(self, key):
            return key in self.keys

        def scan_iter(self, pattern="*"):
            return iter(self.keys)

    monkeypatch.setattr(
        tasks,
        "redis_client",
        lambda: FakeRedis({f"ergonaut:turn:{session.id}:pending:turn"}),
    )
    # Non-draining wait sees queued dispatches; draining wait fences them via admission_drain.
    assert f"queued turn:{session.id}" in wait_idle.busy(workers=False, draining=False)
    assert f"queued turn:{session.id}" not in wait_idle.busy(workers=False, draining=True)


def test_runpod_illustration_and_name_thread_defer_while_draining(session, monkeypatch):
    from django_ergo.plugins.runpod import native as runpod_native

    from ergonaut.api import illustrate

    token = lease()
    monkeypatch.setattr(runpod_native, "reconcile_once", lambda: pytest.fail("runpod ran while draining"))
    assert tasks.reconcile_runpod.run() == {"deferred": "draining"}

    monkeypatch.setattr(illustrate, "run_illustration_job", lambda *a: pytest.fail("illustration ran while draining"))
    with pytest.raises(Retry):
        tasks.generate_illustration.run("job-1", "tok-1")

    called = []
    monkeypatch.setattr(
        tasks, "loaded_bot", lambda *a: called.append("bot") or pytest.fail("name_thread ran while draining")
    )
    with pytest.raises(Retry):
        tasks.name_thread.run(str(session.id), "hello")
    assert called == []
    drain.release(token)


def test_fenced_upgrader_preflight_skips_lease_when_not_ready(monkeypatch, tmp_path):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE
    from ergonaut.upgrades import github

    acquired = []
    orig_acquire = drain.acquire

    def spy_acquire(*a, **k):
        acquired.append(True)
        return orig_acquire(*a, **k)

    class NotReadyFenced(upgrades.Upgrader):
        name = "fenced"
        supports_fenced_rollout = True

        def current_version(self):
            return "a" * 40

        def prepare_release(self, release):
            raise upgrades.NotReady("image still building")

        def upgrade_fenced(self, release, *, renew, log=print):
            raise AssertionError("should not run")

    monkeypatch.setattr(drain, "acquire", spy_acquire)
    monkeypatch.setattr(upgrades, "_state_path", lambda: tmp_path / "upgrade.json")
    monkeypatch.setattr(github, "latest", lambda *a: RELEASE)
    monkeypatch.setattr(github, "compare", lambda *a: "ahead")
    monkeypatch.setattr(upgrades, "load_upgrader", lambda: NotReadyFenced())

    result = upgrades.run(wait_timeout=1, quiet_for=0, poll=0.01)
    assert "isn't ready" in result
    assert acquired == []
    assert AdmissionDrain.objects.get(pk=1).owner is None


def test_fenced_upgrader_holds_lease_during_rollout_and_resumes_deferred_work(session, monkeypatch, tmp_path):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE
    from ergonaut.upgrades import github

    sid = str(session.pk)
    tasks.push_message(sid, "arrived during rollout")
    dispatched = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *a: dispatched.append(a))

    observed = {}

    class FencedOk(upgrades.Upgrader):
        name = "fenced-ok"
        supports_fenced_rollout = True

        def current_version(self):
            return "a" * 40

        def upgrade_fenced(self, release, *, renew, log=print):
            observed["is_draining"] = drain.is_draining()
            observed["renew_ok"] = renew()
            # Concurrent admission attempt while rollout is in progress MUST be refused.
            with drain.execution() as admitted:
                observed["concurrent_admitted"] = admitted
            return f"rolled out {release.tag} verified"

    monkeypatch.setattr(upgrades, "_state_path", lambda: tmp_path / "upgrade.json")
    monkeypatch.setattr(github, "latest", lambda *a: RELEASE)
    monkeypatch.setattr(github, "compare", lambda *a: "ahead")
    monkeypatch.setattr(upgrades, "load_upgrader", lambda: FencedOk())

    result = upgrades.run(wait_timeout=1, quiet_for=0, poll=0.01)
    assert result == "rolled out v1.2.0 verified"
    assert observed == {"is_draining": True, "renew_ok": True, "concurrent_admitted": False}
    assert AdmissionDrain.objects.get(pk=1).owner is None
    assert not drain.is_draining()
    assert dispatched and dispatched[0][0] == sid


def test_fenced_upgrader_failure_releases_lease_and_resumes_work(session, monkeypatch, tmp_path):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE
    from ergonaut.upgrades import github

    sid = str(session.pk)
    tasks.push_message(sid, "preserved across rollback")
    dispatched = []
    monkeypatch.setattr(tasks.run_turn, "delay", lambda *a: dispatched.append(a))

    class FencedBoom(upgrades.Upgrader):
        name = "fenced-boom"
        supports_fenced_rollout = True

        def current_version(self):
            return "a" * 40

        def upgrade_fenced(self, release, *, renew, log=print):
            assert renew() is True
            raise RuntimeError("rollout timed out; rolled back")

    monkeypatch.setattr(upgrades, "_state_path", lambda: tmp_path / "upgrade.json")
    monkeypatch.setattr(github, "latest", lambda *a: RELEASE)
    monkeypatch.setattr(github, "compare", lambda *a: "ahead")
    monkeypatch.setattr(upgrades, "load_upgrader", lambda: FencedBoom())

    with pytest.raises(RuntimeError, match="rolled back"):
        upgrades.run(wait_timeout=1, quiet_for=0, poll=0.01)
    assert AdmissionDrain.objects.get(pk=1).owner is None
    assert upgrades.load_state()["status"] == "failed"
    assert dispatched and dispatched[0][0] == sid


def test_legacy_telegram_bootstrap_lock_preserves_active_turn_and_buffers_new_updates(session, settings):
    """Prove bootstrap Telegram session-lock fence on legacy pods (ADMISSION_DRAIN_ENABLED=False)."""
    from threading import Thread

    from django_ergo.conversation.models import BotJob
    from django_ergo.plugins.telegram import TelegramPlugin

    settings.DJANGO_ERGO = {
        **settings.DJANGO_ERGO,
        "ADMISSION_DRAIN_ENABLED": False,
        "CHANNEL_TURN_RUNNER": tasks.run_channel_turn,
    }
    sid = str(session.pk)
    active_job = BotJob.objects.create(bot_name="storytime", name="tg-active", target="plugin:telegram", args={})
    buffered_job = BotJob.objects.create(bot_name="storytime", name="tg-buffered", target="plugin:telegram", args={})
    active_started = Event()
    allow_active_finish = Event()
    fence_acquired = Event()
    release_fence = Event()
    side_effects = []

    async def active_run(control):
        await TelegramPlugin._claim([active_job], session)
        active_started.set()
        await asyncio.to_thread(allow_active_finish.wait, 5)
        side_effects.append("active-finished")
        await TelegramPlugin._complete([active_job])

    async def buffered_run(control):
        await TelegramPlugin._claim([buffered_job], session)
        side_effects.append("buffered-ran")
        await TelegramPlugin._complete([buffered_job])

    def hold_bootstrap_lock():
        # Acquires the same session lock used by run_channel_turn; waits for active turn first.
        with tasks.session_lock(sid, wait=True) as locked:
            assert locked
            fence_acquired.set()
            assert release_fence.wait(5)

    async def scenario():
        active_task = asyncio.create_task(TelegramPlugin.with_session_lock(None, session, active_run))
        await asyncio.to_thread(active_started.wait, 5)

        fence_thread = Thread(target=hold_bootstrap_lock, daemon=True)
        fence_thread.start()
        await asyncio.sleep(0.1)
        # Fence MUST wait for the active Telegram turn rather than interrupting it.
        assert not fence_acquired.is_set()

        allow_active_finish.set()
        await asyncio.wait_for(active_task, 5)
        await asyncio.to_thread(fence_acquired.wait, 5)
        assert fence_acquired.is_set()
        await active_job.arefresh_from_db()
        assert active_job.status == "completed"
        assert side_effects == ["active-finished"]

        # While bootstrap lock is held, a new Telegram update stays pending with zero side effects.
        buffered_task = asyncio.create_task(TelegramPlugin.with_session_lock(None, session, buffered_run))
        await asyncio.sleep(0.15)
        await buffered_job.arefresh_from_db()
        assert buffered_job.status == "pending"
        assert buffered_job.started_at is None
        assert side_effects == ["active-finished"]

        # Releasing the bootstrap lock lets the buffered update run cleanly ONCE.
        release_fence.set()
        await asyncio.to_thread(fence_thread.join, 5)
        await asyncio.wait_for(buffered_task, 5)
        await buffered_job.arefresh_from_db()
        assert buffered_job.status == "completed"
        assert side_effects == ["active-finished", "buffered-ran"]

    async_to_sync(scenario)()


class GracefulFenced(upgrades.Upgrader):
    supports_fenced_rollout = True
    supports_graceful_rollout = True

    def __init__(self):
        self.calls = []

    def upgrade_fenced(self, release, *, renew, log):
        assert drain.is_draining()
        assert renew()
        self.calls.append(release)
        return "rolled out"


def test_graceful_fenced_skips_idle_for_other_active_work(monkeypatch, session):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE

    resumed = []
    upgrader = GracefulFenced()
    monkeypatch.setattr(wait_idle, "running_sessions", lambda: [str(session.pk)])
    monkeypatch.setattr(wait_idle, "active_workers", lambda **kw: ["bot: worker"])
    monkeypatch.setattr(drain, "executions_active", lambda: True)
    monkeypatch.setattr(wait_idle, "active_voice_sessions", lambda **kw: [])
    monkeypatch.setattr(wait_idle, "wait_until_idle", lambda **kw: pytest.fail("must skip idle wait"))
    monkeypatch.setattr(upgrades, "_resume_deferred_work", lambda: resumed.append(True))
    assert (
        upgrades.fenced_upgrade(upgrader, RELEASE, wait_timeout=0, quiet_for=20, poll=1, workers=True, log=print)
        == "rolled out"
    )
    assert upgrader.calls == [RELEASE]
    assert AdmissionDrain.objects.get(pk=1).owner is None
    assert resumed == [True]


def test_graceful_fenced_waits_only_for_voice(monkeypatch):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE

    upgrader = GracefulFenced()
    voices = iter([["one"], ["one"], [], []])
    monkeypatch.setattr(wait_idle, "active_voice_sessions", lambda **kw: next(voices))
    monkeypatch.setattr(wait_idle, "busy", lambda **kw: pytest.fail("global idle observed"))

    def wait(**kwargs):
        assert kwargs["observe"](workers=True) == ["voice one"]
        assert kwargs["observe"](workers=True) == []
        return True

    monkeypatch.setattr(wait_idle, "wait_until_idle", wait)
    assert (
        upgrades.fenced_upgrade(upgrader, RELEASE, wait_timeout=1, quiet_for=0, poll=0, workers=True, log=print)
        == "rolled out"
    )
    assert upgrader.calls == [RELEASE]
    assert AdmissionDrain.objects.get(pk=1).owner is None


def test_graceful_fenced_voice_timeout_releases_lease(monkeypatch):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE

    upgrader = GracefulFenced()
    monkeypatch.setattr(wait_idle, "active_voice_sessions", lambda **kw: ["one"])
    result = upgrades.fenced_upgrade(upgrader, RELEASE, wait_timeout=0, quiet_for=0, poll=0, workers=True, log=print)
    assert "timed out" in result
    assert not upgrader.calls
    assert AdmissionDrain.objects.get(pk=1).owner is None


@pytest.mark.parametrize("fail_at", [1, 2, 3])
def test_graceful_fenced_lease_expiry(monkeypatch, fail_at):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE

    upgrader = GracefulFenced()
    original_renew = drain.renew
    count = 0

    def renew(*args):
        nonlocal count
        count += 1
        return False if count == fail_at else original_renew(*args)

    monkeypatch.setattr(drain, "renew", renew)
    voices = iter([["one"], [], []])
    monkeypatch.setattr(wait_idle, "active_voice_sessions", lambda **kw: next(voices))
    result = upgrades.fenced_upgrade(upgrader, RELEASE, wait_timeout=1, quiet_for=0, poll=0, workers=True, log=print)
    assert "lease expired" in result
    assert not upgrader.calls
    assert AdmissionDrain.objects.get(pk=1).owner is None


def test_non_graceful_fenced_still_waits_for_global_activity(monkeypatch):
    from ergonaut.apps.bots.tests.test_upgrades import RELEASE

    upgrader = GracefulFenced()
    upgrader.supports_graceful_rollout = False
    monkeypatch.setattr(wait_idle, "busy", lambda **kw: ["turn active", "worker active"])
    result = upgrades.fenced_upgrade(upgrader, RELEASE, wait_timeout=0, quiet_for=0, poll=0, workers=True, log=print)
    assert "timed out" in result
    assert not upgrader.calls
    assert AdmissionDrain.objects.get(pk=1).owner is None
