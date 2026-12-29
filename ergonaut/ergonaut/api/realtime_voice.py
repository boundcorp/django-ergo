"""Authenticated realtime voice sessions and durable bridge state (Mode B only)."""

import re
import uuid
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from ninja import Router, Schema
from ninja.errors import HttpError

from ergonaut.api.auth import user_auth
from ergonaut.api.bots import get_bot, uuid_or_404, visible_sessions
from ergonaut.api.realtime_voice_state import apply_user_event, current_time
from ergonaut.apps.bots.models import RealtimeVoiceEvent, RealtimeVoiceSession
from ergonaut.realtime_voice_diagnostics import record_lifecycle, rtc_reason
from ergonaut.realtime_voice_execution import budget_projection, initial_state, thread_updates

router = Router(tags=["realtime voice"], auth=user_auth)


def voice_allowed(user):
    """The kill switch is on and the user is on the REALTIME_VOICE_USERS allowlist."""
    return bool(getattr(settings, "REALTIME_VOICE_ENABLED", False)) and user.get_username() in getattr(
        settings, "REALTIME_VOICE_USERS", set()
    )


def standby_allowed(user):
    return voice_allowed(user) and bool(getattr(settings, "REALTIME_VOICE_STANDBY_ENABLED", False))


def require_standby(user):
    if not standby_allowed(user):
        raise HttpError(404, "Realtime voice standby is disabled")


def require_enabled(user):
    if not voice_allowed(user):
        raise HttpError(404, "Realtime voice is disabled")


def owned_session(user, session_id):
    require_enabled(user)
    row = (
        RealtimeVoiceSession.objects.select_related("chat")
        .filter(id=uuid_or_404(session_id), user=user, chat__user=user, chat__in=visible_sessions(user))
        .first()
    )
    if row is None:
        raise HttpError(404, "No such voice session")
    get_bot(row.chat.bot_name, user)
    return row


def event_out(event):
    def iso(value):
        return value.astimezone(UTC).isoformat() if value else None

    return {
        "event_id": event.event_id,
        "kind": event.kind,
        "text": event.text,
        "delivery": event.delivery,
        "created_at": iso(event.created_at),
        "received_at": iso(event.received_at),
        "processed_at": iso(event.processed_at),
        "client_event_at": iso(event.client_event_at),
    }


# A renewable liveness lease reaps abandoned bridges, never limits a healthy call.
# Preserve BRIDGE_LEASE_SECONDS and bridge_lease_expired: ergo-bots/deploy/octo_upgrader.py imports them.
BRIDGE_LEASE_SECONDS = 120

LIVE_STATE_KEY = "_voice_live"
MAX_PARTIAL_TURNS = 4
MAX_TRANSCRIPT_CHARS = 4000
UNKNOWN_RUNTIME = {"user_state": "unknown", "agent_state": "unknown", "observed_at": None}


def clear_live_state(session):
    session.state = {key: value for key, value in session.state.items() if key != LIVE_STATE_KEY}


def publish_live_state(voice_id, claim_id, partials, runtime):
    """Coalesced, claim-scoped transient text; never normal thread history or delivery evidence."""
    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().select_related("user").get(pk=voice_id)
        if (
            not voice_allowed(session.user)
            or not claim_id
            or not session.bridge_started_at
            or session.status != "active"
            or session.bridge_claim_id != claim_id
            or session.standby_state not in ("live", "requested")
            or bridge_lease_expired(session)
        ):
            return False
        partials = partials[-MAX_PARTIAL_TURNS:]
        final_ids = set(
            session.events.filter(event_id__in=[p["turn_id"] for p in partials]).values_list("event_id", flat=True)
        )
        drafts = [
            {**p, "text": p["text"][:MAX_TRANSCRIPT_CHARS]}
            for p in partials
            if p["turn_id"] not in final_ids
            and p["role"] in ("user", "assistant")
            and p["text"]
            and 0 < len(p["turn_id"]) <= 200
        ]
        state = {**session.state, LIVE_STATE_KEY: {"claim_id": claim_id, "partials": drafts, "runtime": dict(runtime)}}
        if state != session.state:
            session.state = state
            session.save(update_fields=["state"])
        return True


