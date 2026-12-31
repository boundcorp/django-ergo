"""Legacy lease inspection for the external upgrader during voice retirement."""

from datetime import datetime, timedelta

from django.utils import timezone

BRIDGE_LEASE_SECONDS = 120


def bridge_lease_expired(session, now=None):
    if not session.bridge_started_at or session.standby_state == "standby":
        return False
    lease = (session.state or {}).get("_voice_bridge_lease", {})
    stamp = lease.get("seen_at") if lease.get("claim_id") == session.bridge_claim_id else None
    return not stamp or (now or timezone.now()) >= datetime.fromisoformat(stamp) + timedelta(
        seconds=BRIDGE_LEASE_SECONDS
    )
