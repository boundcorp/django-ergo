"""Close one stalled Studio image job as "no queue work recorded and blocked" (dry run by default).

See ``docs/studio-no-work-fence-rollout.md``. Refusals write nothing.
"""

import json
import uuid

from django.core.management.base import BaseCommand, CommandError
from django_ergo.bots import webhooks

from ergonaut.apps.bots.loading import find_setup, load_registry
from ergonaut.apps.bots.models import StudioBridgeJob
from ergonaut.studio_bridge.closure import ClosureRefused, close_no_work


def _bot(name):
    registry = webhooks.get_registry()
    if registry is None:
        registry = load_registry(find_setup())
        # Sealed-plan and issuer checks read the process registry.
        webhooks.set_registry(registry)
    return registry.get(name) if name in registry else None


class Command(BaseCommand):
    help = "Dry-run (default) or apply the terminal no-queue-work closure of one stalled Studio image job."

    def add_arguments(self, parser):
        parser.add_argument("--job", required=True, help="Studio bridge job id")
        parser.add_argument("--apply", action="store_true", help="Write the closure (default: dry run)")
        parser.add_argument("--expect-digest", default="", help="evidence_sha256 printed by the dry run")
        parser.add_argument("--authorization", default="", help="Reference of the approval for this closure")
        parser.add_argument("--operator", default="", help="Who is running it")

    def handle(self, *args, **options):
        try:
            job_id = uuid.UUID(options["job"])
        except ValueError:
            raise CommandError("refused, nothing written: unknown_job") from None
        try:
            job = StudioBridgeJob.objects.filter(pk=job_id).first()
            result = close_no_work(
                job_id=options["job"],
                bot=_bot(job.bot_name) if job is not None else None,
                apply=options["apply"],
                operator=options["operator"],
                authorization_ref=options["authorization"],
                expect_digest=options["expect_digest"],
            )
        except ClosureRefused as exc:
            raise CommandError(f"refused, nothing written: {exc}") from exc
        self.stdout.write(json.dumps(result, indent=2, sort_keys=True))
