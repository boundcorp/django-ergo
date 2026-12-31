# Private facade helpers are shared within this package.
"""Plugin composition and configuration."""

from __future__ import annotations

import django_ergo.plugins.orca as _orca

from .bindings import OrcaBindings
from .cli import OrcaCLI
from .dispatch import OrcaDispatch
from .files import OrcaFiles
from .launch import OrcaLaunch
from .lifecycle import OrcaLifecycle
from .recovery import OrcaRecovery
from .tools import OrcaTools
from .usage import OrcaUsage


class OrcaPlugin(
    OrcaCLI,
    OrcaFiles,
    OrcaDispatch,
    OrcaLaunch,
    OrcaRecovery,
    OrcaBindings,
    OrcaUsage,
    OrcaLifecycle,
    OrcaTools,
    _orca.BotPlugin,
):
    name = "orca"
    description = "Manage Orca worktrees, terminals and workers"

    def delegate_unapproved_exec(self) -> bool:
        return not getattr(self, "approve_changes", True)

    def on_load(self) -> None:
        self.environment = str(self.config.get("environment") or "")
        self.executable = str(
            self.config.get("executable")
            or ("orca-ide" if _orca.shutil.which("orca-ide") else "orca")
        )
        self.approve_changes = bool(self.config.get("approve_changes", True))
        self.root_only = bool(self.config.get("root_only", True))
        self.timeout = int(self.config.get("timeout", 120))
        self.files_host = str(self.config.get("files_host", self.environment) or "")
        self.usage_minutes = float(
            self.config.get("usage_minutes", _orca.USAGE_MINUTES)
        )
        self.max_attach_bytes = int(self.config.get("max_attach_bytes", 20_000_000))
        self.max_upload_bytes = int(self.config.get("max_upload_bytes", 200_000_000))
        self.poll_seconds = float(
            self.config.get("worker_poll_seconds", _orca.POLL_SECONDS)
        )
        self.stall_minutes = float(
            self.config.get("stall_minutes", _orca.STALL_MINUTES)
        )
        self.scoped_repositories = self.config.get("scoped_repositories")
        if "scoped_repositories" in self.config:
            if (
                not isinstance(self.scoped_repositories, dict)
                or not self.scoped_repositories
            ):
                msg = (
                    "scoped_repositories must be a nonempty alias-to-repository mapping"
                )
                raise ValueError(msg)
            if not all(
                isinstance(alias, str)
                and _orca.re.fullmatch(r"[a-zA-Z0-9_-]+", alias)
                and isinstance(repo, str)
                and repo.startswith(("id:", "name:", "path:"))
                for alias, repo in self.scoped_repositories.items()
            ):
                msg = "Scoped repositories require simple aliases and pinned Orca repo selectors"
                raise ValueError(msg)
            if any(p.name in {"bash", "local_shell"} for p in self.bot.plugins):
                msg = "Scoped Orca cannot be combined with bash or local_shell"
                raise ValueError(msg)
        self.manager = _orca.OrcaAgents(self)
        self.liveness_client = getattr(self, "liveness_client", None)
        _orca.register_wake_liveness_gate()