def end_voice_session(voice_id):
    """End an active session: explicit End, or bridge disconnect/error."""
    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().filter(pk=voice_id, status="active").first()
        if session:
            record_lifecycle(session.pk, session.bridge_claim_id or None, "session_ended", reason="explicit_end")
            clear_live_state(session)
            session.status, session.ended_at = "ended", timezone.now()
            session.save(update_fields=["state", "status", "ended_at"])


def end_bridge_session(voice_id, claim_id):
    """A stale job cannot end standby or a later bridge's claim."""
    with transaction.atomic():
        session = (
            RealtimeVoiceSession.objects.select_for_update()
            .filter(pk=voice_id, status="active", bridge_claim_id=claim_id)
            .exclude(standby_state__in=("standby", "resuming"))
            .first()
        )
        if session:
            record_lifecycle(session.pk, claim_id, "session_ended", reason="bridge_closed", teardown=True)
            clear_live_state(session)
            session.status, session.ended_at = "ended", timezone.now()
            session.save(update_fields=["state", "status", "ended_at"])


def bridge_lease_expired(session, now=None):
    if not session.bridge_started_at or session.standby_state == "standby":
        return False
    lease = (session.state or {}).get("_voice_bridge_lease", {})
    stamp = lease.get("seen_at") if lease.get("claim_id") == session.bridge_claim_id else None
    return not stamp or (now or timezone.now()) >= datetime.fromisoformat(stamp) + timedelta(
        seconds=BRIDGE_LEASE_SECONDS
    )


def reap_abandoned_bridge(voice_id):
    """Lease observation and terminal transition must use the same locked row."""
    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().filter(pk=voice_id, status="active").first()
        if session is None or not bridge_lease_expired(session):
            return False
        record_lifecycle(session.pk, session.bridge_claim_id, "session_ended", reason="lease_expired")
        clear_live_state(session)
        session.status, session.ended_at = "ended", timezone.now()
        session.save(update_fields=["state", "status", "ended_at"])
        return True


def renew_bridge_lease(voice_id, claim_id):
    """A stale, ended or abandoned worker cannot revive a session."""
    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().select_related("user").get(pk=voice_id)
        now = timezone.now()
        if (
            session.status != "active"
            or session.bridge_claim_id != claim_id
            or session.standby_state not in ("live", "requested", "closing")
            or not voice_allowed(session.user)
            or bridge_lease_expired(session, now)
        ):
            return False
        session.state = {
            **session.state,
            "_voice_bridge_lease": {"claim_id": claim_id, "seen_at": now.isoformat()},
        }
        session.save(update_fields=["state"])
        return True


def claim_bridge(voice_id, claim_id=None):
    """Atomically claim the initial job or one explicitly resumed job."""
    if not getattr(settings, "REALTIME_VOICE_ENABLED", False):
        return False
    from django_ergo.bots import admission_drain

    def _claim():
        field = get_user_model().USERNAME_FIELD
        session = (
            RealtimeVoiceSession.objects.select_for_update()
            .filter(
                pk=voice_id,
                status="active",
                **{f"user__{field}__in": getattr(settings, "REALTIME_VOICE_USERS", set())},
            )
            .first()
        )
        if session is None:
            return False
        now = timezone.now()
        if bridge_lease_expired(session, now):
            record_lifecycle(session.pk, session.bridge_claim_id, "session_ended", reason="lease_expired")
            session.status = "ended"
            session.ended_at = now
            clear_live_state(session)
            session.save(update_fields=["state", "status", "ended_at"])
            return False
        session.bridge_claim_id = claim_id or uuid.uuid4().hex
        session.state = {
            **session.state,
            "_voice_bridge_lease": {"claim_id": session.bridge_claim_id, "seen_at": now.isoformat()},
        }
        clear_live_state(session)
        if session.bridge_started_at is None:
            session.bridge_started_at = now
            session.save(update_fields=["state", "bridge_started_at", "bridge_claim_id"])
            return True
        if not standby_allowed(session.user) or session.standby_state != "resuming":
            return False
        session.standby_state = "live"
        session.save(update_fields=["state", "standby_state", "bridge_claim_id"])
        return True

    if admission_drain.enabled():
        admitted, claimed = admission_drain.admit(_claim)
        return bool(admitted and claimed)
    with transaction.atomic():
        return _claim()


