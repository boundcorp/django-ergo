"""Scheduled bot messages, set per bot in bot.yaml.

    schedules:
      - name: weekly-meal-plan
        cron: "0 17 * * sun"            # minute hour day-of-month month day-of-week
        message: Propose next week's dinners with the meal-planning skill.
      - name: weekly-stats              # or an ordered list of actions:
        cron: "0 8 * * mon"
        actions:
          - run: tools/analytics.py:pull_stats    # a function in a .py file in the bot folder
            args: {days: 7}                       # (it may take ctx first: a ToolContext)
            stop_if_empty: true                   # nothing returned: skip the rest, quietly
          - prompt: "Summarize last week: {result}"   # {result}: the last run step's value
            to: {thread: "Stats {date:%b %d}"}
        to: main                        # main (default), a named chat, or a new thread:
        # to: {thread: "Reports {n}", in: main}   # {n} run number, {date:%b %d}, strftime codes
        users: [lee]                    # default: permissions.users, else everyone with a chat
                                        # (code-only schedules: once, as the first admin)
        enabled: true
        id: weekly-meal-plan            # stable identity (default: name); rename ``name`` freely
        aliases: [weekly meal plan]     # earlier keys (the old name) whose runs and threads this adopts
        continuity: true                # default false: list earlier runs' threads in each new one
        continuity_runs: 5              # how many (default 5, at most 20)

The cron fields are read in each person's timezone (their ``timezone``, else
the bot's ``timezone``, else Django's ``TIME_ZONE``). Fields take ``*``,
numbers, ``a-b`` ranges, ``*/n`` and ``a-b/n`` steps, comma lists, and day and
month names (``mon``, ``jan``); day-of-week 0 and 7 are Sunday. When both day
fields are restricted, either may match (as in cron).

``run_due(bots)`` (Ergonaut's Celery beat calls it every minute) claims each
due run with a ``ScheduleRun`` row per bot, schedule, person and minute (so
nothing runs twice) and runs its actions in order. A prompt goes to its chat
as a thread message with no sender, so it waits for a busy chat like any
other, and Telegram passes the reply on for a main chat. A run step calls a
function from the bot's Python files and is recorded as a ``BotJob``; if it
fails, the steps after it don't run. With ``stop_if_empty``, a run step that
returns nothing (``None``, an empty string, list or dict) ends the run there
too, as a success: an alert check posts only when it found something.

Identity and continuity: ``id`` is the schedule's stable key (default: its
name, so existing schedules keep theirs). ``name`` is what people see and may
change while ``id`` stays. Each thread a run creates records ``schedule_id``,
``schedule`` (the name then) and ``schedule_run`` in its metadata, and the
``ScheduleRun`` row records ``schedule_key``; these survive renames, and
``aliases`` lists earlier keys (an old name) so adding an ``id`` to an
existing schedule keeps its run history. A key or alias belongs to one
schedule per bot. At most one run per key, person and minute is claimed, and
threads stay linked after the schedule is disabled or removed from bot.yaml.
With ``continuity: true`` the prompt that opens a new thread ends with a
bounded list of this person's previous threads from the same schedule (newest
first, resolved ones included, the current run left out): title, time, state,
chat id and the first part of the latest compaction summary when one exists.
No model call is made. The bot reads any of them with the history tools,
which already cover all of the person's chats with the bot and nobody else's.
"""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any
from zoneinfo import ZoneInfo
from zoneinfo import ZoneInfoNotFoundError

from django_ergo.bots.admission_drain import sync_execution
from django_ergo.bots.schedule_workflow import WorkflowError
from django_ergo.bots.schedule_workflow import condition
from django_ergo.bots.schedule_workflow import condition_tree
from django_ergo.bots.schedule_workflow import safe_error
from django_ergo.bots.schedule_workflow import safe_json

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django_ergo.bots.runtime import Bot

logger = logging.getLogger(__name__)

MAX_WORKFLOW_STEPS = 100
DEFAULT_CONTINUITY_RUNS = 5
MAX_CONTINUITY_RUNS = 20
CONTINUITY_SUMMARY_CHARS = 400
CONTINUITY_MAX_CHARS = 6000
MAX_KEY_LENGTH = 100
KEY_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}")
BUILTIN_TABLE_STEPS = frozenset({"ergo.tables.query", "ergo.tables.aggregate"})
TABLE_QUERY_ARGS = frozenset(
    {
        "table",
        "filters",
        "exclude",
        "predicate",
        "order_by",
        "fields",
        "limit",
        "count_only",
        "offset",
    }
)
TABLE_AGGREGATE_ARGS = frozenset(
    {
        "table",
        "filters",
        "exclude",
        "predicate",
        "metrics",
        "group_by",
        "order_by",
        "limit",
    }
)

NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}  # fmt: skip
FIELDS = [
    ("minute", 0, 59),
    ("hour", 0, 23),
    ("day", 1, 31),
    ("month", 1, 12),
    ("weekday", 0, 7),
]


class ScheduleError(ValueError):
    pass


def _aliases(name: str, data: dict) -> tuple[str, ...]:
    raw = data.get("aliases") or []
    if not isinstance(raw, list) or not all(
        isinstance(a, str) and a.strip() and len(a.strip()) <= MAX_KEY_LENGTH
        for a in raw
    ):
        msg = f"schedule {name}: aliases must be a list of earlier ids or names"
        raise ScheduleError(msg)
    return tuple(dict.fromkeys(a.strip() for a in raw))


def _identity_options(name: str, data: dict) -> tuple[str, bool, int]:
    """A schedule's stable ``id`` (empty: the name), ``continuity`` and
    ``continuity_runs`` from its config."""
    key = str(data.get("id") or "").strip()
    if key and not KEY_PATTERN.fullmatch(key):
        msg = f"schedule {name}: id must be letters, digits, - _ . (at most 100)"
        raise ScheduleError(msg)
    continuity = data.get("continuity", False)
    if not isinstance(continuity, bool):
        msg = f"schedule {name}: continuity must be true or false"
        raise ScheduleError(msg)
    runs = data.get("continuity_runs", DEFAULT_CONTINUITY_RUNS)
    if (
        isinstance(runs, bool)
        or not isinstance(runs, int)
        or not 1 <= runs <= MAX_CONTINUITY_RUNS
    ):
        msg = f"schedule {name}: continuity_runs must be 1 to {MAX_CONTINUITY_RUNS}"
        raise ScheduleError(msg)
    return key, continuity, runs


def _value(text: str, low: int, high: int) -> int:
    number = NAMES.get(text.lower()) if not text.isdigit() else int(text)
    if number is None or not low <= number <= high:
        msg = f"{text!r} is not between {low} and {high}"
        raise ScheduleError(msg)
    return number


def _field(text: str, low: int, high: int) -> frozenset[int]:
    values: set[int] = set()
    for part in text.split(","):
        body, _, step_text = part.partition("/")
        step = int(step_text) if step_text else 1
        if step < 1:
            msg = f"bad step in {part!r}"
            raise ScheduleError(msg)
        if body == "*":
            start, end = low, high
        elif "-" in body:
            first, last = body.split("-", 1)
            start, end = _value(first, low, high), _value(last, low, high)
        else:
            start = _value(body, low, high)
            end = high if step_text else start
        if start > end:
            msg = f"{part!r} runs backwards"
            raise ScheduleError(msg)
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class Cron:
    expression: str
    minute: frozenset[int]
    hour: frozenset[int]
    day: frozenset[int]
    month: frozenset[int]
    weekday: frozenset[int]
    day_restricted: bool
    weekday_restricted: bool

    @classmethod
    def parse(cls, expression: str) -> Cron:
        parts = expression.split()
        if len(parts) != len(FIELDS):
            msg = f"cron needs 5 fields (minute hour day month weekday), got {expression!r}"
            raise ScheduleError(msg)
        values = {
            name: _field(text, low, high)
            for text, (name, low, high) in zip(parts, FIELDS, strict=True)
        }
        weekday = frozenset(0 if d == 7 else d for d in values.pop("weekday"))  # noqa: PLR2004
        return cls(
            expression=expression,
            weekday=weekday,
            day_restricted=parts[2] != "*",
            weekday_restricted=parts[4] != "*",
            **values,
        )

    def matches(self, moment: datetime) -> bool:
        return (
            moment.minute in self.minute
            and moment.hour in self.hour
            and moment.month in self.month
            and self.day_matches(moment)
        )

    def day_matches(self, moment: datetime) -> bool:
        day_ok = moment.day in self.day
        weekday_ok = (moment.isoweekday() % 7) in self.weekday
        if self.day_restricted and self.weekday_restricted:
            return day_ok or weekday_ok
        return day_ok and weekday_ok

    def next_after(self, moment: datetime, limit_days: int = 400) -> datetime | None:
        """The next matching minute after ``moment`` (in its timezone), within ``limit_days``."""
        current = moment.replace(second=0, microsecond=0) + timedelta(minutes=1)
        end = current + timedelta(days=limit_days)
        while current < end:
            if current.month not in self.month:
                first = current.replace(day=1, hour=0, minute=0)
                current = (first + timedelta(days=32)).replace(day=1)
            elif not self.day_matches(current):
                current = current.replace(hour=0, minute=0) + timedelta(days=1)
            elif current.hour not in self.hour:
                current = current.replace(minute=0) + timedelta(hours=1)
            elif current.minute not in self.minute:
                current += timedelta(minutes=1)
            else:
                return current
        return None


