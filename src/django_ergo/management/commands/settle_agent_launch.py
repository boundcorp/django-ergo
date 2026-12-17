"""Explicitly settle a single pre-task AgentLaunch journal row with no Orca effect.

    manage.py settle_agent_launch <uuid> --key "..." --session <uuid> --reason "..." [--by "..."] [--bots-dir "..."]

Refuses unless explicit identity, preconditions, read-only Orca verification,
and ownership marker checks all pass. Never sweeps or deletes rows.
"""

from __future__ import annotations

import json
import uuid

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from django_ergo.bots import webhooks
from django_ergo.bots.agent_launches import settle_no_effect
from django_ergo.conversation.models import AgentLaunch
from django_ergo.plugins.orca import OrcaPlugin


def _orca_plugin_for(intent: AgentLaunch, bots_dir: str = "") -> OrcaPlugin:
    registry = webhooks.get_registry()
    if registry is None and bots_dir:
        from django_ergo.bots.registry import BotRegistry

        registry = BotRegistry.discover(bots_dir)
    if registry is not None and intent.bot_name in registry:
        bot = registry.get(intent.bot_name)
        for plugin in getattr(bot, "plugins", ()):
            if isinstance(plugin, OrcaPlugin):
                return plugin
    scope = (intent.request or {}).get("scope") or {}
    config = {
        "environment": scope.get("environment") or "",
        "files_host": scope.get("files_host") if "files_host" in scope else "",
        "executable": scope.get("executable") or "",
    }
    plugin = OrcaPlugin(None, config)
    plugin.on_load()
    return plugin


class Command(BaseCommand):
    help = (
        "Explicitly settle one pre-task AgentLaunch row after verifying no Orca effect."
    )

    def add_arguments(self, parser):
        parser.add_argument("launch_id", help="Exact AgentLaunch UUID")
        parser.add_argument(
            "--key",
            required=True,
            help="Explicit launch_key matching the AgentLaunch row",
        )
        parser.add_argument(
            "--session",
            required=True,
            help="Explicit ConversationSession UUID matching the AgentLaunch row",
        )
        parser.add_argument(
            "--reason",
            required=True,
            help="Explicit operator reason for settling this row",
        )
        parser.add_argument(
            "--by",
            default="operator",
            help="Operator identity recorded in evidence.settled_by",
        )
        parser.add_argument(
            "--bots-dir",
            default="",
            help="Optional bot folders path when no registry is configured",
        )

    def handle(self, *args, **options):
        raw_id = str(options["launch_id"]).strip()
        try:
            launch_uuid = uuid.UUID(raw_id)
        except ValueError as exc:
            msg = f"Invalid AgentLaunch UUID {raw_id!r}"
            raise CommandError(msg) from exc
        raw_key = str(options["key"]).strip()
        if not raw_key:
            msg = "Settlement requires an explicit non-empty --key"
            raise CommandError(msg)
        raw_session = str(options["session"]).strip()
        try:
            session_uuid = uuid.UUID(raw_session)
        except ValueError as exc:
            msg = f"Invalid session UUID {raw_session!r}"
            raise CommandError(msg) from exc
        intent = AgentLaunch.objects.filter(pk=launch_uuid).first()
        if intent is None:
            msg = f"No AgentLaunch {str(launch_uuid)!r}"
            raise CommandError(msg)
        if intent.key != raw_key:
            msg = (
                f"AgentLaunch {str(launch_uuid)!r} key mismatch: "
                f"expected {raw_key!r}, found {intent.key!r}"
            )
            raise CommandError(msg)
        if intent.session_id != session_uuid:
            msg = (
                f"AgentLaunch {str(launch_uuid)!r} session mismatch: "
                f"expected {session_uuid}, found {intent.session_id}"
            )
            raise CommandError(msg)
        plugin = _orca_plugin_for(intent, bots_dir=options["bots_dir"])
        try:
            result = settle_no_effect(
                launch_uuid,
                plugin,
                launch_key=raw_key,
                session_id=session_uuid,
                reason=options["reason"],
                settled_by=options["by"],
            )
        except (ValueError, TypeError) as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(result, indent=2, sort_keys=True))