def begin_standby_close(voice_id, claim_id):
    """Reserve teardown; only the running bridge may acknowledge the request."""
    if not getattr(settings, "REALTIME_VOICE_STANDBY_ENABLED", False) or not getattr(
        settings, "REALTIME_VOICE_ENABLED", False
    ):
        return False
    field = get_user_model().USERNAME_FIELD
    with transaction.atomic():
        session = (
            RealtimeVoiceSession.objects.select_for_update()
            .filter(
                pk=voice_id,
                status="active",
                standby_state="requested",
                bridge_claim_id=claim_id,
                **{f"user__{field}__in": getattr(settings, "REALTIME_VOICE_USERS", set())},
            )
            .first()
        )
        if session is None or bridge_lease_expired(session):
            return False
        session.standby_state = "closing"
        session.save(update_fields=["standby_state"])
        return True


def cancel_standby_close(voice_id, claim_id):
    RealtimeVoiceSession.objects.filter(
        pk=voice_id, status="active", standby_state="closing", bridge_claim_id=claim_id
    ).update(standby_state="requested")


def finish_standby_close(voice_id, claim_id, *, audio_uncertain=False):
    """Publish standby after teardown, preserving uncertainty about boundary audio."""
    if not getattr(settings, "REALTIME_VOICE_STANDBY_ENABLED", False) or not getattr(
        settings, "REALTIME_VOICE_ENABLED", False
    ):
        return False
    now = timezone.now()
    field = get_user_model().USERNAME_FIELD
    with transaction.atomic():
        session = (
            RealtimeVoiceSession.objects.select_for_update()
            .filter(
                pk=voice_id,
                status="active",
                standby_state="closing",
                bridge_claim_id=claim_id,
                **{f"user__{field}__in": getattr(settings, "REALTIME_VOICE_USERS", set())},
            )
            .first()
        )
        if session is None or bridge_lease_expired(session, now):
            return False
        session.standby_state = "standby"
        session.standby_at = now
        clear_live_state(session)
        if audio_uncertain:
            session.state = {**session.state, "standby_audio_uncertain": True}
        session.save(update_fields=["state", "standby_state", "standby_at"])
        return True


def bridge_state(voice_id, *, include_briefing=True):
    """Durable Mode B snapshot."""
    from ergonaut.realtime_voice_text import status as text_status

    session = RealtimeVoiceSession.objects.select_related("chat", "user").get(pk=voice_id)
    events = list(session.events.order_by("-id")[:100])
    delegations = list(session.delegations.select_related("message").order_by("-id")[:100])
    delegations.reverse()
    state = {"decisions": [], "constraints": [], "current_step": "", **session.state}
    live = state.pop(LIVE_STATE_KEY, {})
    state.pop("_voice_native", None)
    state.pop("_voice_bridge_lease", None)
    has_live_bridge = (
        session.status == "active"
        and bool(session.bridge_started_at and session.bridge_claim_id)
        and session.standby_state in ("live", "requested")
        and live.get("claim_id") == session.bridge_claim_id
        and not bridge_lease_expired(session)
    )
    transcript = [
        {
            "turn_id": e.event_id,
            "event_id": e.event_id,
            "role": "assistant" if e.kind == "assistant" else "user",
            "text": e.text,
            "is_final": True,
            "delivery": e.delivery,
            "created_at": e.created_at.astimezone(UTC).isoformat(),
        }
        for e in reversed(events)
        if e.kind in ("user", "user_transcript", "assistant")
    ]
    if has_live_bridge:
        final_ids = {e.event_id for e in events}
        transcript.extend(p for p in live.get("partials", []) if p["turn_id"] not in final_ids)
    transcript.sort(key=lambda turn: turn["created_at"])
    state["pending_task_ids"] = list(
        session.delegations.filter(message__status__in=("queued", "delivered", "waiting"))
        .order_by("-id")
        .values_list("event_id", flat=True)[:100]
    )
    state["completed_task_ids"] = list(
        session.delegations.filter(message__status="answered").order_by("-id").values_list("event_id", flat=True)[:100]
    )
    activities = [
        {
            "event_id": a.event.event_id,
            "description": a.description,
            "reported_at_utc": a.event.received_at.astimezone(UTC).isoformat() if a.event.received_at else None,
        }
        for a in reversed(list(session.activities.select_related("event").order_by("-id")[:50]))
    ]
    return {
        "session_id": str(session.id),
        "chat_id": str(session.chat_id),
        "user_id": str(session.user_id),
        "mode": session.state.get("voice_mode", "mode_b"),
        "status": session.status,
        "standby_state": session.standby_state,
        "bridge_started_at": session.bridge_started_at.isoformat() if session.bridge_started_at else None,
        "resumed_at": session.resumed_at.isoformat() if session.resumed_at else None,
        "state": state,
        "events": [event_out(e) for e in reversed(events)],
        "transcript": transcript,
        "runtime": live.get("runtime", UNKNOWN_RUNTIME) if has_live_bridge else dict(UNKNOWN_RUNTIME),
        "activities": activities,
        "request_budget": budget_projection(session),
        "briefing": text_status(session),
        "thread_updates": thread_updates(session, delegations),
        "delegations": [
            {
                "event_id": d.event_id,
                "text": d.text,
                "status": d.message.status,
                "result": d.message.reply_text[:4000],
                "error": d.message.error[:4000],
                "execution_mode": (d.message.metadata or {}).get("voice_execution_mode", "normal_thread"),
            }
            for d in delegations
        ],
    }


