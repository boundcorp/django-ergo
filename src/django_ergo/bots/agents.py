"""Agents: coding agents (Codex, Claude Code, omp) a bot starts on a task and hears back from.

An agent runs a CLI on a subscription, never an API key, somewhere an
**agent manager** can reach: an Orca host or a local job folder
(``plugins.local_shell``) today, later a host over ssh. A manager is a small class a plugin returns from
``BotPlugin.agent_managers()``::

    class MyManager(AgentManager):
        name = "mine"
        agents = ("codex", "claude")

        def start(self, ctx, spec): ...           # launch it; return a JSON handle
        def check(self, ctx, handle): ...         # one look: an AgentCheck
        def reply(self, ctx, handle, question_id, text): ...
        def stop(self, handle): ...               # optional
        def log(self, worker, handle): ...        # optional, the full recent output

``start(ctx, spec)`` here picks the agent for a tier (``bots.routing.pick_agent``),
asks the manager to launch it, and starts a polling Worker (``agent:<manager>``)
that calls ``check`` until the agent is done. Questions the agent asks reach the
chat as messages, answered with ``ergo_agent_reply``; its report is the worker's
result. The ``agents`` skill holds the tools: ``ergo_agent_start``,
``ergo_agent_reply`` and ``ergo_agent_stop``.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

from django_ergo.bots.admission_drain import sync_execution
from django_ergo.bots.plain_text import check_spacing
from django_ergo.conversation.budget import forbid

if TYPE_CHECKING:
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.tools import ToolContext
    from django_ergo.bots.workers import WorkerContext
    from django_ergo.conversation.models import Worker

POLL_SECONDS = 120
STATUSES = ("running", "done", "failed")
# Look sooner right after launch, so an agent stuck at a trust dialog or one that
# exited at once fails within seconds (``AgentManager.check`` decides).
START_PROBE_SECONDS = 30


@dataclass
class AgentSpec:
    """What to start: the brief, where, and which agent on which model."""

    brief: str
    workspace: str
    agent: str = ""
    model: str = ""
    effort: str = ""
    title: str = ""
    tier: str = ""
    authority_message_id: str = ""
    supersedes_worker_id: str = ""
    launch_key: str = ""
    # Set by bots.pools for a metered route: the one provider key and model the
    # launched process may use (a manager that can't enforce it refuses).
    confinement: dict | None = None
    selection_kind: str = ""
    selection_reason: str = ""
    reuse_worker_id: str = ""


SELECTION_KINDS = frozenset({"user_pin", "capability", "continuation"})


EFFORT_ORDER = ("none", "low", "medium", "high", "xhigh", "max")


def effort_rank(effort: str) -> int:
    """Order of reasoning efforts; an unknown name ranks lowest (never an upgrade)."""
    return EFFORT_ORDER.index(effort) if effort in EFFORT_ORDER else -1


def explicit_gpt(agent: str, model: str) -> bool:
    """A forced OpenAI/GPT coding route, whichever CLI would run it."""
    lowered = (model or "").lower()
    return (
        agent == "codex"
        or "gpt-" in lowered
        or lowered.partition("/")[0] in {"openai", "openai-codex"}
    )


def authority_reference(ctx, message_id):
    """Resolve direct authenticated owner messages in the current chat only."""
    if not message_id:
        return None
    from uuid import UUID

    from django_ergo.conversation.models import SessionMessage

    try:
        message_id = UUID(str(message_id))
    except (ValueError, TypeError, AttributeError) as exc:
        msg = "Invalid authority message reference"
        raise ValueError(msg) from exc
    message = SessionMessage.objects.filter(
        pk=message_id, session=ctx.session, role="user"
    ).first()
    author = (message.author or {}) if message else {}
    if (
        not message
        or author.get("kind") != "django_user"
        or author.get("ref") != str(ctx.session.user_id)
        or author.get("authenticated_by") != "ergonaut_session"
        or message.provenance
    ):
        msg = "Authority reference must name an authenticated user message in this chat"
        raise ValueError(msg)
    return {
        "message_id": str(message.pk),
        "session_id": str(ctx.session.pk),
        "verification": "authenticated_session_author",
        "authorization": "not_evaluated",
    }


def superseded_worker_reference(ctx, worker_id):
    """Resolve a previous Orca worker belonging to this chat."""
    if not worker_id:
        return None
    from uuid import UUID

    from django_ergo.conversation.models import Worker

    try:
        worker_id = UUID(str(worker_id))
    except (ValueError, TypeError, AttributeError) as exc:
        msg = "Invalid superseded worker reference"
        raise ValueError(msg) from exc
    worker = Worker.objects.filter(
        pk=worker_id, session=ctx.session, bot_name=ctx.bot.name, function="agent:orca"
    ).first()
    if not worker:
        msg = "Superseded worker must be an Orca agent in this chat"
        raise ValueError(msg)
    return str(worker.pk)


@dataclass
class AgentQuestion:
    """Something the agent asked; ``id`` is what ``reply`` answers."""

    id: str
    body: str
    subject: str = ""
    kind: str = "question"  # or "escalation"
    reply_supported: bool = True
    action: str = ""


@dataclass
class AgentCheck:
    """One look at a running agent."""

    status: str = "running"  # running, done or failed
    progress: str = ""
    report: Any = None  # the result when done (text or JSON)
    error: str = ""  # why, when failed
    questions: list[AgentQuestion] = field(default_factory=list)


class AgentManager:
    """Runs coding agents somewhere. Subclass it in a plugin (``agent_managers``)."""

    name: str = ""
    # The agents it can run; empty means any.
    agents: tuple[str, ...] = ()
    default_agent: str = "codex"
    # Whether starting, answering or stopping an agent asks the user first.
    requires_approval: bool = True
    poll_seconds: float = POLL_SECONDS
    # Where agents run, for the model ("Orca worktrees on devbox").
    where: str = ""
    # Metered (API-billed) pool routes launch only on a manager that declares
    # BOTH of these, and none does today, so metered coding is refused:
    # - ``metered_confinement``: ``start`` holds the process to exactly one
    #   provider key and model (``AgentSpec.confinement``: scrubbed
    #   environment, explicit model flags, no CLI fallback);
    # - ``metered_spend_bound``: the total spend of one launch (every turn,
    #   retry and child process) is enforced, not just reserved. A ledger
    #   reservation alone doesn't cap a multi-turn CLI run.
    metered_confinement: bool = False
    metered_spend_bound: bool = False

    def available(self, ctx: ToolContext) -> bool:
        """Whether this chat may use it."""
        return True

    def routing_providers(self, ctx: ToolContext, spec: AgentSpec):
        """Validate a request before side effects; restrict routing for this manager."""
        return ctx.bot.providers

    def start(self, ctx: ToolContext, spec: AgentSpec) -> dict:
        """Launch the agent; return a JSON handle that ``check`` and ``reply`` take."""
        raise NotImplementedError

    def check(self, ctx: WorkerContext, handle: dict) -> AgentCheck:
        """One look at the agent. It may use ``ctx.activity`` and ``ctx.state``."""
        raise NotImplementedError

    def checkpoint(self, ctx: WorkerContext, handle: dict) -> None:
        """Deliver control-plane guidance before potentially slow question replies."""

    def reply(self, ctx: ToolContext, handle: dict, question_id: str, text: str) -> str:
        """Answer one of the agent's questions."""
        msg = f"{self.name} agents can't be answered from here"
        raise ValueError(msg)

    def validate_reply(self, handle: dict, question_id: str) -> None:
        """Reject an unsupported reply before it is queued, without side effects."""

    def stop(self, handle: dict) -> str:
        """Stop the agent (the worker was cancelled). Returns what happened."""
        return f"{self.name} has no stop; the agent may keep running"

    def log(self, worker: Worker, handle: dict) -> dict | None:
        """The agent's recent output, read now (``BotPlugin.worker_log``'s shape)."""
        return None

    def project(self, worker: Worker, handle: dict) -> dict | None:
        """The repository the agent worked in, looked up now (``agent_usage_scan.project``'s
        shape), for workers that ran before it was recorded; None if unknown."""
        return None

    def record_usage(
        self, worker: Worker, handle: dict, *, dry_run: bool = False
    ) -> dict[str, dict] | None:
        """Read the agent's token usage now and save it as the worker's
        ``AgentUsage`` rows (unless ``dry_run``), for workers whose usage was
        missed; the totals per model, or None if this manager can't."""
        return None

    def worker_handle(self, worker: Worker) -> dict | None:
        """The handle of a worker this manager started under another function name
        (a plugin's own older workers); None if it isn't one."""
        return None


