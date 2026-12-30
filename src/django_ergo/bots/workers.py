"""Workers: long-running work a chat or thread starts and gets an answer from later.

A tool starts a worker and returns at once; the chat shows as busy while it
runs, and when it finishes its result arrives in the chat as a message, so the
bot replies with a follow-up::

    @bot_task
    def build_report(ctx, month: str):        # ctx is a WorkerContext
        ctx.progress("pulling data")
        ...
        return {"rows": 120}

    @bot_tool(takes_context=True)
    def report(ctx, month: str) -> str:
        worker = ctx.workers.start("build_report", title=f"Report {month}", month=month)
        return f"Started {worker.title}; I'll report back when it's done."

A worker function runs once, or **polls**: return ``ctx.again(seconds)`` and it
runs again later, as a fresh task, with ``ctx.state`` (a dict kept on the
Worker) carrying what it learned. Polling suits watching something slow
elsewhere, such as an Orca coding agent: nothing waits in a process, so a
restart loses nothing. ``ctx.stopping`` is true once someone cancelled it.

Functions come from the bot's ``@bot_task`` functions (``task:<name>``),
from plugins (``<plugin>:<name>``, see ``BotPlugin.worker_functions``), and
from agent managers (``agent:<manager>``, which watch a coding agent; see
``bots.agents``).
``DJANGO_ERGO["WORKER_RUNNER"]`` runs them (Ergonaut: Celery); by default a
thread in this process.
"""

from __future__ import annotations

import inspect
import json
import logging
import threading
import traceback
import uuid
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction

from django_ergo.bots.admission_drain import enabled
from django_ergo.bots.admission_drain import execution
from django_ergo.conversation.budget import forbid
from django_ergo.settings import api_settings

if TYPE_CHECKING:
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import Worker

logger = logging.getLogger(__name__)

MAX_POLLS = 10_000
# How long one step may hold its worker before another runner call may take it over
# (the process running it died). Steps are meant to be short polls.
STEP_LEASE_SECONDS = 30 * 60
MAX_RESULT_CHARS = 6000
DEFAULT_WORKER_LIST_LIMIT = 20
MAX_WORKER_LIST_LIMIT = 50
# Output files named in the "finished" event a worker's chat gets. Agent jobs
# report every file they touched, with a sha256 each; the event stays in the
# chat's history and is re-sent on later turns, so it names the first few by
# path and size only. ergo_worker_list returns the full result.
EVENT_OUTPUTS = 20


def result_for_chat(result: Any) -> str:
    """A finished worker's result as the event text shows it.

    An ``outputs`` list of ``{path, size, sha256}`` dicts (agent job reports)
    becomes ``path (size)`` lines, the first ``EVENT_OUTPUTS`` of them, with a
    count of the rest. Everything else is shown as stored.
    """
    if isinstance(result, str):
        return result
    if isinstance(result, dict) and isinstance(result.get("outputs"), list):
        outputs = result["outputs"]
        shown = []
        for item in outputs[:EVENT_OUTPUTS]:
            if isinstance(item, dict) and item.get("path"):
                size = item.get("size")
                shown.append(
                    f"{item['path']} ({size:,} bytes)"
                    if isinstance(size, int)
                    else str(item["path"])
                )
            else:
                shown.append(item)
        if len(outputs) > EVENT_OUTPUTS:
            shown.append(
                f"... {len(outputs) - EVENT_OUTPUTS} more; ergo_worker_list has them all"
            )
        result = {**result, "outputs": shown}
    if isinstance(result, dict):
        # PostgreSQL JSONB does not preserve object key order. Put critical
        # assertions first whenever rendering, including results reloaded from storage.
        head = {
            key: result[key]
            for key in ("work_disposition", "unread_instructions")
            if key in result
        }
        if head:
            result = {**head, **result}
    return json.dumps(result, indent=2, ensure_ascii=False, default=str)


def _record_worker_event(
    worker: Worker, stage: str, key: str, *, state: str, attempt: int | None = None
) -> None:
    """Record only committed worker transitions, without affecting the worker."""
    try:
        if not api_settings.LIFECYCLE_EVENTS_ENABLED:
            return
        from django.db import transaction
        from django.utils import timezone

        from django_ergo.conversation.lifecycle import record_event

        worker_id = str(worker.pk)
        thread_id = str(worker.session_id)
        occurred_at = timezone.now()
        event_attempt = max(1, worker.polls if attempt is None else attempt)

        def record() -> None:
            try:
                record_event(
                    stage,
                    key=key,
                    occurred_at=occurred_at,
                    task_id=worker_id,
                    thread_id=thread_id,
                    worker_id=worker_id,
                    category="worker",
                    actor="worker",
                    state=state,
                    attempt=event_attempt,
                )
            except Exception:  # noqa: BLE001 — lifecycle recording is best-effort
                logger.debug("Could not record worker lifecycle event")

        transaction.on_commit(record)
    except Exception:  # noqa: BLE001 — lifecycle recording is best-effort
        logger.debug("Could not schedule worker lifecycle event")


def _voice_origin_metadata(worker: Worker) -> dict:
    origin = worker.originating_message
    if origin is None or origin.recipient_session_id != worker.session_id:
        return {}
    metadata = origin.metadata or {}
    keys = (
        "voice_session_id",
        "voice_event_id",
        "voice_execution_mode",
        "tool_execution_policy",
        "model_retry_policy",
    )
    if metadata.get("voice_execution_mode") != "normal_thread" or not all(
        metadata.get(key) for key in keys
    ):
        return {}
    return {
        **{key: metadata[key] for key in keys},
        "parent_thread_message": str(origin.pk),
    }


