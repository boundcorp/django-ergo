"""Print content-free usage telemetry without loading bots or calling providers."""

from django.core.management.base import BaseCommand

from django_ergo.observability import build_usage_report
from django_ergo.observability import serialize_usage_report


class Command(BaseCommand):
    help = "Read-only, privacy-filtered aggregate usage report (no provider calls)."
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30)
        parser.add_argument("--json", action="store_true", dest="as_json")
        parser.add_argument("--bot")
        parser.add_argument("--max-bytes", type=int, default=98304)

    def handle(self, *args, **options):
        report = build_usage_report(
            days=options["days"], bot=options["bot"], max_bytes=options["max_bytes"]
        )
        if options["as_json"]:
            self.stdout.write(serialize_usage_report(report))
        else:
            self.stdout.write(
                f"Ergo usage: {report['window_days']} days; coverage: {report['coverage']}; truncated: {report['truncated']}"
            )
            self.stdout.write(
                f"Included bots: {len(report['scope']['bots_included'])}; excluded bots: {len(report['scope']['excluded_bots'])}"
            )
            for name, usage in report["llm_usage"].items():
                if isinstance(usage, dict) and "calls" in usage:
                    self.stdout.write(
                        f"{name}: {usage['calls']} calls; missing token counts: {usage['missing_token_count_rows']}; missing costs: {usage['missing_cost_rows']}"
                    )
                    self.stdout.write(
                        f"Known tokens: input={usage['input_tokens']}, cached={usage['cached_tokens']}, output={usage['output_tokens']}; USD={usage['usd']}"
                    )
            if report["scope"]["requested_bot_excluded"]:
                self.stdout.write(
                    "Requested bot excluded by declaration privacy scope."
                )
            if report["truncation_notes"]:
                self.stdout.write(
                    "Coverage notes: " + "; ".join(report["truncation_notes"])
                )