def managers(bot: Bot) -> dict[str, AgentManager]:
    """The bot's agent managers, by name, from its plugins."""
    found: dict[str, AgentManager] = {}
    for plugin in bot.plugins:
        for name, manager in plugin.agent_managers().items():
            if name in found:
                msg = f"Two plugins add an agent manager named {name!r}"
                raise ValueError(msg)
            manager.name = manager.name or name
            found[name] = manager
    return found


def manager_for(
    bot: Bot, name: str = "", ctx: ToolContext | None = None
) -> AgentManager:
    usable = {n: m for n, m in managers(bot).items() if ctx is None or m.available(ctx)}
    if name:
        if name not in usable:
            known = ", ".join(sorted(usable)) or "none"
            msg = f"No agent manager {name!r} here (managers: {known})"
            raise ValueError(msg)
        return usable[name]
    if len(usable) == 1:
        return next(iter(usable.values()))
    if not usable:
        msg = f"{bot.name} has no agent manager here"
        raise ValueError(msg)
    msg = f"Say which manager runs it: {', '.join(sorted(usable))}"
    raise ValueError(msg)


def worker_of(bot: Bot, worker: Worker) -> tuple[AgentManager, dict] | None:
    """The manager and handle behind a worker, if it runs an agent."""
    kind, _, name = worker.function.partition(":")
    found = managers(bot)
    if kind == "agent" and name in found:
        return found[name], dict((worker.args or {}).get("handle") or {})
    for manager in found.values():
        handle = manager.worker_handle(worker)
        if handle is not None:
            return manager, handle
    return None


