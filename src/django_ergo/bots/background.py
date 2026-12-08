"""Background tasks for bot tools: ``@bot_task`` and ``ctx.tasks``.

Mark a function in a bot's tool file with ``@bot_task``; a tool starts it
with ``ctx.tasks`` and waits for it, or awaits it::

    from django_ergo.bots import bot_task, bot_tool

    @bot_task
    def import_receipts(month: str) -> dict:
        ...                                   # slow work, off the chat turn

    @bot_tool(takes_context=True)
    def receipts(ctx, month: str) -> dict:
        job = ctx.tasks.start(import_receipts, month)
        return job.wait(timeout=300)          # or: await job, in async code

    # or both at once: ctx.tasks.run(import_receipts, month, timeout=300)

Arguments and results must be JSON-serializable, since a worker in another
process may run the task. ``DJANGO_ERGO["BOT_TASK_RUNNER"]`` decides where
tasks run (Ergonaut: Celery workers); by default they run in a thread pool
in this process. Workers find the function by bot and task name, so a task
is only ever one the bot's own tool files declared.
"""

from __future__ import annotations

import asyncio
import inspect
from concurrent.futures import Future
from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from typing import Any

from asgiref.sync import async_to_sync

from django_ergo.bots.admission_drain import sync_execution
from django_ergo.bots.tools import bot_task  # noqa: F401 — re-exported
from django_ergo.conversation.budget import forbid
from django_ergo.settings import api_settings

if TYPE_CHECKING:
    from collections.abc import Callable

    from django_ergo.bots.registry import BotRegistry
    from django_ergo.bots.runtime import Bot

PRIVACY_KWARG = "_ergo_privacy_origin"
POLICY_KWARG = "_ergo_pool_policy"
ENVELOPE_KWARG = "_ergo_turn_envelope"
ENVELOPE_SIG_KWARG = "_ergo_turn_envelope_sig"
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="ergo-bot-task")


class TaskHandle:
    """A started task: ``wait()`` for its result, or ``await`` it."""

    id: str = ""

    def done(self) -> bool:
        raise NotImplementedError

    def wait(self, timeout: float | None = None) -> Any:
        raise NotImplementedError

    def __await__(self):
        return asyncio.to_thread(self.wait).__await__()


class FutureHandle(TaskHandle):
    def __init__(self, future: Future, task_id: str = ""):
        self.future = future
        self.id = task_id or hex(id(future))

    def done(self) -> bool:
        return self.future.done()

    def wait(self, timeout: float | None = None) -> Any:
        return self.future.result(timeout=timeout)


def find_bot(bot_name: str, registry: BotRegistry | None = None) -> Bot:
    from django_ergo.bots import messaging
    from django_ergo.bots import webhooks

    registry = registry or webhooks.get_registry()
    if registry is not None and bot_name in registry:
        return registry.get(bot_name)
    bot = messaging.KNOWN_BOTS.get(bot_name)
    if bot is None:
        msg = f"Bot {bot_name!r} is not loaded"
        raise LookupError(msg)
    return bot


@sync_execution(wait=True, inherit=True)
def execute(
    bot_name: str, task_name: str, args: list, kwargs: dict, registry=None
) -> Any:
    """Run a bot's task here and now (what a worker calls)."""
    from django_ergo.bots import pools
    from django_ergo.bots.policy_review import announce_refusal
    from django_ergo.bots.policy_review import current_envelope
    from django_ergo.bots.policy_review import envelope_from_metadata
    from django_ergo.bots.policy_review import envelope_refusal
    from django_ergo.bots.policy_review import verify_envelope_signature

    carried = kwargs.pop(PRIVACY_KWARG, None) or []
    policy = kwargs.pop(POLICY_KWARG, None)
    enveloped = ENVELOPE_KWARG in kwargs or ENVELOPE_SIG_KWARG in kwargs
    raw_envelope = kwargs.pop(ENVELOPE_KWARG, None)
    seal = kwargs.pop(ENVELOPE_SIG_KWARG, None)
    envelope: dict = {}
    if enveloped:
        # Only an envelope BotTasks.start sealed for this bot and task is
        # trusted; anything else (unsigned, tampered, another task's, a rotated
        # key) refuses to run rather than run with no actor.
        if not verify_envelope_signature(
            raw_envelope,
            seal,
            purpose="task",
            binding={"bot": bot_name, "task": task_name},
        ):
            msg = f"Task {task_name!r} envelope failed its integrity check; not running it"
            raise PermissionError(msg)
        envelope = envelope_from_metadata(raw_envelope)
    bot = find_bot(bot_name, registry)
    if refusal := envelope_refusal(envelope, bot):
        # The actor it was queued for was removed or demoted, or the policy
        # changed: the task never runs, and its origin room is told.
        announce_refusal(bot, envelope, f"Task “{task_name}”: {refusal}")
        raise PermissionError(refusal)
    function = bot.tasks.get(task_name)
    if function is None:
        known = ", ".join(sorted(bot.tasks)) or "none"
        msg = f"{bot_name} has no task {task_name!r} (tasks: {known})"
        raise LookupError(msg)
    # The starting turn's privacy origin (bots.pools) restricts the task too,
    # and it runs on the pool and grant it was queued with, never wider.
    env_token = current_envelope.set(envelope or None)
    try:
        with (
            pools.origin_scope(
                [str(n) for n in carried if isinstance(n, str)], replace=True
            ),
            pools.policy_scope(policy if isinstance(policy, dict) else None),
        ):
            if inspect.iscoroutinefunction(function):
                return async_to_sync(function)(*args, **kwargs)
            return function(*args, **kwargs)
    finally:
        current_envelope.reset(env_token)


