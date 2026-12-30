"""Batch auto-tag untagged ConversationSessions via ThreadAutoTaggerDecision."""

from __future__ import annotations

import json
import logging

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from django_ergo.bots import webhooks
from django_ergo.bots.tags import backfill_auto_tags
from django_ergo.decisions.constants import DEFAULT_MAX_QUESTIONS_PER_BATCH
from django_ergo.decisions.constants import MAX_QUESTIONS_PER_REQUEST

logger = logging.getLogger(__name__)


def _load_registry_hints():
    registry = webhooks.get_registry()
    if registry is not None:
        return registry
    try:
        from ergonaut.apps.bots.loading import find_setup
        from ergonaut.apps.bots.loading import load_registry

        return load_registry(find_setup())
    except Exception:  # noqa: BLE001 - standalone django-ergo projects may not have ergonaut
        logger.warning(
            "Could not load bot registry; private-safe backfill will skip unresolved bots",
            exc_info=True,
        )
        return None


class Command(BaseCommand):
    help = "Auto-assign missing kind/priority/project ThreadTags via Decisions API."

    def add_arguments(self, parser):
        parser.add_argument(
            "--bot",
            default="",
            help="Only tag sessions belonging to this bot_name.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=None,
            help="Maximum number of sessions to scan (newest first).",
        )
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_MAX_QUESTIONS_PER_BATCH,
            help=(
                "Maximum Decisions questions packed per request "
                f"(1..{MAX_QUESTIONS_PER_REQUEST}, default {DEFAULT_MAX_QUESTIONS_PER_BATCH})."
            ),
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Classify sessions without writing ThreadTag rows.",
        )
        parser.add_argument(
            "--allow-private",
            action="store_true",
            help="Include privacy-restricted sessions (skipped by default).",
        )
        parser.add_argument(
            "--project",
            action="append",
            default=[],
            dest="projects",
            help="Known project choice hint (repeatable).",
        )
        parser.add_argument(
            "--json",
            action="store_true",
            help="Output the summary as JSON.",
        )

    def handle(self, *args, **options):
        batch_size = options["batch_size"]
        if not 1 <= batch_size <= MAX_QUESTIONS_PER_REQUEST:
            msg = f"--batch-size must be between 1 and {MAX_QUESTIONS_PER_REQUEST}"
            raise CommandError(msg)
        limit = options["limit"]
        if limit is not None and limit < 0:
            msg = "--limit must be non-negative"
            raise CommandError(msg)

        registry = _load_registry_hints()
        summary = backfill_auto_tags(
            bot_name=options["bot"],
            hints_by_bot=registry,
            known_projects=options["projects"],
            dry_run=options["dry_run"],
            limit=limit,
            batch_size=batch_size,
            allow_private=options["allow_private"],
            fail_closed_on_missing_bot=not options["allow_private"],
        )
        if options["json"]:
            self.stdout.write(json.dumps(summary.to_dict(), indent=2, sort_keys=True))
            return

        mode = "DRY RUN" if summary.dry_run else "APPLIED"
        self.stdout.write(
            f"[{mode}] scanned={summary.scanned} eligible={summary.eligible} "
            f"tagged_sessions={summary.tagged_sessions} tags_added={summary.tags_added} "
            f"skipped_already_tagged={summary.skipped_already_tagged} "
            f"skipped_empty={summary.skipped_empty} "
            f"skipped_private={summary.skipped_private} "
            f"failed_or_fallback={summary.failed_or_fallback}"
        )