@sync_execution(wait=True)
def start(ctx: ToolContext, spec: AgentSpec, manager: str = "") -> Worker:
    """Launch Orca once per explicit key; recover its original watcher on replay."""
    from django_ergo.bots.policy_review import is_restricted_actor
    from django_ergo.bots.tools import ToolError

    if is_restricted_actor(ctx):
        msg = "Restricted actor turns cannot launch coding agents."
        raise ToolError(msg)
    forbid("start an agent")
    if ctx.session is None:
        msg = "Agents belong to a chat"
        raise ValueError(msg)
    from django_ergo.bots.model_choice import AGENT
    from django_ergo.bots.model_choice import check

    check(ctx.bot, spec.model, AGENT)  # a private model refuses before any side effect
    found = manager_for(ctx.bot, manager, ctx)
    if spec.reuse_worker_id:
        from django_ergo.bots.agent_launches import reuse_worker

        return reuse_worker(ctx, spec, found)
    if found.name == "orca":
        from django_ergo.bots.agent_launches import launch

        return launch(ctx, spec, found, lambda: _start(ctx, spec, found.name))
    return _start(ctx, spec, found.name)


@sync_execution(wait=True)
def recover_launch(
    ctx: ToolContext,
    launch_key: str,
    manager: str = "",
    *,
    fallback=None,
) -> Worker:
    """Recover an existing Orca AgentLaunch by key, with optional subscription fallback."""
    forbid("start an agent")
    if ctx.session is None:
        msg = "Agents belong to a chat"
        raise ValueError(msg)
    from django_ergo.bots.agent_launches import recover
    from django_ergo.bots.model_choice import AGENT
    from django_ergo.bots.model_choice import check

    if fallback is not None and fallback.model:
        check(ctx.bot, fallback.model, AGENT)
    found = manager_for(ctx.bot, manager, ctx)
    if found.name != "orca":
        msg = f"Launch recovery is supported only for the orca manager, not {found.name!r}"
        raise ValueError(msg)
    return recover(ctx, launch_key, found, fallback=fallback)