def _sync_chat_voice_state(session):
    """Persist extractive voice_state decisions/constraints on the launch chat metadata."""
    chat = session.chat
    prior = (chat.metadata or {}).get("voice_state", {})
    state = {"current_step": session.state.get("current_step") or prior.get("current_step", "")}
    for key in ("decisions", "constraints", "completed_steps"):
        values = list(dict.fromkeys([*prior.get(key, []), *session.state.get(key, [])]))
        state[key] = values[-10:]
    chat.metadata = {**(chat.metadata or {}), "voice_state": state}
    chat.save(update_fields=["metadata", "updated_at"])


def record_event(
    voice_id,
    event_id,
    kind,
    text,
    delivery="unknown",
    client_event_at=None,
    *,
    trusted_delivery=False,
    bridge_claim_id=None,
    received_at=None,
    turn_started_at=None,
):
    received_at = received_at or timezone.now()
    if (
        not event_id
        or len(event_id) > 200
        or not kind
        or len(kind) > 40
        or len(text) > 4000
        or delivery not in ("unknown", "interrupted", "delivered")
    ):
        raise ValueError("Invalid voice event")
    if client_event_at is not None and (
        not isinstance(client_event_at, datetime) or timezone.is_naive(client_event_at)
    ):
        raise ValueError("Client event time must include a timezone")
    if turn_started_at is not None and (
        not isinstance(turn_started_at, datetime) or timezone.is_naive(turn_started_at)
    ):
        raise ValueError("Turn start time must include a timezone")
    with transaction.atomic():
        session = RealtimeVoiceSession.objects.select_for_update().select_related("chat", "user").get(pk=voice_id)
        if bridge_claim_id is not None:
            # An accepted final may flush after End, but an old claim or callbacks
            # received after End cannot resurrect a session or change its history.
            if (
                session.bridge_claim_id != bridge_claim_id
                or not bridge_claim_id
                or not session.bridge_started_at
                or not voice_allowed(session.user)
                or bridge_lease_expired(session, received_at)
                or session.standby_state in ("standby", "resuming")
                or (session.status != "active" and (not session.ended_at or received_at > session.ended_at))
            ):
                return None
        old = session.events.filter(event_id=event_id).first()
        live = session.state.get(LIVE_STATE_KEY)
        draft = next((p for p in (live or {}).get("partials", []) if p["turn_id"] == event_id), None)
        if draft:
            # Server-observed first text, not final receipt or evidence of playback.
            turn_started_at = datetime.fromisoformat(draft["created_at"])
            session.state = {
                **session.state,
                LIVE_STATE_KEY: {**live, "partials": [p for p in live["partials"] if p["turn_id"] != event_id]},
            }
            session.save(update_fields=["state"])
        if old:
            if (old.kind, old.text, old.client_event_at) != (kind, text, client_event_at):
                raise ValueError("Event ID already used")
            if delivery != old.delivery and delivery != "unknown":
                if not trusted_delivery or old.delivery == "delivered":
                    raise ValueError("Event ID already used")
                old.delivery = delivery
                old.save(update_fields=["delivery"])
            return old
        if session.status != "active" and bridge_claim_id is None:
            raise ValueError("Voice session ended")
        event = RealtimeVoiceEvent.objects.create(
            session=session,
            event_id=event_id,
            kind=kind,
            text=text,
            delivery=delivery,
            received_at=received_at,
            processed_at=timezone.now(),
            client_event_at=client_event_at,
        )
        if turn_started_at is not None and kind in ("user", "user_transcript", "assistant"):
            event.created_at = turn_started_at
            event.save(update_fields=["created_at"])
        if kind in ("user", "user_transcript"):
            apply_user_event(session, event)
            _sync_chat_voice_state(session)
        return event