@dataclass(frozen=True)
class Action:
    """One step of a schedule: send a prompt to a chat, or run a function."""

    kind: str  # "prompt" or "run"
    message: str = ""  # prompt: may use {result}, the previous step's result
    to: str = "main"  # prompt: main, a named chat, or "thread"
    thread_title: str = ""  # prompt to a new thread: its title template
    thread_in: str = "main"  # ...and the chat it hangs under
    path: str = ""  # run: a .py file in the bot folder
    function: str = ""  # run: the function in it
    args: dict = field(default_factory=dict)  # run: keyword arguments
    stop_if_empty: bool = False  # run: an empty result ends the run, quietly
    save_as: str = ""
    expression: str = ""
    llm: bool = True

    def title_for(self, moment: datetime, run_number: int) -> str:
        """A new thread's title: ``{n}`` is the run number, ``{date:...}`` and
        strftime codes format the run's local time."""
        try:
            title = self.thread_title.format(n=run_number, date=moment)
            return moment.strftime(title)
        except (KeyError, IndexError, ValueError):
            return f"{self.thread_title} {run_number}"

    @classmethod
    def prompt(cls, name: str, message: str, target, *, llm: bool = True) -> Action:
        target = target or "main"
        thread_title, thread_in = "", "main"
        if isinstance(target, dict):
            thread_title = str(target.get("thread") or "").strip()
            thread_in = str(target.get("in") or "main")
            if not thread_title:
                msg = f"schedule {name}: to: {{thread: ...}} needs a title template"
                raise ScheduleError(msg)
            to = "thread"
        elif str(target) == "new":  # the older spelling: a dated thread per run
            to, thread_title = "thread", f"{name} %b %d"
        else:
            to = "main" if str(target) == "root" else str(target)
        return cls(
            "prompt",
            message=message,
            to=to,
            thread_title=thread_title,
            thread_in="main" if thread_in == "root" else thread_in,
            llm=llm,
        )

    @classmethod
    def run(cls, name: str, spec: str, args, *, stop_if_empty=False) -> Action:
        path, _, function = str(spec).partition(":")
        if (
            not path.endswith(".py")
            or not function
            or path.startswith(("/", ".."))
            or "/../" in path
        ):
            msg = f"schedule {name}: run must be <file.py in the bot folder>:<function>, got {spec!r}"
            raise ScheduleError(msg)
        if args is not None and not isinstance(args, dict):
            msg = f"schedule {name}: args must be a mapping"
            raise ScheduleError(msg)
        return cls(
            "run",
            path=path,
            function=function,
            args=dict(args or {}),
            stop_if_empty=bool(stop_if_empty),
        )

    @property
    def chats(self) -> set[str]:
        """The chats this step needs to exist."""
        if self.kind != "prompt":
            return set()
        return {self.thread_in} if self.to == "thread" else {self.to}


