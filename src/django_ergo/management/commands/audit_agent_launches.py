"""Read-only export of the first twenty natural launches after a baseline."""

import json

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils.dateparse import parse_datetime
from django.utils.timezone import is_naive

from django_ergo.bots.launch_audit import audit
from django_ergo.bots.launch_audit import project_launch
from django_ergo.conversation.models import AgentLaunch


class Command(BaseCommand):
    help = __doc__

    def add_arguments(self, parser):
        parser.add_argument(
            "--since",
            required=True,
            help="Explicit ISO timestamp with timezone; choose before natural observation begins",
        )
        parser.add_argument("--session", required=True, help="Authorized chat UUID")
        parser.add_argument("--bot", required=True)
        parser.add_argument(
            "--jsonl",
            action="store_true",
            help="Export for python -m django_ergo.bots.launch_audit",
        )

    def handle(self, *args, **options):
        since = parse_datetime(options["since"])
        if since is None or is_naive(since):
            msg = "--since requires an ISO timestamp with timezone"
            raise CommandError(msg)
        rows = (
            AgentLaunch.objects.filter(
                created_at__gte=since,
                session_id=options["session"],
                bot_name=options["bot"],
            )
            .select_related("worker")
            .order_by("created_at", "pk")[:20]
        )
        records = [project_launch(row) for row in rows]
        if options["jsonl"]:
            for record in records:
                self.stdout.write(json.dumps(record))
        else:
            self.stdout.write(json.dumps(audit(records), indent=2))