def _queue_event(worker: Worker) -> None:
    # The persisted next-poll timestamp identifies the durable scheduling request.
    try:
        scheduled_us = int(worker.next_poll_at.timestamp() * 1_000_000)
        _record_worker_event(
            worker,
            "queued",
            f"queued:{worker.pk}:{worker.polls}:{scheduled_us}",
            state="queued",
        )
    except Exception:  # noqa: BLE001 — lifecycle recording is best-effort
        logger.debug("Could not record worker queue event")


@dataclass
class Again:
    """Run the worker function again after ``seconds``."""

    seconds: float = 30.0
    progress: str = ""


def _worker_seal_binding(worker: Worker) -> dict:
    return {
        "bot": worker.bot_name,
        "session": str(worker.session_id),
        "worker": str(worker.pk),
        "function": worker.function,
    }


def worker_envelope(worker: Worker) -> dict:
    """The verified actor/reply envelope a worker runs under.

    A worker started by an enveloped turn carries the envelope sealed to that
    worker (``start``). If the seal no longer verifies (tampered row, another
    worker's seal, rotated ``SECRET_KEY``), the worker gets the fail-closed
    ``untrusted_envelope`` marker: restricted, no actor, no reply target.
    """
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.policy_review import untrusted_envelope
    from django_ergo.bots.policy_review import verify_envelope_signature

    worker_args = worker.args or {}
    if TELEGRAM_ENVELOPE_ARG in worker_args or TELEGRAM_ENVELOPE_SIG_ARG in worker_args:
        raw = worker_args.get(TELEGRAM_ENVELOPE_ARG)
        sig = worker_args.get(TELEGRAM_ENVELOPE_SIG_ARG)
        if isinstance(raw, dict) and verify_envelope_signature(
            raw, sig, purpose="worker", binding=_worker_seal_binding(worker)
        ):
            env = envelope_from_metadata(raw)
            if env:
                return env
        logger.warning("Worker %s envelope failed its integrity check", worker.pk)
        return untrusted_envelope("worker_seal_invalid", worker=str(worker.pk))
    origin = getattr(worker, "originating_message", None)
    if origin is not None and origin.recipient_session_id == worker.session_id:
        return envelope_from_metadata(origin.metadata)
    return {}


_worker_envelope_metadata = worker_envelope


# The worker whose step is running (its id), for runtime code that needs a
# stable per-worker identity, e.g. the Telegram upload ledger.
current_worker: ContextVar[str | None] = ContextVar("ergo_current_worker", default=None)


class ProvenanceRefusedError(PermissionError):
    """A worker step refused because its actor's provenance no longer holds."""


def _require_trusted_envelope(env: dict, bot: Bot | None = None) -> dict:
    """A worker whose provenance failed its integrity check, or whose Telegram
    actor no longer verifies against the live config (removed, demoted, room
    changed, policy bumped), never runs. Checked before every step."""
    from django_ergo.bots.policy_review import envelope_refusal

    if refusal := envelope_refusal(env, bot):
        raise ProvenanceRefusedError(refusal)
    return env


def _worker_trusted_envelope(worker: Worker):
    from django_ergo.bots.policy_review import TrustedEnvelope

    return TrustedEnvelope.for_worker(worker)


class WorkerContext:
    """What a worker function gets as ``ctx``."""

    def __init__(self, bot: Bot, worker: Worker):
        from django_ergo.bots.tools import ToolContext

        self.bot = bot
        self.worker = worker
        self.session = worker.session
        self.user = worker.session.user
        self.state: dict = dict(worker.state or {})
        self._tools = ToolContext(
            bot=bot,
            session=worker.session,
            user=self.user,
            turn=dict(worker_envelope(worker)),
        )
        self._progress_events = 0

    def progress(self, text: str) -> None:
        """Show what it's doing now (the chat shows the latest line)."""
        from django_ergo.conversation.models import Worker

        self.worker.progress = str(text)[:2000]
        updated = Worker.objects.filter(
            pk=self.worker.pk,
            status__in=["queued", "running"],
            step_started_at=self.worker.step_started_at,
        ).update(progress=self.worker.progress)
        if updated:
            self._progress_events += 1
            _record_worker_event(
                self.worker,
                "progress",
                f"progress:{self.worker.pk}:{self.worker.polls}:{self._progress_events}",
                state="running",
            )
            _notify(self.worker)

    def tell(self, text: str) -> None:
        """Send the chat a message now (the bot answers it in a turn), e.g. a question
        the work is waiting on. The worker keeps running."""
        from django_ergo.bots import messaging
        from django_ergo.conversation.models import Worker

        if not Worker.objects.filter(
            pk=self.worker.pk,
            status__in=["queued", "running"],
            step_started_at=self.worker.step_started_at,
        ).exists():
            return

        messaging.send_event(
            self.session,
            text,
            source=f"worker:{self.worker.pk}",
            source_label=f"Worker: {self.worker.title}",
            registry=self.bot.registry,
            metadata={
                **_voice_origin_metadata(self.worker),
                **(
                    {"recurring_origin": str(self.worker.recurring_origin)}
                    if self.worker.recurring_origin
                    else {}
                ),
                "worker": str(self.worker.pk),
                "worker_title": self.worker.title,
                "update": True,
            },
            _trusted_envelope=_worker_trusted_envelope(self.worker),
        )

    def activity(  # noqa: PLR0913
        self,
        entries: list[dict],
        *,
        at: float | None = None,
        source: str = "",
        waiting: str = "",
        liveness: str = "",
        stall_after: float | None = None,
        checked_at: float | None = None,
    ) -> None:
        """Keep what the work did lately for the chat's worker card (saved with
        ``ctx.state`` when the step ends): its latest output ``entries``
        (``{"kind", "text", "at"}``), when it last did something (``at``, epoch
        seconds), what it waits on, and after how many idle seconds it counts
        as stalled."""
        self.state["activity"] = {
            "entries": list(entries),
            "source": source,
            "at": at,
            "checked_at": checked_at,
            "waiting": waiting,
            "liveness": liveness,
            "stall_after": stall_after,
        }

    def again(self, seconds: float = 30.0, progress: str = "") -> Again:
        return Again(seconds=seconds, progress=progress)

    @property
    def stopping(self) -> bool:
        from django_ergo.conversation.models import Worker

        return (
            Worker.objects.filter(pk=self.worker.pk)
            .values_list("status", flat=True)
            .first()
            == "cancelled"
        )

    def secret(self, name: str, default: str | None = None) -> str | None:
        return self._tools.secret(name, default)

    def table(self, name: str):
        return self.bot.table(name)