@dataclass(frozen=True)
class Schedule:
    name: str
    cron: Cron
    actions: tuple[Action, ...]
    users: tuple[str, ...] = field(default_factory=tuple)
    enabled: bool = True
    timezone: str = ""
    id: str = ""  # stable identity; defaults to the name
    aliases: tuple[str, ...] = ()  # earlier keys whose history this schedule adopts
    continuity: bool = False
    continuity_runs: int = DEFAULT_CONTINUITY_RUNS
    allow_self_resolve: bool = False

    @property
    def key(self) -> str:
        return self.id or self.name

    @property
    def keys(self) -> tuple[str, ...]:
        """Its key, then earlier keys it answers to."""
        return tuple(dict.fromkeys((self.key, *self.aliases)))

    @classmethod
    def from_config(cls, data: dict) -> Schedule:  # noqa: C901, PLR0912 — mutually exclusive schedule formats
        if not isinstance(data, dict):
            msg = "each schedule needs name, cron and actions (or a message)"
            raise ScheduleError(msg)
        name = str(data.get("name") or "").strip()
        if not name or not data.get("cron"):
            msg = f"schedule {name or '?'} needs name, cron and message"
            raise ScheduleError(msg)
        workflow = data.get("workflow") is not None
        if workflow and ("actions" in data or "message" in data):
            msg = "workflow cannot be combined with actions or message"
            raise ScheduleError(msg)
        if workflow:
            items = data["workflow"]
            if (
                not isinstance(items, list)
                or not items
                or len(items) > MAX_WORKFLOW_STEPS
            ):
                msg = "workflow must be a non-empty list of at most 100 steps"
                raise ScheduleError(msg)
            actions = [cls._workflow_action(name, item) for item in items]
            names = [action.save_as for action in actions if action.save_as]
            if len(names) != len(set(names)):
                msg = "workflow save_as names must be unique"
                raise ScheduleError(msg)
        elif data.get("actions") is not None:
            items = data["actions"]
            if not isinstance(items, list) or not items:
                msg = f"schedule {name}: actions must be a non-empty list"
                raise ScheduleError(msg)
            actions = [cls._action(name, item) for item in items]
        else:
            message = str(data.get("message") or "").strip()
            if not message:
                msg = f"schedule {name} needs name, cron and message"
                raise ScheduleError(msg)
            actions = [Action.prompt(name, message, data.get("to"))]
        tz = str(data.get("timezone") or "")
        if tz:
            try:
                ZoneInfo(tz)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                msg = "schedule timezone must be a valid IANA timezone"
                raise ScheduleError(msg) from exc
        key, continuity, runs = _identity_options(name, data)
        allow_self_resolve = data.get("allow_self_resolve", False)
        if not isinstance(allow_self_resolve, bool):
            msg = f"schedule {name}: allow_self_resolve must be true or false"
            raise ScheduleError(msg)
        return cls(
            id=key or name,
            aliases=_aliases(name, data),
            continuity=continuity,
            continuity_runs=runs,
            allow_self_resolve=allow_self_resolve,
            name=name,
            cron=Cron.parse(str(data["cron"])),
            actions=tuple(actions),
            users=tuple(str(u) for u in data.get("users") or []),
            enabled=bool(data.get("enabled", True)),
            timezone=tz,
        )

    @staticmethod
    def _action(name: str, item) -> Action:
        if not isinstance(item, dict):
            msg = f"schedule {name}: each action is {{prompt: ...}} or {{run: ...}}"
            raise ScheduleError(msg)
        if "prompt" in item:
            message = str(item.get("prompt") or "").strip()
            if not message:
                msg = f"schedule {name}: a prompt action needs text"
                raise ScheduleError(msg)
            return Action.prompt(name, message, item.get("to"))
        if "run" in item:
            return Action.run(
                name,
                item["run"],
                item.get("args"),
                stop_if_empty=item.get("stop_if_empty", False),
            )
        msg = f"schedule {name}: each action is {{prompt: ...}} or {{run: ...}}"
        raise ScheduleError(msg)

    @staticmethod
    def _workflow_action(name: str, item) -> Action:
        if (
            not isinstance(item, dict)
            or sum(key in item for key in ("python", "if", "prompt")) != 1
        ):
            msg = "each workflow step needs exactly one of python, if, prompt"
            raise ScheduleError(msg)
        if "if" in item:
            expression = item["if"]
            try:
                condition_tree(expression)
            except WorkflowError as exc:
                raise ScheduleError(str(exc)) from exc
            return Action("if", expression=expression)
        if "prompt" in item:
            if not isinstance(item.get("llm", True), bool):
                msg = "workflow prompt llm must be true or false"
                raise ScheduleError(msg)
            message = str(item["prompt"] or "").strip()
            if not message:
                msg = "workflow prompt needs text"
                raise ScheduleError(msg)
            return Action.prompt(
                name, message, item.get("to"), llm=item.get("llm", True)
            )
        return Schedule._workflow_python_action(name, item)

    @staticmethod
    def _workflow_python_action(name: str, item: dict) -> Action:
        spec = str(item["python"])
        save_as = str(item.get("save_as") or "")
        if save_as and (
            not save_as.isascii()
            or not save_as.isidentifier()
            or save_as.startswith("_")
            or save_as in {"bot", "user", "run", "result", "date", "n"}
        ):
            msg = "save_as needs a public, non-reserved identifier"
            raise ScheduleError(msg)
        args = item.get("args", {})
        if not isinstance(args, dict):
            msg = "workflow python args must be a mapping"
            raise ScheduleError(msg)
        if spec == "ergo.models.check_available":
            return Action("python", function=spec, save_as=save_as, args=dict(args))
        if spec in BUILTIN_TABLE_STEPS:
            return Action(
                "python",
                function=spec,
                save_as=save_as,
                args=_validate_builtin_table_args(spec, args, ScheduleError),
            )
        parsed = Action.run(name, spec, args)
        return Action(
            "python",
            path=parsed.path,
            function=parsed.function,
            save_as=save_as,
            args=parsed.args,
        )


def people_for(bot: Bot, schedule: Schedule) -> list:
    """Who a schedule runs for: its users, else the bot's allowed users, else
    everyone with a chat with the bot. A schedule of only ``run`` steps (code,
    no chat) with no users runs once, as the first admin."""
    from django.contrib.auth import get_user_model

    users = get_user_model().objects.filter(is_active=True)
    names = list(schedule.users) or list(bot.definition.allowed_users)
    if names:
        return list(users.filter(username__in=names))
    if all(action.kind != "prompt" for action in schedule.actions):
        return list(users.filter(is_superuser=True).order_by("pk")[:1])
    return list(users.filter(conversation_sessions__bot_name=bot.name).distinct())