def resolve_launch_route(  # noqa: C901, PLR0912, PLR0913, PLR0915
    ctx: ToolContext,
    spec: AgentSpec,
    found: AgentManager,
    *,
    allow_metered: bool = True,
    record_pick: bool = True,
    exclude_agents: frozenset[str] = frozenset(),
    exclude_reason: str = "",
) -> tuple[dict | None, str | None, dict, str]:
    """Validate routing, pool policy and subscription guardrails before side effects."""
    from django_ergo.bots import pools
    from django_ergo.bots.model_choice import AGENT
    from django_ergo.bots.model_choice import check

    authority = authority_reference(ctx, spec.authority_message_id)
    supersedes = superseded_worker_reference(ctx, spec.supersedes_worker_id)
    requested = {
        "tier": spec.tier,
        "agent": spec.agent,
        "model": spec.model,
        "effort": spec.effort,
    }
    routing_receipt: dict = {}
    pinned = bool(spec.model or spec.agent)
    # No model and no tier means the default medium capability: a bot without
    # an agents.medium tier derives candidates from its subscription CLIs.
    tier_defaulted = not spec.model and not spec.tier
    if tier_defaulted:
        spec.tier = "medium"
    spec.model = check(ctx.bot, spec.model, AGENT)  # before any side effect
    providers = found.routing_providers(ctx, spec)
    # Scope/privacy refusals (above) come first; then the pin's own rules.
    from django_ergo.bots.routing import native_cli_violation

    if violation := native_cli_violation(spec.agent, spec.model):
        # Claude and OpenAI subscriptions run only on their own CLIs; no
        # authenticated user authorization for another harness exists.
        raise ValueError(violation)
    if pinned and explicit_gpt(spec.agent, spec.model):
        if (
            spec.selection_kind not in SELECTION_KINDS
            or not spec.selection_reason.strip()
        ):
            msg = "Explicit GPT selection requires selection_kind (user_pin/capability/continuation) and selection_reason"
            raise ValueError(msg)
        if spec.selection_kind == "user_pin" and authority is None:
            msg = "A user pin requires an authenticated authority_message_id"
            raise ValueError(msg)
        if spec.selection_kind == "continuation" and not supersedes:
            from django_ergo.bots.agent_launches import preexisting_lineage

            if preexisting_lineage(spec.launch_key) is None:
                msg = (
                    "Continuation requires supersedes_worker_id naming this chat's "
                    "previous worker, or a same-key retry/recovery of a launch "
                    "journal that existed before this call (a new launch_key is "
                    "not prior lineage)"
                )
                raise ValueError(msg)
    if spec.agent and found.agents and spec.agent not in found.agents:
        # Refuse an agent this manager can't run before routing compares tiers.
        msg = f"{found.name} runs {', '.join(found.agents)}, not {spec.agent!r}"
        raise ValueError(msg)
    if spec.agent == "omp" and not requested["tier"] and "/" not in spec.model:
        # omp has no subscription of its own to default to.
        msg = "Omp coding workers require an explicit allowed provider/model"
        raise ValueError(msg)
    if spec.model and spec.model.partition("/")[0] == "xai-oauth":
        from django_ergo.bots.routing import grok_launch_refusal

        if refusal := grok_launch_refusal(spec.model):
            raise ValueError(refusal)

    # A pin is an exception to the ranking, never an exception to hard gates.
    if pinned:
        from django_ergo.bots import routing

        comparison_tier = routing.tier_of(spec.tier or "medium")
        usage = routing.current_usage()
        compared = providers.routing.agents.get(comparison_tier, [])
        usage = routing.gemini_usage_only(
            usage, {c.provider for c in compared if c.agent == "antigravity"}
        )
        routing_receipt["comparison"] = routing.candidate_receipts(
            compared,
            providers,
            usage,
            routing.active_rules(providers.routing),
            found.agents,
        )

    # The active pool (and privacy) decide: a tier picks within the pool, an
    # explicit model must be one of its routes, a metered route needs a
    # manager that can confine it and a reserved per-launch budget.
    try:
        decision = pools.select_agent(
            ctx.bot,
            ctx.session,
            tier=spec.tier,
            model=spec.model,
            agent=spec.agent,
            manager_agents=found.agents,
            confinable=found.metered_confinement if allow_metered else False,
            spend_bounded=found.metered_spend_bound if allow_metered else False,
            providers=providers,
            receipt=routing_receipt,
            record=record_pick,
            implicit_tier=tier_defaulted,
            exclude_agents=exclude_agents,
            exclude_reason=exclude_reason,
        )
    except ValueError:
        from django_ergo.bots.agent_launches import record_routing_failure

        record_routing_failure(routing_receipt)
        raise

    if (
        not allow_metered
        and decision is not None
        and (
            decision.metered
            or decision.billing == pools.METERED
            or decision.reserved_usd is not None
        )
    ):
        msg = "Subscription-only recovery refuses metered/paid routes"
        raise ValueError(msg)
    choice = decision.choice if decision is not None else None
    if choice is None:
        msg = "Coding launch requires an admitted subscription routing decision"
        raise ValueError(msg)
    if choice is not None:
        if spec.effort and choice.effort and spec.effort != choice.effort:
            if spec.tier and effort_rank(spec.effort) < effort_rank(choice.effort):
                msg = (
                    f"Effort {spec.effort!r} is below the {spec.tier!r} capability's "
                    f"{choice.effort!r}; a required capability is never downgraded "
                    "(omit effort, or ask for the same or higher)"
                )
                raise ValueError(msg)
            routing_receipt["effort_choice"] = {
                "capability_effort": choice.effort,
                "requested_effort": spec.effort,
                "reason": "requested effort at or above the required capability"
                if spec.tier
                else "explicit pin keeps its requested effort",
            }
        spec.agent, spec.model = choice.agent, choice.model
        spec.effort = spec.effort or choice.effort
        check(ctx.bot, spec.model, AGENT)
    spec.confinement = (
        pools.confinement(ctx.bot, decision)
        if allow_metered and decision is not None
        else None
    )
    spec.agent = spec.agent or found.default_agent
    if found.agents and spec.agent not in found.agents:
        msg = f"{found.name} runs {', '.join(found.agents)}, not {spec.agent!r}" + (
            f" (picked for the {spec.tier} tier)" if spec.tier else ""
        )
        raise ValueError(msg)
    from django_ergo.bots.routing import CODING_AGENTS
    from django_ergo.bots.routing import coding_login_error
    from django_ergo.bots.routing import coding_login_store
    from django_ergo.bots.routing import coding_provider
    from django_ergo.bots.routing import google_agent_refusal

    if spec.agent not in CODING_AGENTS:
        msg = f"Coding agent {spec.agent!r} is not on the provider allowlist"
        raise ValueError(msg)
    bound = providers.providers.get(choice.provider) if choice is not None else None
    if not allow_metered:
        if bound is not None and getattr(bound, "metered", False):
            msg = f"Subscription-only recovery refuses metered provider {choice.provider!r}"
            raise ValueError(msg)
        if spec.model and "/" in spec.model:
            prefix = spec.model.partition("/")[0]
            matching = [
                p
                for p in providers.providers.values()
                if prefix in {p.name, p.type, coding_provider(p)}
            ]
            has_non_metered = any(not getattr(p, "metered", False) for p in matching)
            has_metered = any(getattr(p, "metered", False) for p in matching)
            if has_metered and not has_non_metered:
                msg = f"Subscription-only recovery refuses metered provider {prefix!r}"
                raise ValueError(msg)
    if refusal := google_agent_refusal(spec.agent, spec.model, bound):
        raise ValueError(refusal)
    if spec.agent == "antigravity":
        if any(
            p.type == "antigravity" and p.workers_paused()
            for p in ctx.bot.providers.providers.values()
        ):
            msg = "Google workers paused by provider configuration"
            raise ValueError(msg)
    from django_ergo.bots.routing import native_cli_violation

    if violation := native_cli_violation(spec.agent, spec.model, bound):
        raise ValueError(violation)
    if spec.agent == "omp":
        from django_ergo.bots.routing import CODING_PROVIDERS

        provider, separator, _model = spec.model.partition("/")
        # antigravity is a coding subscription, but never an omp model prefix.
        if (
            not separator
            or provider not in CODING_PROVIDERS
            or provider == "antigravity"
        ):
            msg = "Omp coding workers require an explicit allowed provider/model"
            raise ValueError(msg)
        if provider == "xai-oauth":
            from django_ergo.bots.routing import grok_launch_refusal

            if refusal := grok_launch_refusal(spec.model):
                raise ValueError(refusal)
    if not allow_metered and not spec.tier:
        provider = spec.model.partition("/")[0] if spec.agent == "omp" else ""
        store = coding_login_store(spec.agent, provider)
        if error := coding_login_error(store):
            msg = f"{store}: {error}"
            raise ValueError(msg)
    spec.title = (spec.title or spec.brief.strip().splitlines()[0])[:120]
    if record_pick and choice is not None and spec.tier:
        from django_ergo.bots.routing import record_agent_pick

        record_agent_pick(
            providers,
            spec.tier,
            choice,
            f"{found.name} agent · {spec.title}",
            ctx.session,
        )
    if spec.agent == "antigravity" and found.name == "orca":
        from django_ergo.bots.routing import agy_launch_plan

        # Checked here, before any Orca task or agy terminal exists: an
        # unknown agy model or effort is refused, never swapped for another.
        launch_model_fields = agy_launch_plan(spec.model, spec.effort)
    else:
        launch_model_fields = {
            "launch_model": None,
            "launch_model_provenance": "not reported by manager",
        }
    state = {
        "agent": spec.agent,
        "model": spec.model,
        "effort": spec.effort,
        "manager": found.name,
        "seen": [],
        "dispatch_receipt": {
            "requested": requested,
            "required_tier": requested["tier"]
            or ("medium" if not requested["model"] else "explicit"),
            "pin": {
                "kind": spec.selection_kind,
                "reason": spec.selection_reason,
                "authority": authority,
                "semantics_verified": False,
            }
            if pinned
            else None,
            "reuse": {"outcome": "new", "worker_id": None},
            "guard_outcome": "admitted",
            "accepted_argv": None,
            "actual_model": None,
            "actual_model_provenance": "unobserved",
            "selected": {
                "agent": spec.agent,
                "model": spec.model,
                "effort": spec.effort,
            },
            "selection": routing_receipt
            if choice is not None
            else {"reason": "no admitted routing decision"},
            **launch_model_fields,
            "billing_mode": decision.billing
            if decision is not None and not decision.legacy
            else ("subscription" if not allow_metered else "unknown"),
            "billing_mode_provenance": "pool route metadata"
            if decision is not None and not decision.legacy
            else (
                "subscription fallback guardrail"
                if not allow_metered
                else "not independently verified"
            ),
            **(
                {
                    "pool": decision.pool,
                    "route": decision.route,
                    "decision": decision.receipt_id,
                    "confined": bool(spec.confinement),
                    "reserved_usd": str(decision.reserved_usd)
                    if decision.reserved_usd is not None
                    else None,
                }
                if decision is not None
                else {}
            ),
        },
    }
    return authority, supersedes, state, f"{spec.agent}: {spec.title}"