def session_out(session):
    session.refresh_from_db()
    if session.status == "active" and bridge_lease_expired(session):
        reap_abandoned_bridge(session.id)
        session.refresh_from_db()
    state = bridge_state(session.id, include_briefing=False)
    from ergonaut.realtime_voice_outbox import completion_event, thread_update_event

    observed_ids = {event["event_id"] for event in state["events"]}
    for task in [*state["delegations"], *state["thread_updates"]]:
        if task["status"] not in ("answered", "failed"):
            continue
        event = (thread_update_event if "update_id" in task else completion_event)(session.pk, task)
        if event.event_id not in observed_ids:
            state["events"].append(event_out(event))
            observed_ids.add(event.event_id)
    state["events"] = sorted(state["events"], key=lambda event: event["created_at"])[-100:]
    standby_seconds = None
    if session.standby_at:
        stop = (
            session.resumed_at
            if session.resumed_at and session.resumed_at >= session.standby_at
            else session.ended_at or timezone.now()
        )
        standby_seconds = max(0.0, (stop - session.standby_at).total_seconds())
    return {
        "id": str(session.id),
        "chat_id": str(session.chat_id),
        "mode": state["mode"],
        "status": session.status,
        "standby_state": session.standby_state,
        "bridge_started_at": session.bridge_started_at.isoformat() if session.bridge_started_at else None,
        "standby_at": session.standby_at.isoformat() if session.standby_at else None,
        "resumed_at": session.resumed_at.isoformat() if session.resumed_at else None,
        "standby_seconds": standby_seconds,
        "created_at": session.created_at.isoformat(),
        "ended_at": session.ended_at.isoformat() if session.ended_at else None,
        "events": state["events"],
        "transcript": state["transcript"],
        "runtime": state["runtime"],
        "state": state["state"],
        "delegations": state["delegations"],
        "thread_updates": state["thread_updates"],
        "activities": state["activities"],
        "request_budget": state["request_budget"],
        "briefing": state["briefing"],
    }


class CreateIn(Schema):
    chat_id: str


@router.get("/realtime-voice/config")
def config(request, chat_id: str | None = None):
    from ergonaut.realtime_voice_text import availability

    allowed = voice_allowed(request.auth)
    thread_check = {"enabled": allowed, "reason": ""}
    if chat_id and allowed:
        chat = visible_sessions(request.auth).filter(pk=uuid_or_404(chat_id), user=request.auth).first()
        if chat is None:
            raise HttpError(404, "No such chat")
        get_bot(chat.bot_name, request.auth)
        thread_check = availability(chat, request.auth)
    return {
        "enabled": allowed,
        "standby_enabled": standby_allowed(request.auth),
        "available": thread_check["enabled"],
        "reason": thread_check["reason"],
    }


@router.get("/realtime-voice/sessions")
def list_voice_sessions(request, chat_id: str):
    require_enabled(request.auth)
    chat = visible_sessions(request.auth).filter(id=uuid_or_404(chat_id), user=request.auth).first()
    if chat is None:
        raise HttpError(404, "No such chat")
    get_bot(chat.bot_name, request.auth)
    return [
        session_out(row)
        for row in RealtimeVoiceSession.objects.filter(chat=chat, user=request.auth).order_by("-created_at")
    ]