def local_now(
    bot: Bot, user, now: datetime, schedule: Schedule | None = None
) -> datetime:
    from django_ergo.bots.tools import ToolContext

    if schedule and schedule.timezone:
        return now.astimezone(ZoneInfo(schedule.timezone))
    return now.astimezone(ToolContext(bot=bot, user=user).timezone)


def run_due(bots: Iterable[Bot], now: datetime | None = None) -> list[str]:
    """Start every schedule due this minute. Returns "bot/schedule/user" for each run.

    Each run is claimed with a ``ScheduleRun`` row, then handed to
    ``DJANGO_ERGO["SCHEDULE_RUNNER"]`` (Ergonaut queues a Celery task), or run
    here and now by default.
    """
    from django.db import IntegrityError
    from django.utils import timezone

    from django_ergo.conversation.models import ScheduleRun
    from django_ergo.settings import api_settings

    now = (now or timezone.now()).replace(second=0, microsecond=0)
    runner = api_settings.SCHEDULE_RUNNER or run_actions
    ran = []
    for bot in bots:
        for schedule in bot.definition.schedules:
            if not schedule.enabled:
                continue
            for user in people_for(bot, schedule):
                moment = local_now(bot, user, now, schedule)
                if not schedule.cron.matches(moment):
                    continue
                if ScheduleRun.objects.filter(
                    bot_name=bot.name,
                    user=user,
                    minute=now,
                    schedule_key__in=schedule.keys,
                ).exists():
                    continue  # this identity already ran this minute (maybe under an old key)
                try:
                    run = ScheduleRun.objects.create(
                        bot_name=bot.name,
                        schedule=schedule.name,
                        schedule_key=schedule.key,
                        user=user,
                        minute=now,
                    )
                except IntegrityError:
                    continue  # already ran this minute (another beat, a retry)
                try:
                    runner(run.pk)
                except Exception as exc:  # noqa: BLE001 — audit failures from configured runners
                    _fail_run(run, bot, safe_error(exc))
                    continue
                ran.append(f"{bot.name}/{schedule.name}/{user.get_username()}")
    return ran


# Keep claiming, ordered execution and audit transitions in one lifecycle.
@sync_execution(wait=True, inherit=True)
def run_actions(run_id: int, registry=None) -> None:  # noqa: C901, PLR0912, PLR0915
    """Claim and audit a run once, including deliveries and quiet stops."""
    from django.utils import timezone

    from django_ergo.bots.background import find_bot
    from django_ergo.conversation.models import ScheduleRun

    if not ScheduleRun.objects.filter(pk=run_id, status="pending").update(
        status="in_progress", started_at=timezone.now()
    ):
        return
    run = ScheduleRun.objects.select_related("user").get(pk=run_id)
    bot = None
    try:
        bot = find_bot(run.bot_name, registry)
        schedule = find_schedule(bot, run)
        if schedule is None:
            msg = "schedule no longer exists"
            raise ScheduleError(msg)  # noqa: TRY301 — missing schedules must fail the claimed run
        moment = local_now(bot, run.user, run.minute, schedule)
        result: Any = None
        values = {}
        for step, action in enumerate(schedule.actions, start=1):
            audit = {
                "step": step,
                "kind": action.kind,
                "status": "in_progress",
                "started_at": timezone.now().isoformat(),
            }
            if action.kind in {"run", "python"}:
                audit["target"] = (
                    f"{action.path}:{action.function}"
                    if action.path
                    else action.function
                )
                if action.save_as:
                    audit["save_as"] = action.save_as
            if action.kind == "if":
                audit["expression"] = action.expression
            if action.kind == "prompt":
                audit.update(to=action.to, llm=action.llm)
            run.steps.append(audit)
            run.save(update_fields=["steps"])
            stop = False
            try:
                if action.kind == "run":
                    job = run_code(
                        bot,
                        action,
                        run.user,
                        name=f"schedule {schedule.name}, step {step}",
                    )
                    audit["job"] = str(job.pk)
                    if job.status != "completed":
                        msg = "legacy job failed"
                        raise WorkflowError(msg)  # noqa: TRY301 — record the failed step before failing the run
                    result = job.result
                    stop = action.stop_if_empty and result in (None, "", [], {})
                    audit["result"] = result
                elif action.kind == "python":
                    from django_ergo.bots.tools import BotContext

                    before_vars = deepcopy(values)
                    context = BotContext(
                        bot=bot,
                        user=run.user,
                        run=run,
                        result=deepcopy(result),
                        vars=deepcopy(values),
                        steps=deepcopy(run.steps),
                        params=dict(action.args),
                    )
                    result = _run_python(bot, action, context)
                    _sync_workflow_vars(values, before_vars, context.vars)
                    audit["result"] = result
                    if action.save_as:
                        values[action.save_as] = result
                elif action.kind == "if":
                    audit["result"] = condition(action.expression, values)
                    stop = not audit["result"]
                else:
                    audit["result"] = _send_prompt(
                        bot, action, run, moment, result, values, schedule
                    )
                audit["status"] = "completed"
            except Exception as exc:
                audit.update(status="failed", error=safe_error(exc))
                raise
            finally:
                audit["completed_at"] = timezone.now().isoformat()
                run.save(update_fields=["steps"])
            if stop:
                run.status = "noop"
                break
        else:
            run.status = "completed"
        run.completed_at = timezone.now()
        run.save(update_fields=["status", "completed_at"])
    except Exception as exc:  # noqa: BLE001 — audit failures from arbitrary workflow steps
        _fail_run(run, bot, safe_error(exc))