class WorkerStarter:
    """``ctx.workers`` in a tool: start and list this chat's workers."""

    def __init__(self, bot: Bot, session: ConversationSession | None):
        self.bot = bot
        self.session = session

    def start(
        self,
        function: str,
        *,
        title: str = "",
        notify: bool = True,
        state: dict | None = None,
        **kwargs,
    ) -> Worker:
        """Start a worker. ``function`` is a @bot_task name, ``task:<name>`` or
        ``<plugin>:<name>``; keyword arguments go to it (JSON only)."""
        if self.session is None:
            msg = "Workers belong to a chat; there's no chat here"
            raise ValueError(msg)
        return start(
            self.bot,
            self.session,
            function,
            kwargs,
            title=title,
            notify=notify,
            state=state,
        )

    def list(
        self,
        *,
        active_only: bool = False,
        limit: int = MAX_WORKER_LIST_LIMIT,
        worker_id: str | None = None,
    ) -> list[Worker]:
        if self.session is None:
            return []
        qs = self.session.workers.all()
        if active_only:
            qs = qs.filter(status__in=["queued", "running"])
        if worker_id is not None:
            raw_id = str(worker_id).strip()
            try:
                parsed = uuid.UUID(raw_id)
            except (ValueError, AttributeError):
                return []
            return list(qs.filter(pk=parsed)[:1])
        clamped = _clamp_worker_limit(limit, default=MAX_WORKER_LIST_LIMIT)
        return list(qs[:clamped])


def resolve(bot: Bot, function: str):
    """The callable behind ``function`` ("task:x", "plugin:x" or a bare task name)."""
    kind, _, name = function.partition(":")
    if not name:
        kind, name = "task", kind
    if kind == "task":
        found = bot.tasks.get(name)
        if found is None:
            known = ", ".join(sorted(bot.tasks)) or "none"
            msg = f"{bot.name} has no task {name!r} (tasks: {known})"
            raise LookupError(msg)
        return found
    if kind == "agent":
        from django_ergo.bots.agents import managers
        from django_ergo.bots.agents import watcher

        manager = managers(bot).get(name)
        if manager is None:
            msg = f"{bot.name} has no agent manager {name!r}"
            raise LookupError(msg)
        return watcher(manager)
    plugin = bot.plugin(kind)
    found = plugin.worker_functions().get(name) if plugin is not None else None
    if found is None:
        msg = f"{bot.name} has no worker function {function!r}"
        raise LookupError(msg)
    return found


PRIVACY_ARG = "_privacy_origin"
POLICY_ARG = "_pool_policy"
TELEGRAM_ENVELOPE_ARG = "_telegram_envelope"
TELEGRAM_ENVELOPE_SIG_ARG = "_telegram_envelope_sig"