@router.post("/realtime-voice/sessions")
def create_session(request, data: CreateIn):
    from ergonaut.realtime_voice_text import voice_authorization

    require_enabled(request.auth)
    chat = visible_sessions(request.auth).filter(id=uuid_or_404(data.chat_id)).first()
    if chat is None or chat.user_id != request.auth.pk:
        raise HttpError(404, "No such chat")
    get_bot(chat.bot_name, request.auth)
    if chat.status == "completed":
        raise HttpError(409, "Chat is closed")
    try:
        voice_authorization(chat, request.auth)
    except ValueError as exc:
        raise HttpError(409, str(exc)) from None
    state = initial_state(chat, request.auth)
    state["voice_mode"] = "mode_b"
    from django_ergo.bots import admission_drain

    if admission_drain.enabled():
        admitted, created = admission_drain.admit(
            lambda: RealtimeVoiceSession.objects.create(chat=chat, user=request.auth, state=state)
        )
        if not admitted:
            raise HttpError(503, "Ergonaut is draining for an upgrade; please retry shortly")
        return session_out(created)
    return session_out(RealtimeVoiceSession.objects.create(chat=chat, user=request.auth, state=state))


@router.get("/realtime-voice/sessions/{session_id}")
def get_voice_session(request, session_id: str):
    return session_out(owned_session(request.auth, session_id))


@router.get("/realtime-voice/sessions/{session_id}/time")
def voice_time(request, session_id: str, activity_id: str | None = None):
    session = owned_session(request.auth, session_id)
    return current_time(session.id, activity_id)


@router.post("/realtime-voice/sessions/{session_id}/end")
def end_session(request, session_id: str):
    session = owned_session(request.auth, session_id)
    end_voice_session(session.pk)
    session.refresh_from_db()
    return session_out(session)


@router.post("/realtime-voice/sessions/{session_id}/standby")
def request_standby(request, session_id: str):
    session = owned_session(request.auth, session_id)
    require_standby(request.auth)
    updated = RealtimeVoiceSession.objects.filter(
        pk=session.pk,
        status="active",
        standby_state="live",
        bridge_started_at__isnull=False,
    ).update(standby_state="requested")
    if not updated:
        raise HttpError(409, "Standby unavailable")
    return session_out(session)


@router.post("/realtime-voice/sessions/{session_id}/resume")
def resume_session(request, session_id: str):
    session = owned_session(request.auth, session_id)
    require_standby(request.auth)
    from django_ergo.bots import admission_drain

    def _resume():
        locked = RealtimeVoiceSession.objects.select_for_update().get(pk=session.pk)
        if locked.status != "active" or locked.standby_state != "standby" or not locked.bridge_started_at:
            raise HttpError(409, "Resume unavailable")
        now = timezone.now()
        locked.standby_state, locked.resumed_at = "resuming", now
        locked.state = {
            **locked.state,
            "_voice_bridge_lease": {"claim_id": locked.bridge_claim_id, "seen_at": now.isoformat()},
        }
        locked.save(update_fields=["standby_state", "resumed_at", "state"])
        return locked

    if admission_drain.enabled():
        admitted, resumed = admission_drain.admit(_resume)
        if not admitted:
            raise HttpError(503, "Ergonaut is draining for an upgrade; please retry shortly")
        return session_out(resumed)
    with transaction.atomic():
        session = _resume()
    return session_out(session)


@router.post("/realtime-voice/sessions/{session_id}/token")
def token(request, session_id: str):
    from ergonaut.realtime_voice_text import voice_authorization

    session = owned_session(request.auth, session_id)
    from django_ergo.bots import admission_drain

    if admission_drain.is_draining():
        raise HttpError(503, "Ergonaut is draining for an upgrade; please retry shortly")
    if session.status != "active":
        raise HttpError(409, "Voice session ended")
    if bridge_lease_expired(session):
        if reap_abandoned_bridge(session.pk):
            raise HttpError(409, "Voice bridge disconnected")
        session.refresh_from_db()
        if session.status != "active":
            raise HttpError(409, "Voice session ended")
    if session.bridge_started_at:
        if not standby_allowed(request.auth) or session.standby_state != "resuming":
            raise HttpError(409, "Voice session already connected; start a new one")
    if session.state.get("voice_mode") == "native":
        raise HttpError(409, "Legacy native voice mode is retired; start a new voice session.")
    try:
        voice_authorization(session.chat, session.user)
    except ValueError as exc:
        raise HttpError(409, str(exc)) from None
    url, key, secret = settings.LIVEKIT_URL, settings.LIVEKIT_API_KEY, settings.LIVEKIT_API_SECRET
    if not all((url, key, secret)):
        raise HttpError(503, "Realtime voice is not configured")
    from livekit import api

    grant = api.VideoGrants(
        room_join=True,
        room=f"{settings.REALTIME_VOICE_ROOM_PREFIX}{session.id}",
        can_publish=True,
        can_publish_sources=["microphone"],
        can_publish_data=False,
        can_subscribe=True,
    )
    access = (
        api.AccessToken(key, secret)
        .with_identity(f"user-{request.auth.pk}")
        .with_ttl(timedelta(minutes=5))
        .with_grants(grant)
        .with_room_config(
            api.RoomConfiguration(agents=[api.RoomAgentDispatch(agent_name=settings.REALTIME_VOICE_AGENT_NAME)])
        )
    )
    return {"url": url, "token": access.to_jwt()}