def thread_runner(bot: Bot, task_name: str, args: list, kwargs: dict) -> TaskHandle:
    future = _pool.submit(execute, bot.name, task_name, args, kwargs, bot.registry)
    return FutureHandle(future)


def _queued_by():
    """(session, user id) of the turn queueing work, if any. Runs the ORM."""
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.conversation.structured import current_call

    call = current_call.get()
    if call is None:
        return None, None
    session = ConversationSession.objects.filter(pk=call.session_id).first()
    return session, getattr(call, "user_id", None) or getattr(session, "user_id", None)


def _captured_policy(bot) -> dict:
    """``pools.capture_policy`` for the turn queueing work. It reads the
    database, so from async code (a coroutine tool) it runs on a worker
    thread with this context (the current call and origin) copied."""
    import asyncio
    import contextvars

    from django_ergo.bots import pools

    def capture():
        return pools.capture_policy(bot, *_queued_by())

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return capture()
    context = contextvars.copy_context()
    return _pool.submit(context.run, capture).result()


class BotTasks:
    """``ctx.tasks``: start a bot's ``@bot_task`` functions in the background."""

    def __init__(self, bot: Bot):
        self.bot = bot

    def _name(self, task: Callable | str) -> str:
        name = task if isinstance(task, str) else getattr(task, "__bot_task__", None)
        if not name or name not in self.bot.tasks:
            msg = f"{task!r} is not a @bot_task of {self.bot.name}"
            raise ValueError(msg)
        return name

    def start(self, task: Callable | str, *args, **kwargs) -> TaskHandle:
        forbid("start a background task")
        name = self._name(task)
        from django_ergo.bots import pools
        from django_ergo.bots.policy_review import _seal_envelope
        from django_ergo.bots.policy_review import active_turn_envelope

        # Unconditionally strip caller-supplied internal runtime kwargs before
        # conditionally attaching verified runtime-derived context.
        kwargs = {
            k: v
            for k, v in kwargs.items()
            if k
            not in (PRIVACY_KWARG, POLICY_KWARG, ENVELOPE_KWARG, ENVELOPE_SIG_KWARG)
        }
        if origin := pools.current_origin():
            # Persisted with the job, whichever runner (Celery) executes it.
            kwargs = {**kwargs, PRIVACY_KWARG: list(origin)}
        if policy := _captured_policy(self.bot):
            kwargs = {**kwargs, POLICY_KWARG: policy}
        if envelope := active_turn_envelope():
            # Sealed to this bot and task: execute() refuses anything else.
            kwargs = {
                **kwargs,
                ENVELOPE_KWARG: envelope,
                ENVELOPE_SIG_KWARG: _seal_envelope(
                    envelope,
                    purpose="task",
                    binding={"bot": self.bot.name, "task": name},
                ),
            }
        runner = api_settings.BOT_TASK_RUNNER
        if runner is None:
            return thread_runner(self.bot, name, list(args), kwargs)
        return runner(self.bot.name, name, list(args), kwargs)

    def run(
        self, task: Callable | str, *args, timeout: float | None = None, **kwargs
    ) -> Any:
        return self.start(task, *args, **kwargs).wait(timeout=timeout)