def _start(ctx: ToolContext, spec: AgentSpec, manager: str = "") -> Worker:
    """Start an agent and the Worker that watches it.

    With ``spec.tier``, the agent, model and effort come from providers.yaml's
    ``agents`` tiers, on the subscription with the best safe pace score."""
    found = manager_for(ctx.bot, manager, ctx)
    authority, supersedes, state, title = resolve_launch_route(ctx, spec, found)
    from django_ergo.bots.agent_launches import prepare

    # The journal's watch state carries the pool receipt (pool, route,
    # decision, reservation) before the manager runs, so a crashed launch is
    # recovered with its original authority and a reservation is never
    # released here: whether a failed start reached the provider is unknown.
    prepare(state, title)
    handle = found.start(ctx, spec)
    if spec.confinement:
        handle["confinement"] = spec.confinement
    # Scoped managers normalize provider/model to the native CLI selector.
    state.update(agent=spec.agent, model=spec.model, effort=spec.effort)
    state["dispatch_receipt"]["selected"] = {
        key: state[key] for key in ("agent", "model", "effort")
    }
    # A manager that knows how it launched the agent (e.g. agy's argv flags)
    # says so in the receipt.
    launch_receipt = handle.pop("launch_receipt", None)
    if isinstance(launch_receipt, dict):
        from django_ergo.bots.routing import LAUNCH_RECEIPT_KEYS

        state["dispatch_receipt"].update(
            {
                key: launch_receipt[key]
                for key in LAUNCH_RECEIPT_KEYS
                if key in launch_receipt
            }
        )
    handle.update(
        {
            key: value
            for key, value in (
                ("authority", authority),
                ("supersedes_worker_id", supersedes),
            )
            if value
        }
    )
    from django_ergo.bots.agent_launches import register

    recovered = register(ctx, handle, state, f"{spec.agent}: {spec.title}")
    if recovered is not None:
        return recovered
    try:
        return ctx.workers.start(
            f"agent:{found.name}",
            title=f"{spec.agent}: {spec.title}",
            state=state,
            handle=handle,
        )
    except Exception:
        # A launched agent must not be left running without its durable watcher.
        found.stop(handle)
        raise


