from __future__ import annotations

import getpass

from django.core.management.base import BaseCommand, CommandError

from ergonaut.apps.vault import bw_runner
from ergonaut.apps.vault.exceptions import VaultError
from ergonaut.apps.vault.store import DEFAULT_SESSION_TTL, MAX_SESSION_TTL, MIN_SESSION_TTL


class Command(BaseCommand):
    help = "Unlock the Vaultwarden runtime session via interactive master-password prompt."

    def add_arguments(self, parser):
        parser.add_argument(
            "--ttl",
            type=int,
            default=DEFAULT_SESSION_TTL,
            help=f"Session TTL in seconds ({MIN_SESSION_TTL}..{MAX_SESSION_TTL}, default {DEFAULT_SESSION_TTL}).",
        )

    def handle(self, *args, **options):
        ttl = options["ttl"]
        if isinstance(ttl, bool) or not (MIN_SESSION_TTL <= ttl <= MAX_SESSION_TTL):
            raise CommandError(f"--ttl must be between {MIN_SESSION_TTL} and {MAX_SESSION_TTL} seconds.")

        master_password = getpass.getpass("Vaultwarden master password: ")
        if not master_password:
            raise CommandError("Master password cannot be empty.")

        try:
            actor = getpass.getuser()
        except Exception:  # noqa: BLE001
            actor = "cli"

        try:
            status = bw_runner.unlock_with_master_password(
                master_password,
                ttl_seconds=ttl,
                unlocked_by=f"cli:{actor}",
            )
        except VaultError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(f"Vaultwarden unlocked until {status['expires_at']} (TTL {status['ttl_seconds']}s).")