def start(  # noqa: PLR0913
    bot: Bot,
    session: ConversationSession,
    function: str,
    args: dict,
    *,
    title: str = "",
    notify: bool = True,
    state: dict | None = None,
) -> Worker:
    forbid("start a worker")
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.bots.messaging import current_thread_message
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import Worker
    from django_ergo.conversation.structured import current_call

    if ":" not in function:
        function = f"task:{function}"
    resolve(bot, function)  # fail now, in the tool call, rather than in the background
    json.dumps(args)  # arguments must survive a trip to another process
    handling = current_thread_message(session)
    metadata = (
        handling.metadata if handling and isinstance(handling.metadata, dict) else {}
    )
    recurring_origin = metadata.get("recurring_wake") or metadata.get(
        "recurring_origin"
    )
    # Bind the exact executing turn, never whichever unrelated turn happens to
    # be latest in this chat. The FK survives process changes and state resets.
    call = current_call.get()
    call_metadata = (call.metadata or {}) if call else {}
    origin = None
    if call and call.session_id == session.pk:
        origin = ThreadMessage.objects.filter(
            pk=call_metadata.get("thread_message"), recipient_session=session
        ).first()
    from django_ergo.bots import pools
    from django_ergo.bots.policy_review import active_turn_envelope
    from django_ergo.bots.policy_review import envelope_from_metadata

    # The privacy origin of the turn that started it travels with the worker,
    # so its steps (in any process) stay restricted (bots.pools).
    privacy_origin = list(pools.current_origin())
    # So does the pool and grant it was started under (bots.pools): its steps
    # never pick up a later, wider pool choice.
    policy = pools.capture_policy(bot, session)
    envelope = active_turn_envelope(session) or envelope_from_metadata(metadata)
    with transaction.atomic():
        from django_ergo.conversation.models import ConversationSession

        locked_session = ConversationSession.objects.select_for_update(no_key=True).get(
            pk=session.pk
        )
        from django_ergo.bots.archival import explicitly_resolved

        if explicitly_resolved(locked_session):
            msg = "Reopen the resolved thread before starting a worker"
            raise ValueError(msg)
        from django_ergo.bots.policy_review import _seal_envelope

        worker_id = uuid.uuid4()
        clean_args = {
            k: v
            for k, v in dict(args or {}).items()
            if k
            not in (
                PRIVACY_ARG,
                POLICY_ARG,
                TELEGRAM_ENVELOPE_ARG,
                TELEGRAM_ENVELOPE_SIG_ARG,
            )
        }
        # The envelope comes only from the runtime's own record of the executing
        # turn (its StructuredCall, the ThreadMessage it answers, or the verified
        # envelope of the worker step/task running now), never from ``args``. It
        # is sealed to this worker row, so it cannot be replayed onto another.
        sealed = (
            {
                TELEGRAM_ENVELOPE_ARG: envelope,
                TELEGRAM_ENVELOPE_SIG_ARG: _seal_envelope(
                    envelope,
                    purpose="worker",
                    binding={
                        "bot": bot.name,
                        "session": str(session.pk),
                        "worker": str(worker_id),
                        "function": function,
                    },
                ),
            }
            if envelope
            else {}
        )
        worker = Worker.objects.create(
            id=worker_id,
            session=session,
            bot_name=bot.name,
            title=(title or function)[:200],
            function=function,
            args={
                **clean_args,
                **({PRIVACY_ARG: privacy_origin} if privacy_origin else {}),
                **({POLICY_ARG: policy} if policy else {}),
                **sealed,
            },
            notify=notify,
            recurring_origin=recurring_origin or None,
            originating_message=origin,
            state=dict(state or {}),
            next_poll_at=timezone.now(),
        )
        _record_worker_event(
            worker, "requested", f"requested:{worker.pk}", state="queued"
        )
        _queue_event(worker)
        transaction.on_commit(lambda: _notify(worker))
        transaction.on_commit(lambda: _publish(str(worker.pk), 0))
    return worker


def schedule(worker: Worker, delay: float) -> None:
    """Request a step, preserving the earliest request across an active lease."""
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.conversation.models import Worker

    when = timezone.now() + timezone.timedelta(seconds=delay)
    with transaction.atomic():
        current = Worker.objects.select_for_update().get(pk=worker.pk)
        if not current.active:
            return
        if current.next_poll_at and current.next_poll_at < when:
            when = current.next_poll_at
            delay = max(0.0, (when - timezone.now()).total_seconds())
        current.next_poll_at = when
        current.save(update_fields=["next_poll_at"])
        _queue_event(current)
        # The active step publishes the durable request after releasing its lease.
        # Publishing now alone would let an eager runner skip and lose the wakeup.
        if not current.step_started_at:
            transaction.on_commit(lambda: _publish(str(worker.pk), delay))


def _publish(worker_id: str, delay: float) -> None:
    runner = api_settings.WORKER_RUNNER
    if runner is not None:
        runner(worker_id, delay)
        return
    timer = threading.Timer(delay, _run_in_thread, args=(worker_id,))
    timer.daemon = True
    timer.start()


def _run_in_thread(worker_id: str) -> None:
    from django.db import close_old_connections

    try:
        run(worker_id)
    finally:
        close_old_connections()


def _claim(worker_id: str) -> tuple[Worker | None, str]:
    """Take the worker's next step: (the worker, "") or (None, why not)."""
    from django.db import transaction
    from django.utils import timezone

    from django_ergo.conversation.models import Worker

    with transaction.atomic():
        worker = (
            Worker.objects.select_for_update(skip_locked=True)
            .select_related("session", "session__user")
            .filter(pk=worker_id)
            .first()
        )
        if worker is None or not worker.active:
            return None, worker.status if worker else "missing"
        now = timezone.now()
        lease = timezone.timedelta(seconds=STEP_LEASE_SECONDS)
        if worker.step_started_at and worker.step_started_at > now - lease:
            return None, worker.status  # another runner is in the middle of a step
        worker.status = "running"
        worker.polls += 1
        worker.started_at = worker.started_at or now
        worker.step_started_at = now
        worker.next_poll_at = None
        worker.save(
            update_fields=[
                "status",
                "polls",
                "started_at",
                "step_started_at",
                "next_poll_at",
                "updated_at",
            ]
        )
        _record_worker_event(
            worker,
            "started",
            f"started:{worker.pk}:{worker.polls}",
            state="running",
        )
    return worker, ""