def _reply_queue(worker_id: str, question_id: str, answer: str) -> str:
    """Persist one answer independently of the watcher's state snapshot."""
    from django.db import transaction

    from django_ergo.bots.workers import schedule
    from django_ergo.conversation.models import Worker

    with transaction.atomic():
        worker = Worker.objects.select_for_update().get(pk=worker_id)
        args = dict(worker.args or {})
        if not worker.active or "_agent_mail_closed" in args:
            msg = f"Agent worker {worker_id} is no longer running"
            raise ValueError(msg)
        replies = dict(args.get("_agent_replies") or {})
        if question_id in replies:
            return f"An answer to question {question_id} was already queued."
        asked = list((worker.state or {}).get("seen") or [])
        if question_id not in asked:
            unanswered = [q for q in asked if q not in replies]
            msg = f"{question_id} isn't a question this agent asked. " + (
                f"Its open question is {', '.join(unanswered)}."
                if unanswered
                else "It has no unanswered question."
            )
            raise ValueError(msg)
        replies[question_id] = {"answer": answer, "status": "queued"}
        args["_agent_replies"] = replies
        worker.args = args
        worker.save(update_fields=["args", "updated_at"])
        transaction.on_commit(lambda: schedule(worker, 0))
    return f"Answer to question {question_id} queued."


def _deliver_replies(ctx: WorkerContext, manager: AgentManager, handle: dict) -> bool:
    """Deliver each answer at most once, reporting an uncertain interrupted step."""
    from django.db import transaction

    from django_ergo.conversation.models import Worker

    while True:
        with transaction.atomic():
            worker = Worker.objects.select_for_update().get(pk=ctx.worker.pk)
            args = dict(worker.args or {})
            replies = dict(args.get("_agent_replies") or {})
            pending = next(
                (
                    (qid, reply)
                    for qid, reply in replies.items()
                    if reply["status"] == "processing"
                ),
                None,
            ) or next(
                (
                    (qid, reply)
                    for qid, reply in replies.items()
                    if reply["status"] == "queued" or not reply.get("reported", False)
                ),
                None,
            )
            if pending is None:
                return False
            question_id, reply = pending
            status = reply["status"]
            if status == "processing":
                if not reply.get("uncertain_reported"):
                    ctx.tell(
                        f"Answer to agent question {question_id} is still pending; "
                        "delivery may still be running or may have been interrupted. "
                        "Whether the agent received it is unknown."
                    )
                    reply["uncertain_reported"] = True
            elif status == "queued":
                reply["status"] = "processing"
            else:
                prefix = "failed: " if status == "failed" else ""
                ctx.tell(
                    f"Answer to agent question {question_id}: {prefix}{reply['result']}"
                )
                reply["reported"] = True
            args["_agent_replies"] = replies
            worker.args = args
            worker.save(update_fields=["args", "updated_at"])

        if status == "processing":
            return True
        if status != "queued":
            continue
        try:
            result = manager.reply(ctx._tools, handle, question_id, reply["answer"])  # noqa: SLF001
            status = "sent"
        except Exception as exc:  # noqa: BLE001 — report failure to the chat
            result = f"{type(exc).__name__}: {exc}"
            status = "failed"
        with transaction.atomic():
            worker = Worker.objects.select_for_update().get(pk=ctx.worker.pk)
            args = dict(worker.args or {})
            replies = dict(args.get("_agent_replies") or {})
            replies[question_id].update(status=status, result=str(result))
            args["_agent_replies"] = replies
            worker.args = args
            worker.save(update_fields=["args", "updated_at"])


def _save_seen(worker_id, seen: set[str]) -> None:
    from django.db import transaction

    from django_ergo.conversation.models import Worker

    with transaction.atomic():
        worker = Worker.objects.select_for_update().get(pk=worker_id)
        state = dict(worker.state or {})
        state["seen"] = sorted(set(state.get("seen") or []) | seen)
        worker.state = state
        worker.save(update_fields=["state", "updated_at"])