def find_schedule(bot: Bot, run) -> Schedule | None:
    """The configured schedule a run was claimed for: by its stable key or an
    alias of it (so a rename between claim and run still finds it). Only a run
    with no key at all (from before keys existed) falls back to the name; a run
    whose key is gone fails rather than run a replacement."""
    schedules = bot.definition.schedules
    if run.schedule_key:
        return next((s for s in schedules if run.schedule_key in s.keys), None)
    return next((s for s in schedules if run.schedule in s.keys), None)


def previous_runs(bot: Bot, run, keys, limit: int, exclude=()) -> list:
    """This person's earlier threads of a schedule (any of its ``keys``), newest first.

    Scoped to the bot and the run's user, whatever the thread's state
    (resolved and archived ones included). Threads from before keys existed
    carry only the schedule's name, which was then its key.
    """
    from django.db.models import Q

    keys = list(keys)
    linked = Q(metadata__schedule_id__in=keys) | Q(
        metadata__schedule_id__isnull=True, metadata__schedule__in=keys
    )
    return list(
        bot.sessions(run.user)
        .filter(linked)
        .exclude(pk__in=list(exclude))
        # (a bare exclude() would also drop rows without the key: NULL != 5)
        .filter(
            ~Q(metadata__has_key="schedule_run") | ~Q(metadata__schedule_run=run.pk)
        )
        .order_by("-created_at")[:limit]
    )


def continuity_text(bot: Bot, run, schedule: Schedule, exclude=()) -> str:
    """The bounded "earlier runs" block for a continuity schedule's new thread
    ("" when there are none). Reads only stored rows; no model call."""
    from django_ergo.conversation import roles
    from django_ergo.conversation.models import ConversationCompaction

    sessions = previous_runs(
        bot, run, schedule.keys, schedule.continuity_runs, exclude=exclude
    )
    if not sessions:
        return ""
    lines = [
        f"Earlier runs of this schedule ({schedule.name}), newest first. Read one "
        "with the chat history tools, using its chat id:"
    ]
    for session in sessions:
        summary = (
            ConversationCompaction.objects.filter(session=session)
            .order_by("-upto_sequence")
            .values_list("summary", flat=True)
            .first()
        )
        state = "resolved" if session.status == "completed" else session.status
        line = (
            f"- {roles.title(session)} ({session.created_at:%Y-%m-%d %H:%M} UTC, "
            f"{state}) chat id {session.pk}, link /s/{session.pk}"
        )
        text = " ".join((summary or "").split())
        if text:
            if len(text) > CONTINUITY_SUMMARY_CHARS:
                text = text[: CONTINUITY_SUMMARY_CHARS - 1] + "…"
            line += f"\n  summary: {text}"
        if sum(len(item) + 1 for item in lines) + len(line) > CONTINUITY_MAX_CHARS:
            break
        lines.append(line)
    return "\n".join(lines)


