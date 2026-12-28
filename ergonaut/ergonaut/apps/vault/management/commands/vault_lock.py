from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from ergonaut.apps.vault import bw_runner
from ergonaut.apps.vault.exceptions import VaultError


class Command(BaseCommand):
    help = "Lock the Vaultwarden runtime session and clear it from Redis."

    def handle(self, *args, **options):
        try:
            bw_runner.lock()
        except VaultError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write("Vaultwarden locked.")