def watch(ctx: WorkerContext, manager: AgentManager, handle: dict):
    """One check of an agent: pass on new questions, finish with its report."""
    manager.checkpoint(ctx, handle)
    replies_pending = _deliver_replies(ctx, manager, handle)
    check = manager.check(ctx, handle)
    if check.status not in STATUSES:
        msg = f"{manager.name} reported an unknown status {check.status!r}"
        raise ValueError(msg)
    seen = set(ctx.state.get("seen") or [])
    # Keep observing status and reconciling mail, but don't change the chat's
    # question context while an earlier answer's delivery is still unresolved.
    new = [] if replies_pending else [q for q in check.questions if q.id not in seen]
    if new:
        # Saved before the chat hears of them: its answer can come back
        # before this step ends, and ergo_agent_reply checks the id.
        seen |= {q.id for q in new}
        ctx.state["seen"] = sorted(seen)
        _save_seen(ctx.worker.pk, seen)
    for question in new:
        subject = f": {question.subject}" if question.subject else ""
        action = (
            f"Answer it with ergo_agent_reply (worker_id {ctx.worker.pk}, "
            f"question_id {question.id})."
            if question.reply_supported
            else question.action
        )
        ctx.tell(
            f"The agent sent a {question.kind}{subject}\n\n{question.body}\n\n{action}"
        )
    ctx.state["seen"] = sorted(seen)
    if ctx.stopping:
        try:
            ctx.progress(manager.stop(handle))
        except Exception as exc:  # noqa: BLE001 — cancelled either way
            ctx.progress(f"Couldn't stop it: {exc}")
        return None
    if check.progress and check.status != "running":
        ctx.progress(check.progress)
    if check.status == "done":
        return check.report
    if check.status == "failed":
        raise RuntimeError(check.error or f"The {manager.name} agent failed")
    delay = manager.poll_seconds
    if time.time() - handle.get("launched_at", 0) < START_PROBE_SECONDS:
        delay = min(delay, 5)
    return ctx.again(delay, progress=check.progress)


def watcher(manager: AgentManager):
    """The worker function for ``agent:<manager>``."""

    def watch_agent(ctx, handle: dict):
        return watch(ctx, manager, handle)

    return watch_agent


def describe_managers(bot: Bot, ctx: ToolContext) -> list[dict]:
    from django_ergo.bots.policy_review import is_restricted_actor

    if is_restricted_actor(ctx):
        return []
    return [
        {
            "name": m.name,
            "agents": list(m.agents),
            "where": m.where,
            "asks_first": m.requires_approval,
        }
        for m in managers(bot).values()
        if m.available(ctx)
    ]


AGENTS_INSTRUCTIONS = """\
Coding agents (Codex, Claude Code, omp) run on a subscription for minutes to
hours. ergo_agent_start starts one on a self-contained brief: the target, the
change, constraints, who owns what, and how to prove it's done. Pass a configured
tier (small, medium, large, xlarge, or a custom name from providers.yaml) to let routing
pick the agent and model by subscription pace, favouring unused quota near reset.
Do not pin a provider unless the task requires it; ergo_models_list shows the
tiers and what routing would pick now. The chat shows it as a
worker; its questions and its final report arrive here as messages, so don't
wait or poll. Answer a question with ergo_agent_reply; ergo_agent_stop stops one.
"""