def _validate_builtin_table_args(  # noqa: C901, PLR0912
    spec: str, args: dict, error_cls: type[Exception]
) -> dict:
    """Validate built-in table step argument names and shapes."""
    allowed = TABLE_QUERY_ARGS if spec == "ergo.tables.query" else TABLE_AGGREGATE_ARGS
    unknown = set(args) - allowed
    if unknown:
        msg = f"{spec} got unexpected args: {', '.join(sorted(unknown))}"
        raise error_cls(msg)
    table = args.get("table")
    if not isinstance(table, str) or not table.strip():
        msg = f"{spec} requires a non-empty string 'table'"
        raise error_cls(msg)
    for key in ("filters", "exclude", "predicate"):
        if key in args and args[key] is not None and not isinstance(args[key], dict):
            msg = f"{spec} '{key}' must be a mapping"
            raise error_cls(msg)
    for key in ("order_by", "fields", "group_by"):
        if key in allowed and key in args and args[key] is not None:
            val = args[key]
            if not isinstance(val, list) or not all(
                isinstance(item, str) for item in val
            ):
                msg = f"{spec} '{key}' must be a list of strings"
                raise error_cls(msg)
            if key == "fields" and not val:
                msg = f"{spec} 'fields' must not be empty"
                raise error_cls(msg)
    for key in ("limit", "offset"):
        if key in allowed and key in args:
            val = args[key]
            if isinstance(val, bool) or not isinstance(val, int):
                msg = f"{spec} '{key}' must be an integer"
                raise error_cls(msg)
    if (
        "count_only" in allowed
        and "count_only" in args
        and not isinstance(args["count_only"], bool)
    ):
        msg = f"{spec} 'count_only' must be a boolean"
        raise error_cls(msg)
    if spec == "ergo.tables.aggregate":
        metrics = args.get("metrics")
        if not isinstance(metrics, dict) or not metrics:
            msg = "ergo.tables.aggregate requires a non-empty mapping 'metrics'"
            raise error_cls(msg)
        if args.get("order_by") is not None and not args.get("group_by"):
            msg = "ergo.tables.aggregate 'order_by' requires non-empty 'group_by'"
            raise error_cls(msg)
    return dict(args)


def _run_tables_query(context: dict, **args) -> dict:
    from django_ergo.bots.table_query import query as run_query

    validated = _validate_builtin_table_args("ergo.tables.query", args, WorkflowError)
    bot = context.get("bot")
    if bot is None:
        msg = "ergo.tables.query requires a bot in context"
        raise WorkflowError(msg)
    try:
        model = bot.table(validated["table"])
        result = run_query(
            model,
            filters=validated.get("filters"),
            order_by=validated.get("order_by"),
            limit=validated.get("limit", 20),
            count_only=validated.get("count_only", False),
            fields=validated.get("fields"),
            offset=validated.get("offset", 0),
            exclude=validated.get("exclude"),
            predicate=validated.get("predicate"),
        )
    except (LookupError, ValueError) as exc:
        raise WorkflowError(str(exc)) from exc
    if validated.get("count_only", False):
        return {
            "count": result["count"],
            "rows": [],
            "has_more": False,
            "next_offset": None,
        }
    return result


def _run_tables_aggregate(context: dict, **args) -> dict:
    from django_ergo.bots.table_query import aggregate as run_aggregate

    validated = _validate_builtin_table_args(
        "ergo.tables.aggregate", args, WorkflowError
    )
    bot = context.get("bot")
    if bot is None:
        msg = "ergo.tables.aggregate requires a bot in context"
        raise WorkflowError(msg)
    try:
        model = bot.table(validated["table"])
        return run_aggregate(
            model,
            metrics=validated["metrics"],
            group_by=validated.get("group_by"),
            filters=validated.get("filters"),
            exclude=validated.get("exclude"),
            predicate=validated.get("predicate"),
            limit=validated.get("limit", 100),
            order_by=validated.get("order_by"),
        )
    except (LookupError, ValueError) as exc:
        raise WorkflowError(str(exc)) from exc


BUILTIN_PYTHON_STEPS = {
    "ergo.tables.query": _run_tables_query,
    "ergo.tables.aggregate": _run_tables_aggregate,
}


def _sync_workflow_vars(
    values: dict[str, Any], before: dict[str, Any], after: dict[str, Any]
) -> None:
    """Propagate JSON-safe workflow variables written to ``ctx`` across steps."""
    for removed in set(before) - set(after):
        values.pop(removed, None)
    for key, val in after.items():
        if key in before and val == before[key]:
            continue
        try:
            values[key] = safe_json(val)
        except WorkflowError:
            continue


def _run_python(bot, action, context):
    from collections.abc import Mapping

    from django_ergo.bots.tools import BotContext

    if not isinstance(context, BotContext) and isinstance(context, Mapping):
        context = BotContext.from_mapping(context, bot=bot)
    if action.function == "ergo.models.check_available" and not action.path:
        from django_ergo.bots.model_catalog import check_available

        function = check_available
    elif not action.path and action.function in BUILTIN_PYTHON_STEPS:
        function = BUILTIN_PYTHON_STEPS[action.function]
    else:
        function = getattr(bot.code(action.path), action.function, None)
        if not callable(function):
            msg = "python step function does not exist"
            raise WorkflowError(msg)
    return safe_json(_await_value(function(context, **action.args)))