def run(worker_id: str, registry=None) -> str:
    # Already-started workers must be able to finish naturally, including lost
    # step recovery. Queued workers retain their state for the overdue sweep.
    from django.db.models import Q

    from django_ergo.conversation.models import Worker

    continuing = enabled() and (
        Worker.objects.filter(pk=worker_id)
        .filter(
            Q(started_at__isnull=False)
            | Q(function__startswith="agent:")
            | Q(function="orca:watch")
        )
        .exists()
    )
    with execution(continuing=continuing) as admitted:
        if not admitted:
            return "draining"
        return _run(worker_id, registry)


def _run(worker_id: str, registry=None) -> str:  # noqa: PLR0915
    """Run one step of a worker (what a runner calls). Returns its status after."""
    from django_ergo.bots.background import find_bot

    worker, skipped = _claim(worker_id)
    if worker is None:
        return skipped
    _notify(worker)
    outcome: Any = None
    error = ""
    ctx = None
    bot = None
    refused_env: dict | None = None
    try:
        bot = find_bot(worker.bot_name, registry)
        env_dict = worker_envelope(worker)
        try:
            # Before anything else, every step: revalidate the live actor.
            _require_trusted_envelope(env_dict, bot)
        except ProvenanceRefusedError:
            refused_env = env_dict
            raise
        function = resolve(bot, worker.function)
        ctx = WorkerContext(bot, worker)
        params = list(inspect.signature(function).parameters)
        args = dict(worker.args or {})
        # Agent answers are durable worker bookkeeping, not function arguments.
        args.pop("_agent_replies", None)
        args.pop("_agent_instructions", None)
        args.pop("_agent_mail_closed", None)
        carried = args.pop(PRIVACY_ARG, None) or []
        policy = args.pop(POLICY_ARG, None)
        args.pop(TELEGRAM_ENVELOPE_ARG, None)
        args.pop(TELEGRAM_ENVELOPE_SIG_ARG, None)
        from django_ergo.bots import pools
        from django_ergo.bots.policy_review import current_envelope

        env_token = current_envelope.set(env_dict or None)
        worker_pk = getattr(worker, "pk", None)
        worker_token = current_worker.set(str(worker_pk) if worker_pk else None)
        try:
            with (
                pools.origin_scope(
                    [str(n) for n in carried if isinstance(n, str)], replace=True
                ),
                pools.policy_scope(policy if isinstance(policy, dict) else None),
            ):
                outcome = (
                    function(ctx, **args)
                    if params and params[0] == "ctx"
                    else function(**args)
                )
                if inspect.isawaitable(outcome):
                    from asgiref.sync import async_to_sync

                    # Awaited inside the scope: an async step's body runs here,
                    # and asgiref carries the context (origin, policy) into it.
                    async def wait(awaitable=outcome):
                        return await awaitable

                    outcome = async_to_sync(wait)()
        finally:
            current_worker.reset(worker_token)
            current_envelope.reset(env_token)
        worker.state = ctx.state
    except Exception as exc:  # noqa: BLE001 — recorded on the worker
        error = f"{type(exc).__name__}: {exc}"
        if ctx is not None:
            # Keep what the failing step learned (e.g. a launch guard's receipt).
            worker.state = ctx.state
        logger.warning(
            "Worker %s failed: %s",
            worker_id,
            "".join(traceback.format_exception(exc))[-4000:],
        )
    status = _apply_step(worker, outcome, error)
    if refused_env is not None and status == "failed" and worker.error == error[:4000]:
        # The partner may only be on Telegram: say so in the origin room/topic
        # directly, without waiting on a model turn.
        from django_ergo.bots.policy_review import announce_refusal

        announce_refusal(
            bot,
            refused_env,
            f"Worker “{worker.title}”: {_error_text(error)}",
            key=f"worker:{worker.pk}",
        )
    return status


def _error_text(error: str) -> str:
    """A recorded ``Type: message`` error without its exception type."""
    return error.split(": ", 1)[1] if ": " in error else error


def _apply_step(worker: Worker, outcome: Any, error: str) -> str:
    from django.db import transaction

    from django_ergo.conversation.models import Worker

    # Completion and rescheduling serialize with cancellation. A step whose
    # lease expired must not publish state over its successor's claim.
    with transaction.atomic():
        current = Worker.objects.select_for_update().filter(pk=worker.pk).first()
        if current is None:
            return "missing"
        if not current.active or current.step_started_at != worker.step_started_at:
            return current.status
        worker.progress = current.progress
        if not error and isinstance(outcome, Again):
            if worker.polls >= MAX_POLLS:
                _finish(worker, "failed", None, f"Gave up after {worker.polls} polls")
                return worker.status
            if outcome.progress:
                worker.progress = outcome.progress[:2000]
            worker.status = "running"
            worker.step_started_at = None
            worker.save(
                update_fields=[
                    "state",
                    "progress",
                    "status",
                    "step_started_at",
                    "updated_at",
                ]
            )
            if outcome.progress:
                _record_worker_event(
                    worker,
                    "progress",
                    f"progress:{worker.pk}:{worker.polls}:0",
                    state="running",
                )
            transaction.on_commit(lambda: _notify(worker))
            schedule(worker, max(1.0, float(outcome.seconds)))
            return worker.status
        if error:
            _finish(worker, "failed", None, error)
        else:
            _finish(worker, "completed", jsonable(outcome), "")
        return worker.status