def agent_toolkit(bot: Bot, ctx: ToolContext):  # noqa: C901
    """The ``agents`` skill: start, answer and stop coding agents."""
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool
    from django_ergo.bots.workers import WorkerStarter
    from django_ergo.bots.workers import cancel
    from django_ergo.bots.workers import describe

    usable = describe_managers(bot, ctx)
    if not usable:
        return FunctionToolkit([], ctx)
    names = [m["name"] for m in usable]
    approval = any(m["asks_first"] for m in usable)
    starter = WorkerStarter(bot, ctx.session)

    def find(worker_id: str) -> tuple[Worker, AgentManager, dict]:
        worker = next((w for w in starter.list() if str(w.pk) == str(worker_id)), None)
        found = worker_of(bot, worker) if worker is not None else None
        if found is None:
            msg = f"No agent worker {worker_id} in this chat"
            raise ValueError(msg)
        return worker, *found

    where = "; ".join(
        f"{m['name']}: {', '.join(m['agents']) or 'any agent'}"
        + (f" ({m['where']})" if m["where"] else "")
        for m in usable
    )

    @bot_tool(
        name="ergo_agent_start",
        takes_context=True,
        description=(
            "Start a coding agent on a task. It runs for minutes to hours; its questions "
            "and report come back to this chat as messages, so don't wait or poll. "
            f"Managers: {where}."
        ),
        parameters={
            "brief": {"type": "string", "description": "The task, self-contained"},
            "workspace": {
                "type": "string",
                "description": "Where it works, in the manager's terms (for Orca, a "
                "worktree selector: id:<repo-id>::<path> or path:<path>)",
            },
            "title": {"type": "string", "description": "A short title for the task"},
            "tier": {
                "type": "string",
                "description": "Pick agent, model and effort for a configured agents "
                "tier in providers.yaml (including custom names) from a subscription "
                "with the best safe pace score (default medium; an agent or model "
                "given with a tier must be one of that tier's candidates, effort may "
                "only rise)",
            },
            "agent": {
                "type": "string",
                "description": "codex or claude (each on its own subscription), or "
                "omp for a worker-only subscription without a native CLI (xai-oauth)",
            },
            "model": {
                "type": "string",
                "description": "Model id or provider/model selector",
            },
            "effort": {
                "type": "string",
                "description": "Reasoning effort: the same or higher than the capability tier's; lower refuses",
            },
            "manager": {"type": "string", "enum": names},
            "supersedes_worker_id": {
                "type": "string",
                "description": "Optional previous Orca worker in this chat; context only",
            },
            "launch_key": {
                "type": "string",
                "description": "Orca request identity: reuse this exact key and unchanged arguments for recovery; use a new key only for an intentionally distinct job",
            },
            "selection_kind": {
                "type": "string",
                "enum": ["user_pin", "capability", "continuation"],
                "description": "Reason category for an exceptional explicit GPT selection; continuation needs supersedes_worker_id or a same-key retry of an existing launch",
            },
            "selection_reason": {
                "type": "string",
                "description": "Concrete reason for explicit selection; never infer a user pin",
            },
            "reuse_worker_id": {
                "type": "string",
                "description": "Prefer an existing live worker for the exact same task, scope, worktree and capability; refuses mismatches",
            },
            "authority_message_id": {
                "type": "string",
                "description": "Optional authenticated user message in this chat; context only",
            },
        },
        required=["brief", "workspace"],
        requires_approval=approval,
    )
    def start_agent(  # noqa: PLR0913
        ctx: ToolContext,
        brief: str,
        workspace: str,
        title: str = "",
        tier: str = "",
        agent: str = "",
        model: str = "",
        effort: str = "",
        manager: str = "",
        authority_message_id: str = "",
        supersedes_worker_id: str = "",
        launch_key: str = "",
        selection_kind: str = "",
        selection_reason: str = "",
        reuse_worker_id: str = "",
    ) -> dict:
        check_spacing(brief, "brief")
        spec = AgentSpec(
            brief,
            workspace,
            agent,
            model,
            effort,
            title,
            tier,
            authority_message_id,
            supersedes_worker_id,
            launch_key,
            selection_kind=selection_kind,
            selection_reason=selection_reason,
            reuse_worker_id=reuse_worker_id,
        )
        worker = start(ctx, spec, manager)
        out = {
            **describe(worker),
            "agent": {
                k: (worker.state or {}).get(k, getattr(spec, k))
                for k in ("agent", "model", "effort", "tier")
            },
        }
        if key := ((worker.args or {}).get("handle") or {}).get("launch_key"):
            out["launch_key"] = key
        # A manager can flag what the agent will lack (a missing secret).
        if warnings := ((worker.args or {}).get("handle") or {}).get("warnings"):
            out["warnings"] = list(warnings)
        return out

    @bot_tool(
        name="ergo_agent_reply",
        takes_context=True,
        description="Answer a question one of this chat's coding agents asked.",
        parameters={
            "worker_id": {"type": "string"},
            "question_id": {"type": "string"},
            "answer": {"type": "string"},
        },
        required=["worker_id", "question_id", "answer"],
        requires_approval=approval,
    )
    def reply_agent(
        ctx: ToolContext, worker_id: str, question_id: str, answer: str
    ) -> str:
        from django_ergo.bots.policy_review import is_restricted_actor
        from django_ergo.bots.tools import ToolError

        if is_restricted_actor(ctx):
            msg = "Restricted actor turns cannot reply to coding agents."
            raise ToolError(msg)
        worker, manager, handle = find(worker_id)
        check_spacing(answer, "answer")
        manager.validate_reply(handle, question_id)
        return _reply_queue(str(worker.pk), question_id, answer)

    @bot_tool(
        name="ergo_agent_stop",
        takes_context=True,
        description="Stop one of this chat's coding agents and cancel its worker.",
        parameters={"worker_id": {"type": "string"}},
        required=["worker_id"],
        requires_approval=approval,
    )
    def stop_agent(ctx: ToolContext, worker_id: str) -> str:
        from django_ergo.bots.policy_review import is_restricted_actor
        from django_ergo.bots.tools import ToolError

        if is_restricted_actor(ctx):
            msg = "Restricted actor turns cannot stop coding agents."
            raise ToolError(msg)
        worker, _, _ = find(worker_id)
        return cancel(worker, bot)

    return FunctionToolkit(
        [t.__bot_tool__ for t in (start_agent, reply_agent, stop_agent)], ctx
    )