def _await_value(value):
    import inspect

    if inspect.isawaitable(value):
        from asgiref.sync import async_to_sync

        async def wait():
            return await value

        return async_to_sync(wait)()
    return value


def _fail_run(run, bot, error):
    from django.utils import timezone

    run.status, run.error, run.completed_at = "failed", error, timezone.now()
    run.save(update_fields=["status", "error", "completed_at"])
    if bot is None:
        return
    try:
        _send_prompt(
            bot,
            Action.prompt(
                run.schedule,
                f"Schedule {run.schedule} failed. {error}",
                "main",
                llm=False,
            ),
            run,
            run.minute,
            None,
        )
    except Exception:  # noqa: BLE001 — failure reporting must not replace the audited error
        # Do not leak a second exception while reporting the first.
        logger.warning(
            "Could not deliver failure notification for schedule run %s", run.pk
        )


@sync_execution(wait=True, inherit=True)
def run_code(bot: Bot, action: Action, user, *, name: str):
    """Run a function from the bot's Python files, recorded as a BotJob."""
    import inspect

    from django.utils import timezone

    from django_ergo.bots.tools import ToolContext
    from django_ergo.conversation.models import BotJob

    job = BotJob.objects.create(
        bot_name=bot.name,
        name=name,
        target=f"{action.path}:{action.function}",
        args=safe_json(action.args),
        user=user,
        status="in_progress",
        started_at=timezone.now(),
    )
    try:
        function = getattr(bot.code(action.path), action.function, None)
        if not callable(function):
            msg = f"{action.path} has no function {action.function!r}"
            raise LookupError(msg)  # noqa: TRY301, TRY004
        params = list(inspect.signature(function).parameters)
        args = dict(action.args)
        if params and params[0] == "ctx":
            value = function(ToolContext(bot=bot, user=user, params=dict(args)), **args)
        else:
            value = function(**args)
        value = _await_value(value)
        from django_ergo.bots.workers import jsonable

        job.status, job.result = "completed", safe_json(jsonable(value))
    except Exception as exc:  # noqa: BLE001 — recorded without exception values
        job.status, job.error = "failed", safe_error(exc)
        job.traceback = job.error
    job.completed_at = timezone.now()
    job.save()
    return job


def _send_prompt(  # noqa: PLR0913
    bot: Bot, action: Action, run, moment, result, values=None, schedule=None
) -> dict:
    import json

    from asgiref.sync import async_to_sync

    from django_ergo.bots import messaging
    from django_ergo.conversation.models import ScheduleRun

    user = run.user
    if action.to == "thread":
        parent = async_to_sync(bot.chat_session)(user, action.thread_in)
        runs = ScheduleRun.objects.filter(
            bot_name=bot.name, schedule=run.schedule, user=user
        ).count()
        session = async_to_sync(bot.create_session)(
            user,
            parent=parent,
            title=action.title_for(moment, runs),
            metadata={
                "schedule": run.schedule,
                "schedule_id": run.schedule_key or run.schedule,
                "schedule_run": run.pk,
                "allow_self_resolve": schedule.allow_self_resolve
                if schedule
                else False,
            },
        )
    else:
        session = async_to_sync(bot.chat_session)(user, action.to)
    # Literal replacements do not evaluate attribute/index/format expressions,
    # and do not reinterpret braces in JSON results or user-authored text.
    replacements = {
        "{result}": result if isinstance(result, str) else json.dumps(result, indent=2),
        **{
            f"{{{name}}}": json.dumps(value, indent=2)
            for name, value in (values or {}).items()
        },
    }
    import re

    text = re.sub(
        r"\{([A-Za-z][A-Za-z0-9_]*)\}",
        lambda match: replacements.get(match.group(0), match.group(0)),
        action.message,
    )
    if (
        schedule is not None
        and schedule.continuity
        and action.llm
        and action.to == "thread"
    ):
        earlier = continuity_text(bot, run, schedule, exclude=[session.pk])
        if earlier:
            text = f"{text}\n\n{earlier}"
    if not action.llm:
        from django_ergo.conversation.identity import system_identity
        from django_ergo.conversation.messages import add_message

        message = async_to_sync(add_message)(
            session,
            "assistant",
            [{"block_type": "text", "text": text}],
            author=system_identity(
                f"schedule:{run.schedule}", f"Schedule: {run.schedule}"
            ),
            provenance={"kind": "event"},
        )
    else:
        message = messaging.send_event(
            session,
            text,
            source=f"schedule:{run.schedule}",
            source_label=f"Schedule: {run.schedule}",
            registry=bot.registry,
            metadata={"schedule": run.schedule},
        )
    return {"session": str(session.pk), "message": str(message.pk)}
