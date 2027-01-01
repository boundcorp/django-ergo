# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Orca agent-manager adapter."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaAgents(_orca.AgentManager):
    """Coding agents as supervised Orca workers, each in an Orca worktree."""

    name = "orca"

    def __init__(self, plugin: _orca.OrcaPlugin):
        self.plugin = plugin
        # antigravity runs only where the plugin config lists it (Google
        # workers need their own installed, signed-in CLI on the host).
        self.agents = tuple(plugin.config.get("agents") or ("codex", "claude", "omp"))
        if plugin.scoped_repositories is not None:
            self.agents = tuple(plugin.config.get("agents") or ("omp",))
            if not set(self.agents) <= {"claude", "codex", "omp"}:
                msg = "Scoped agents must be claude, codex or omp"
                raise ValueError(msg)
            self.default_agent = self.agents[0]
        self.requires_approval = plugin.approve_changes
        self.poll_seconds = plugin.poll_seconds
        place = plugin.environment or "this host"
        self.where = f"Orca worktrees on {place}"
        if plugin.scoped_repositories is not None:
            self.where += "; workspace is a repository alias: " + ", ".join(
                plugin.scoped_repositories
            )

    def available(self, ctx) -> bool:
        return self.plugin._applies(ctx)

    def routing_providers(self, ctx, spec):
        if self.plugin.scoped_repositories is None:
            return super().routing_providers(ctx, spec)
        if not self.available(ctx) or ctx.session is None:
            msg = "Scoped agents require an authorized chat"
            raise ValueError(msg)
        from django_ergo.bots.model_choice import AGENT
        from django_ergo.bots.model_choice import check

        spec.model = check(ctx.bot, spec.model, AGENT)
        if spec.workspace not in self.plugin.scoped_repositories:
            msg = "Scoped workspace must be a configured repository alias, not a path or worktree"
            raise ValueError(msg)
        if spec.agent and spec.agent not in self.agents:
            msg = f"Scoped Orca permits {', '.join(self.agents)}, not {spec.agent!r}"
            raise ValueError(msg)
        from django_ergo.plugins.orca_scope import admitted_providers

        providers, allowed = admitted_providers(
            ctx.bot.providers, self.plugin.scope_metadata()
        )
        from dataclasses import replace

        providers = replace(
            providers,
            routing=replace(
                providers.routing,
                agents={
                    tier: [choice for choice in choices if choice.agent in self.agents]
                    for tier, choices in providers.routing.agents.items()
                },
            ),
        )
        if (
            spec.tier
            and spec.tier in providers.routing.agents
            and not providers.routing.agents[spec.tier]
        ):
            configured = ctx.bot.providers.routing.agents[spec.tier]
            configured_agents = ", ".join(
                sorted({choice.agent for choice in configured})
            )
            msg = (
                f"The {spec.tier!r} agents tier exists but has no choices admitted "
                f"for this scoped runner: tier agents [{configured_agents}], "
                f"scope permits [{', '.join(self.agents)}]; choices must have an active "
                "OAuth subscription and an enabled, listed, priced chat model "
                "on its native CLI (or omp for providers without one)"
            )
            raise ValueError(msg)
        tier_choice = spec.tier and any(
            choice.agent == spec.agent and choice.model == spec.model
            for choice in providers.routing.agents.get(spec.tier, [])
        )
        if spec.model and spec.model not in allowed and not tier_choice:
            msg = "Scoped model must be an enabled, listed, priced chat candidate on an allowed subscription"
            raise ValueError(msg)
        if spec.model and not tier_choice:
            namespace, _, _ = spec.model.partition("/")
            required_agent = {"anthropic": "claude", "openai-codex": "codex"}.get(
                namespace, "omp"
            )
            if required_agent not in self.agents or (
                spec.agent and spec.agent != required_agent
            ):
                msg = f"Scoped model {spec.model!r} requires allowed agent {required_agent}"
                raise ValueError(msg)
            spec.agent = required_agent
        if not spec.model and not spec.tier:
            spec.tier = "medium"
        return providers

    def start(self, ctx, spec: _orca.AgentSpec) -> dict:
        return self.plugin.start_agent(ctx, spec)

    def recover_predispatch(
        self,
        ctx,
        orig_spec: _orca.AgentSpec,
        effective_spec: _orca.AgentSpec,
        intent,
        *,
        on_verified=None,
    ) -> dict:
        return self.plugin.recover_predispatch_agent(
            ctx, orig_spec, effective_spec, intent, on_verified=on_verified
        )

    def check(self, ctx, handle: dict) -> _orca.AgentCheck:
        return self.plugin.check(ctx, handle)

    def checkpoint(self, ctx, handle: dict) -> None:
        if not ctx.stopping:
            _orca.instruction_protocol.deliver(ctx, self.plugin, handle)

    def reply(self, ctx, handle: dict, question_id: str, text: str) -> str:
        place = self.plugin.environment or "local"
        saved = ((ctx.session.metadata or {}).get("orca") or {}).get(place) or {}
        run = handle.get("run")
        mailbox = handle.get("mailbox")
        if not mailbox and saved.get("run") == run:
            mailbox = saved.get("mailbox")  # Older handles predate per-run ownership.
        if not mailbox or not run:
            msg = (
                "The chat's Orca mailbox for this run is unavailable or has changed. "
                "Reconcile the durable question in Orca before sending an answer; "
                "do not impersonate the worker or resend an uncertain delivery."
            )
            raise _orca.OrcaError(msg)
        try:
            self.plugin.cli_json(
                [
                    "orchestration",
                    "reply",
                    "--id",
                    question_id,
                    "--body",
                    text,
                    "--run",
                    run,
                    "--from",
                    mailbox,
                ]
            )
        except _orca.subprocess.TimeoutExpired as exc:
            msg = (
                "Orca reply timed out; delivery is unknown. Reconcile the durable "
                "question in Orca before any manual retry."
            )
            raise _orca.OrcaError(msg) from exc
        except _orca.OrcaError as exc:
            msg = (
                f"{exc} Reconcile the durable question and mailbox authorization in "
                "Orca before any manual retry."
            )
            raise _orca.OrcaError(msg, exc.code) from exc
        return (
            f"Answer to {question_id} queued in Orca. "
            "Transport consumption and model acceptance are not confirmed."
        )

    def stop(self, handle: dict) -> str:
        return self.plugin.end_worker(handle.get("dispatch", ""), "", handle)

    def log(self, worker, handle: dict) -> dict | None:
        return self.plugin.worker_log(worker)

    def project(self, worker, handle: dict) -> dict | None:
        return self.plugin.resolve_project(worker)

    def worker_handle(self, worker) -> dict | None:
        if worker.function != "orca:watch":
            return None
        args = worker.args or {}
        return {
            "dispatch": args.get("dispatch", ""),
            "run": args.get("run", ""),
            "task": (worker.state or {}).get("task", ""),
        }
