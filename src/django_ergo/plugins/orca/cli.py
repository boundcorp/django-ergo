# ruff: noqa: SLF001  # Private facade helpers are shared within this package.
"""Command validation, read-only policy and subprocess execution."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca


class OrcaCLI:
    def argv(self, args: list[str]) -> list[str]:
        args = [str(a) for a in args]
        if not args:
            msg = "Give the Orca command to run, e.g. ['status']"
            raise ValueError(msg)
        if self.environment:
            if any(a.split("=")[0] in _orca.TARGET_FLAGS for a in args):
                msg = f"This bot only manages the {self.environment!r} environment."
                raise ValueError(msg)
            args += ["--environment", self.environment]
        if "--json" not in args and _orca.command_of(args) not in _orca.NO_JSON:
            args.append("--json")
        return [self.executable, *args]

    def run(self, args: list[str], fields: list[str] | None = None) -> str:
        try:
            proc = _orca.subprocess.run(
                self.argv(args),
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
                env=_orca.scrubbed_env(),
            )
        except FileNotFoundError:
            return f"The Orca CLI ({self.executable}) is not installed on this host."
        except _orca.subprocess.TimeoutExpired:
            return f"Timed out after {self.timeout}s."
        if proc.returncode:
            output = f"Exit {proc.returncode}:\n{(proc.stdout + proc.stderr).strip()}"
            return _orca.trim(output, _orca.MAX_OUTPUT_CHARS)
        return (
            _orca.trim(
                _orca.compact(proc.stdout.strip(), fields), _orca.MAX_OUTPUT_CHARS
            )
            or "(no output)"
        )

    def _tracked_mail(self, args: list[str]) -> bool:
        """Fence mail already owned by a durable worker, including settled ones.

        Unknown message ids keep the CLI's normal sender authorization; this is
        not an inventory of every remote message or permission to impersonate it.
        """
        from django_ergo.conversation.models import Worker

        command, flags = _orca._mail_args(args)
        if command not in {("orchestration", "reply"), ("orchestration", "send")}:
            return False
        # Validate a pinned environment before consulting that environment's ids.
        self.argv(args)
        question_id = flags.get("id", "")
        target = flags.get("to", "")
        if not question_id and not target:
            return False
        workers = Worker.objects.filter(
            bot_name=self.bot.name, function__in=["agent:orca", "orca:watch"]
        ).only("args", "state", "function")
        for worker in workers:
            saved = worker.args or {}
            handle = saved.get("handle") or self.manager.worker_handle(worker) or {}
            if command == ("orchestration", "send"):
                if (
                    handle.get("dispatch")
                    and target == f"dispatch:{handle['dispatch']}"
                ):
                    return True
                continue
            ids = set((worker.state or {}).get("seen") or [])
            ids.update(saved.get("_agent_replies") or {})
            for row in saved.get(_orca.instruction_protocol.KEY) or []:
                receipt = row.get("receipt") or {}
                message = receipt.get("message") or {}
                ids.add(message.get("id"))
                ids.add(row.get("message_id"))
                ids.add((row.get("acknowledgement_claim") or {}).get("message_id"))
                ids.add((row.get("acknowledgement") or {}).get("message_id"))
            if question_id in ids:
                return True
        return False

    def change(self, args: list[str], fields: list[str] | None = None) -> str:
        """``orca_run``: any command, except starting workers by hand."""
        command = _orca.command_of(args)
        if not _orca.is_read_only(args) and self._tracked_mail(args):
            return (
                "Use ergo_orca_instruct for versioned follow-up instructions, or "
                "ergo_agent_reply for a question. Raw dispatch mail bypasses durable "
                "tracking; transport consumption does not prove model acceptance."
            )
        if command in _orca.TRACKED_ONLY and not _orca.is_read_only(args):
            return (
                "Start workers with orca_start_worker (or ergo_agent_start), not "
                "orca_run: only those make a worker this chat tracks, with its "
                "progress, questions, usage and final report. If orca_start_worker "
                "fails, tell the user its error instead of starting one by hand."
            )
        return self.run(args, fields)

    def read(self, args: list[str], fields: list[str] | None = None) -> str:
        if not _orca.is_read_only(args):
            return (
                f"{' '.join(_orca.command_of(args)) or args!r} can change Orca state; "
                "use orca_run, which asks the user first."
            )
        return self.run(args, fields)