def cancel(worker: Worker, bot: Bot | None = None) -> str:
    """Cancel a worker. With ``bot``, a coding agent it watches is stopped too
    (``bots.agents``); otherwise the work stops at its next check."""
    from django_ergo.conversation.models import Worker

    if not worker.active:
        return f"{worker.title} already {worker.status}."
    from django.db import transaction

    with transaction.atomic():
        current = Worker.objects.select_for_update().get(pk=worker.pk)
        if not current.active:
            return f"{worker.title} already {current.status}."
        current.status = "cancelled"
        current.next_poll_at = None
        current.save(update_fields=["status", "next_poll_at"])
        _record_worker_event(
            current, "finished", f"finished:{current.pk}", state="cancelled"
        )
        close_agent_mail(worker.pk, "Worker cancelled before delivery")
    _notify(worker)
    found = None
    if bot is not None:
        from django_ergo.bots.agents import worker_of

        found = worker_of(bot, worker)
    if found is None:
        return f"Cancelling {worker.title}; it stops at its next check."
    manager, handle = found
    try:
        stopped = manager.stop(handle)
    except Exception as exc:  # noqa: BLE001 — the worker is cancelled either way
        stopped = f"Couldn't stop the agent: {type(exc).__name__}: {exc}"
    return f"Cancelled {worker.title}. {stopped}"


def close_agent_mail(worker_id, reason: str) -> None:
    """Fence local agent mail before release; uncertain sends remain uncertain."""
    from django.db import transaction

    from django_ergo.conversation.models import Worker

    with transaction.atomic():
        current = Worker.objects.select_for_update().get(pk=worker_id)
        args = dict(current.args or {})
        args.setdefault("_agent_mail_closed", reason)
        for row in args.get("_agent_instructions", []):
            if row.get("status") == "queued":
                row.update(status="unsent", error=reason)
            elif row.get("status") == "processing":
                row.update(
                    status="unknown",
                    error=f"{reason}; interrupted send may have reached transport",
                )
        for reply in args.get("_agent_replies", {}).values():
            if reply.get("status") == "queued":
                reply.update(status="unsent", result=reason, reported=False)
        current.args = args
        current.save(update_fields=["args", "updated_at"])


@transaction.atomic
def _finish(worker: Worker, status: str, result: Any, error: str) -> None:
    from django.utils import timezone

    from django_ergo.bots import messaging
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.models import ThreadMessage
    from django_ergo.conversation.models import Worker

    # Completion and its notification cannot leave a resolve-visible gap.
    # Lock Worker before ConversationSession to match _apply_step's lock order.
    locked = Worker.objects.select_for_update().filter(pk=worker.pk).first()
    if locked is not None and not locked.active:
        return
    ConversationSession.objects.select_for_update(no_key=True).get(pk=worker.session_id)
    close_agent_mail(worker.pk, f"Watcher {status} before delivery")
    worker.status = status
    worker.result = result
    worker.error = error[:4000]
    worker.completed_at = timezone.now()
    worker.next_poll_at = None
    worker.step_started_at = None
    worker.save(
        update_fields=[
            "status",
            "result",
            "error",
            "completed_at",
            "next_poll_at",
            "step_started_at",
            "state",
            "updated_at",
        ]
    )
    _record_worker_event(worker, "finished", f"finished:{worker.pk}", state=status)
    if status == "completed":
        _record_worker_event(
            worker,
            "result_persisted",
            f"result_persisted:{worker.pk}",
            state=status,
        )
    _notify(worker)
    if status == "completed":
        from django_ergo.conversation.links import record_outputs

        record_outputs(
            worker.session,
            result if isinstance(result, str) else json.dumps(result, default=str),
        )
    if not worker.notify or status == "cancelled":
        return
    if ThreadMessage.objects.filter(
        recipient_session=worker.session,
        sender_session__isnull=True,
        metadata__worker=str(worker.pk),
        metadata__worker_finished=True,
    ).exists():
        return
    if status == "completed":
        shown = result_for_chat(result)
        text = (
            f"Worker “{worker.title}” finished.\n\nResult:\n{shown[:MAX_RESULT_CHARS]}"
        )
    else:
        text = f"Worker “{worker.title}” failed: {error[:MAX_RESULT_CHARS]}"
    from django_ergo.bots.background import find_bot

    try:
        registry = find_bot(worker.bot_name).registry
    except LookupError:
        registry = None
    messaging.send_event(
        worker.session,
        text,
        source=f"worker:{worker.pk}",
        source_label=f"Worker: {worker.title}",
        registry=registry,
        metadata={
            **_voice_origin_metadata(worker),
            **(
                {"recurring_origin": str(worker.recurring_origin)}
                if worker.recurring_origin
                else {}
            ),
            "worker": str(worker.pk),
            "worker_title": worker.title,
            "worker_finished": True,
            "worker_status": status,
            "originating_message": str(worker.originating_message_id)
            if worker.originating_message_id
            else None,
        },
        _trusted_envelope=_worker_trusted_envelope(worker),
    )


def _notify(worker: Worker) -> None:
    """Tell live views the session changed (Ergonaut wires SESSION_NOTIFIER)."""
    notifier = api_settings.SESSION_NOTIFIER
    if notifier is None:
        return
    try:
        notifier(str(worker.session_id))
    except Exception:  # noqa: BLE001 — live updates are best-effort
        logger.debug("Could not notify about worker %s", worker.pk, exc_info=True)


def jsonable(value: Any) -> Any:
    """``value`` if it serializes to JSON, else its ``str``."""
    try:
        json.dumps(value)
    except (TypeError, ValueError):
        return str(value)
    return value


def activity(worker: Worker) -> dict | None:
    """What a worker did lately (``WorkerContext.activity``), if its function keeps it."""
    found = (worker.state or {}).get("activity")
    return found if isinstance(found, dict) else None


