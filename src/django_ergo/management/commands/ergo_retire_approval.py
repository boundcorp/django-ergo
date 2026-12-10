"""Retire stale awaiting-approval calls quietly: no resume, no tool, no notice.

    manage.py ergo_retire_approval <call-id> [<call-id> ...] --reason "..." [--dry-run]

See ``django_ergo.bots.approval_retire``. Prints one JSON line per call.
"""

import json

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from django_ergo.bots.approval_retire import retire_approval


class Command(BaseCommand):
    help = "Retire awaiting-approval calls without resuming or notifying anyone."

    def add_arguments(self, parser):
        parser.add_argument("call_ids", nargs="+", help="Full StructuredCall ids")
        parser.add_argument("--reason", required=True)
        parser.add_argument("--by", default="operator", help="Who retired it")
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        failed = False
        for call_id in options["call_ids"]:
            try:
                result = retire_approval(
                    call_id,
                    options["reason"],
                    actor=options["by"],
                    dry_run=options["dry_run"],
                )
            except Exception as exc:  # noqa: BLE001 — reported per call
                result = {"call": call_id, "result": "error", "error": str(exc)}
            failed |= result["result"] not in (
                "retired",
                "would_retire",
                "not_awaiting_approval",
            )
            self.stdout.write(json.dumps(result, sort_keys=True))
        if failed:
            msg = "Some calls were not retired (see above)"
            raise CommandError(msg)