@router.get("/realtime-voice/sessions/{session_id}/events")
def events(request, session_id: str):
    return session_out(owned_session(request.auth, session_id))["events"]


# Browser-observed playback transitions: evidence for "I heard nothing", never proof of hearing.
CLIENT_AUDIO_STATUSES = {
    "track_subscribed": "Browser subscribed to the assistant's audio track.",
    "playback_started": "Browser started playing assistant audio; hearing is not confirmed.",
    "playback_blocked": "Browser blocked assistant audio playback.",
    "playback_failed": "Browser could not play assistant audio.",
    "sound_enabled": "Sound was enabled from the call page.",
    "audio_arriving": "Assistant audio is arriving in the browser (signal level detected).",
    "turn_unplayed": "An assistant turn finished before the browser confirmed playback.",
}
MAX_CLIENT_AUDIO_EVENTS = 40
CLIENT_AUDIO_ID = re.compile(r"[A-Za-z0-9_-]{1,80}")
CLIENT_AUDIO_DETAIL = re.compile(r"[A-Za-z0-9 ._:/()-]{0,120}")


class ClientAudioIn(Schema):
    event_id: str
    status: str
    detail: str = ""


@router.post("/realtime-voice/sessions/{session_id}/client-audio")
def client_audio(request, session_id: str, data: ClientAudioIn):
    """Record one bounded browser playback report for an active session."""
    session = owned_session(request.auth, session_id)
    if (
        data.status not in CLIENT_AUDIO_STATUSES
        or not CLIENT_AUDIO_ID.fullmatch(data.event_id)
        or not CLIENT_AUDIO_DETAIL.fullmatch(data.detail)
    ):
        raise HttpError(400, "Invalid client audio report")
    detail = data.detail.strip()
    text = CLIENT_AUDIO_STATUSES[data.status] + (f" ({detail})" if detail else "")
    event_id = f"client-audio:{data.event_id}"
    with transaction.atomic():
        locked = RealtimeVoiceSession.objects.select_for_update().get(pk=session.pk)
        if locked.status != "active":
            raise HttpError(409, "Voice session ended")
        if not locked.events.filter(event_id=event_id).exists() and (
            locked.events.filter(kind="client_audio").count() >= MAX_CLIENT_AUDIO_EVENTS
        ):
            return {"recorded": False}
        try:
            record_event(locked.pk, event_id, "client_audio", text)
        except ValueError as exc:
            raise HttpError(409, "Client audio report ID already used") from exc
    return {"recorded": True}


class ClientLifecycleIn(Schema):
    event_id: str
    boundary: str
    reason: int | None = None
    visibility: str = "unknown"


@router.post("/realtime-voice/sessions/{session_id}/client-lifecycle")
def client_lifecycle(request, session_id: str, data: ClientLifecycleIn):
    """Owner-reported transport facts, never a lifecycle command or proof of user action."""
    session = owned_session(request.auth, session_id)
    if (
        not CLIENT_AUDIO_ID.fullmatch(data.event_id)
        or data.boundary not in ("browser_disconnected", "browser_visibility", "browser_pagehide")
        or data.visibility not in ("visible", "hidden", "unknown")
    ):
        raise HttpError(400, "Invalid client lifecycle report")
    event = record_lifecycle(
        session.pk,
        None,
        data.boundary,
        event_id=data.event_id,
        reason=rtc_reason(data.reason),
        visibility=data.visibility,
    )
    return {"recorded": event is not None}