def agent_info(worker: Worker) -> dict | None:
    """Which coding agent a worker runs and on what model, from the state
    ``bots.agents`` keeps (``agent``, ``model``, ``effort`` and the dispatch
    receipt's requested tier and observed launch model). ``None`` for workers
    that don't run a coding agent; empty strings where an older worker never
    recorded a value."""
    state = worker.state or {}
    if not state.get("agent") and not worker.function.startswith(("agent:", "orca:")):
        return None
    receipt = state.get("dispatch_receipt")
    receipt = receipt if isinstance(receipt, dict) else {}
    requested = receipt.get("requested")
    requested = requested if isinstance(requested, dict) else {}
    return {
        "agent": str(state.get("agent") or ""),
        "model": str(state.get("model") or ""),
        "effort": str(state.get("effort") or ""),
        "tier": str(requested.get("tier") or ""),
        "launch_model": str(receipt.get("launch_model") or ""),
    }


def log(bot: Bot, worker: Worker) -> dict:
    """A worker's recent output, read now from its plugin (``BotPlugin.worker_log``) when
    the plugin can, else the activity kept at its last check (``live`` says which)."""
    from django_ergo.bots.agents import worker_of

    kind, _, _ = worker.function.partition(":")
    plugin = bot.plugin(kind) if kind not in ("task", "agent") else None
    agent = worker_of(bot, worker) if kind == "agent" else None
    error = ""
    if plugin is not None or agent is not None:
        try:
            found = (
                agent[0].log(worker, agent[1])
                if agent is not None
                else plugin.worker_log(worker)
            )
        except Exception as exc:  # noqa: BLE001 — fall back to what was kept
            found, error = None, f"{type(exc).__name__}: {exc}"[:600]
        if found is not None:
            return {**found, "live": True, "error": ""}
    kept = activity(worker) or {}
    return {
        "source": kept.get("source") or "",
        "entries": kept.get("entries") or [],
        "live": False,
        "error": error,
    }


def _clamp_worker_limit(value: Any, *, default: int = DEFAULT_WORKER_LIST_LIMIT) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(parsed, MAX_WORKER_LIST_LIMIT))


def _clip_worker_text(text: Any, limit: int) -> str:
    cleaned = " ".join(str(text or "").split())
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1].rstrip() + "…"


def _worker_summary_fields(result: Any) -> tuple[str | None, str | None]:
    if result is None:
        return None, None
    if isinstance(result, dict):
        subject = _clip_worker_text(result.get("subject"), 120) or None
        raw_summary = result.get("summary") or result.get("report") or ""
        if not raw_summary:
            compact = {
                k: v for k, v in result.items() if k not in ("dispatch", "outputs")
            }
            raw_summary = (
                json.dumps(compact, ensure_ascii=False, default=str) if compact else ""
            )
        summary = _clip_worker_text(raw_summary, 180) or None
        return subject, summary
    return None, _clip_worker_text(result, 180) or None


def summarize(worker: Worker) -> dict:
    """Compact summary row for ``ergo_worker_list`` without dumping full results."""
    info = agent_info(worker)
    subject, summary = _worker_summary_fields(worker.result)
    row = {
        "id": str(worker.pk),
        "title": _clip_worker_text(worker.title, 120),
        "function": worker.function,
        "status": worker.status,
        "agent": info["agent"] if info and info["agent"] else None,
        "progress": _clip_worker_text(worker.progress, 120),
        "subject": subject,
        "summary": summary,
        "has_result": worker.result is not None,
        "error": _clip_worker_text(worker.error, 200) if worker.error else "",
        "step_claims": worker.polls,
        "created_at": worker.created_at.isoformat(timespec="seconds"),
        "completed_at": worker.completed_at.isoformat(timespec="seconds")
        if worker.completed_at
        else None,
    }
    if isinstance(worker.result, dict) and "work_disposition" in worker.result:
        row["work_disposition"] = worker.result["work_disposition"]
    return row


def describe(worker: Worker) -> dict:
    return {
        "id": str(worker.pk),
        "title": worker.title,
        "function": worker.function,
        "status": worker.status,
        "progress": worker.progress,
        "result": worker.result,
        "error": worker.error,
        "step_claims": worker.polls,
        "dispatch_receipt": (worker.state or {}).get("dispatch_receipt"),
        "created_at": worker.created_at.isoformat(timespec="seconds"),
        "completed_at": worker.completed_at.isoformat(timespec="seconds")
        if worker.completed_at
        else None,
    }


def _paged_worker_describe(worker: Worker, *, result_offset: int = 0) -> dict:
    from django_ergo.conversation.toolkit import DEFAULT_MAX_OUTPUT_BYTES
    from django_ergo.conversation.toolkit import _json_dumps

    offset = 0 if isinstance(result_offset, bool) else max(0, int(result_offset or 0))
    full = describe(worker)
    if offset == 0 and (
        len(_json_dumps([full]).encode("utf-8")) <= DEFAULT_MAX_OUTPUT_BYTES
    ):
        return full

    raw_result = worker.result
    if raw_result is None:
        serialized_result = ""
    elif isinstance(raw_result, str):
        serialized_result = raw_result
    else:
        serialized_result = _json_dumps(raw_result)

    total_chars = len(serialized_result)
    start = min(offset, total_chars)
    entry: dict[str, Any] = {
        **full,
        "result": "",
        "result_truncated": True,
        "result_offset": start,
        "next_result_offset": None,
        "result_total_chars": total_chars,
    }
    budget_reserve = 4096
    if (
        len(_json_dumps([entry]).encode("utf-8"))
        > DEFAULT_MAX_OUTPUT_BYTES - budget_reserve
    ):
        entry["dispatch_receipt"] = None
    if (
        len(_json_dumps([entry]).encode("utf-8"))
        > DEFAULT_MAX_OUTPUT_BYTES - budget_reserve
    ):
        entry["title"] = _clip_worker_text(entry.get("title"), 200)
        entry["progress"] = _clip_worker_text(entry.get("progress"), 200)
        entry["error"] = _clip_worker_text(entry.get("error"), 400)

    lo, hi, best = start, total_chars, start
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = {
            **entry,
            "result": serialized_result[start:mid],
            "next_result_offset": mid if mid < total_chars else None,
        }
        if len(_json_dumps([candidate]).encode("utf-8")) <= DEFAULT_MAX_OUTPUT_BYTES:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return {
        **entry,
        "result": serialized_result[start:best],
        "next_result_offset": best if best < total_chars else None,
    }


def _list_workers_for_tool(  # noqa: PLR0913
    starter: WorkerStarter,
    *,
    active_only: bool = False,
    limit: int = DEFAULT_WORKER_LIST_LIMIT,
    include_results: bool = False,
    worker_id: str | None = None,
    result_offset: int = 0,
) -> list[dict]:
    target_id = (worker_id or "").strip() if worker_id else None
    if target_id:
        workers = starter.list(active_only=active_only, worker_id=target_id)
        return [_paged_worker_describe(w, result_offset=result_offset) for w in workers]
    clamped = _clamp_worker_limit(limit, default=DEFAULT_WORKER_LIST_LIMIT)
    workers = starter.list(active_only=active_only, limit=clamped)
    if include_results:
        return [describe(w) for w in workers]
    return [summarize(w) for w in workers]


def worker_toolkit(bot: Bot, ctx):
    """The ``workers`` skill: list, start (the bot's @bot_task functions) and cancel."""
    from django_ergo.bots.policy_review import is_restricted_actor
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import ToolError
    from django_ergo.bots.tools import bot_tool

    starter = WorkerStarter(bot, ctx.session)

    def _require_unrestricted() -> None:
        if is_restricted_actor(ctx):
            msg = "Restricted actor turns cannot access background worker tools."
            raise ToolError(msg)

    @bot_tool(name="ergo_worker_list")
    def list_workers(
        active_only: bool = False,
        limit: int = DEFAULT_WORKER_LIST_LIMIT,
        include_results: bool = False,
        worker_id: str | None = None,
        result_offset: int = 0,
    ) -> list[dict]:
        """List workers started by this chat (compact summary rows by default).

        By default returns at most ``limit`` (default 20, clamped to 1..50)
        compact summary rows without full ``result`` or ``dispatch_receipt``
        payloads. Pass ``worker_id`` to inspect a single worker (returns its full
        details and ``result`` by default, automatically paging oversized results
        via ``result_offset`` and ``next_result_offset``), or pass
        ``include_results=True`` to include full ``result`` payloads across listed
        rows. Set ``active_only=True`` to return only queued/running workers.
        """
        _require_unrestricted()
        return _list_workers_for_tool(
            starter,
            active_only=active_only,
            limit=limit,
            include_results=include_results,
            worker_id=worker_id,
            result_offset=result_offset,
        )

    @bot_tool(name="ergo_worker_cancel")
    def cancel_worker(worker_id: str) -> str:
        """Cancel one of this chat's running workers."""
        _require_unrestricted()
        found = next((w for w in starter.list() if str(w.pk) == str(worker_id)), None)
        if found is None:
            msg = f"No worker {worker_id} in this chat"
            raise ValueError(msg)
        return cancel(found, bot)

    tools = [list_workers, cancel_worker]
    # Tasks that need approval start only through the bot's own (approved) tools.
    startable = sorted(
        name
        for name, fn in bot.tasks.items()
        if not getattr(fn, "__bot_task_requires_approval__", False)
    )
    if startable:
        names = ", ".join(startable)

        @bot_tool(
            name="ergo_worker_start",
            description=(
                f"Start one of this bot's background tasks ({names}) as a worker. It runs "
                "while the chat goes on, and its result comes back to this chat as a message "
                "when it's done, so don't wait for it."
            ),
            parameters={
                "task": {"type": "string", "enum": startable},
                "title": {
                    "type": "string",
                    "description": "What it's doing, for the user",
                },
                "args": {
                    "type": "object",
                    "description": "The task's keyword arguments",
                },
            },
            required=["task", "title"],
        )
        def start_worker(task: str, title: str, args: dict | None = None) -> dict:
            _require_unrestricted()
            if task not in startable:
                msg = f"{task} can't be started here; use the tool the bot has for it"
                raise ValueError(msg)
            task_args = dict(args or {})
            reserved = sorted(
                k for k in task_args if isinstance(k, str) and k.startswith("_")
            )
            if reserved:
                msg = f"Reserved worker argument key(s) are not allowed: {', '.join(reserved)}"
                raise ValueError(msg)
            return describe(starter.start(task, title=title, **task_args))

        tools.append(start_worker)
    return FunctionToolkit([fn.__bot_tool__ for fn in tools], ctx)
