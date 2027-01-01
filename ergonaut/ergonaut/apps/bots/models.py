"""What people did through bot pages."""

import uuid

from django.conf import settings
from django.db import models


class PageActionCall(models.Model):
    """One run of a bot's page action (``@page_action``), called from a page by a viewer.

    Calls that ran are recorded, whether they worked or not; calls refused before the
    function ran (unknown action, bad arguments, approval asked for) are not. When the
    page was opened from a chat, the bot sees its latest calls on its next turn (see
    ``ergonaut.apps.bots.pageactions``).
    """

    bot = models.CharField(max_length=200, db_index=True)
    action = models.CharField(max_length=200)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="page_action_calls")
    session = models.ForeignKey(
        "django_ergo.ConversationSession",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="page_action_calls",
    )
    page = models.CharField(max_length=500, blank=True)  # a bot-folder path or a chat file's id
    args = models.JSONField(default=dict, blank=True)
    result = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    approved = models.BooleanField(default=False)  # the viewer confirmed it first
    duration_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=["session", "created_at"])]

    def __str__(self):
        return f"{self.user} ran {self.bot}.{self.action}"

    @property
    def ok(self) -> bool:
        return not self.error


class IllustrationJob(models.Model):
    """A durable request to generate one static chat illustration."""

    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        RETRYING = "retrying", "Retrying"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        "django_ergo.ConversationSession", on_delete=models.CASCADE, related_name="illustration_jobs"
    )
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="illustration_jobs")
    request_key = models.CharField(max_length=64)
    snapshot_digest = models.CharField(max_length=64)
    as_of_line = models.IntegerField()
    evidence = models.JSONField()
    selected = models.JSONField(default=list)
    custom = models.TextField(blank=True)
    # The selected suggestions as shown to the user (id, title, purpose, kind) plus the free-form request.
    topics = models.JSONField(default=list)
    status = models.CharField(max_length=12, choices=Status, default=Status.QUEUED, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    task_id = models.CharField(max_length=100, blank=True)
    run_token = models.UUIDField(default=uuid.uuid4, editable=False)
    attachment = models.ForeignKey(
        "django_ergo.ConversationAttachment",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    summary = models.CharField(max_length=500, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["session", "created_at"])]
        constraints = [
            models.UniqueConstraint(fields=["session", "user", "request_key"], name="unique_illustration_job")
        ]


class VoiceRateLimit(models.Model):
    """Per-user fixed-window transcription counters; no audio or transcript is stored."""

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True)
    classify_minute = models.BigIntegerField(default=0)
    classify_count = models.PositiveIntegerField(default=0)
    minute = models.BigIntegerField(default=0)
    minute_count = models.PositiveIntegerField(default=0)
    day = models.BigIntegerField(default=0)
    day_count = models.PositiveIntegerField(default=0)


class RealtimeVoiceSession(models.Model):
    """A logical voice conversation, independent of transport reconnects."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    chat = models.ForeignKey("django_ergo.ConversationSession", on_delete=models.CASCADE, related_name="voice_sessions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="realtime_voice_sessions")
    status = models.CharField(max_length=12, default="active")
    state = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    # First connection timestamp, stable across standby/resume; never a deadline.
    bridge_started_at = models.DateTimeField(null=True, blank=True)
    standby_state = models.CharField(max_length=16, default="live")
    standby_at = models.DateTimeField(null=True, blank=True)
    resumed_at = models.DateTimeField(null=True, blank=True)
    bridge_claim_id = models.CharField(max_length=32, blank=True, default="")


class RealtimeVoiceLedgerEntry(models.Model):
    """One durable protocol-scoped identity, rather than a session-sized JSON archive.

    Native interpretation and alternate finalized STT/output bindings bound each
    data payload before writing it. Identity hashes
    keep lookups indexable even for compound provider/claim identities; the exact
    identity is retained and checked rather than trusting hash equality.
    """

    session = models.ForeignKey(RealtimeVoiceSession, on_delete=models.CASCADE, related_name="native_ledger")
    namespace = models.CharField(max_length=16)
    key_sha256 = models.CharField(max_length=64)
    identity = models.TextField()
    data = models.JSONField(default=dict)
    pending = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "namespace", "key_sha256"], name="unique_voice_ledger_identity")
        ]
        indexes = [
            models.Index(fields=["session", "namespace", "-id"], name="voice_ledger_recent"),
            models.Index(fields=["session", "pending"], name="voice_ledger_pending"),
        ]


class RealtimeVoiceEvent(models.Model):
    session = models.ForeignKey(RealtimeVoiceSession, on_delete=models.CASCADE, related_name="events")
    event_id = models.CharField(max_length=200)
    kind = models.CharField(max_length=40)
    text = models.TextField()
    delivery = models.CharField(max_length=20, default="unknown")
    created_at = models.DateTimeField(auto_now_add=True)
    received_at = models.DateTimeField(null=True, blank=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    client_event_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "event_id"], name="unique_realtime_voice_event")]


class RealtimeVoiceActivity(models.Model):
    """A user-reported action, anchored to when its report reached Django."""

    session = models.ForeignKey(RealtimeVoiceSession, on_delete=models.CASCADE, related_name="activities")
    event = models.OneToOneField(RealtimeVoiceEvent, on_delete=models.CASCADE, related_name="activity")
    description = models.TextField()


class RealtimeVoiceDelegation(models.Model):
    session = models.ForeignKey(RealtimeVoiceSession, on_delete=models.CASCADE, related_name="delegations")
    event_id = models.CharField(max_length=200)
    text = models.TextField()
    message = models.OneToOneField(
        "django_ergo.ThreadMessage", on_delete=models.CASCADE, related_name="voice_delegation"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "event_id"], name="unique_voice_delegation")]


class StudioBridgeNonce(models.Model):
    """Durable per-service replay protection nonces across Ergonaut web pods."""

    service_id = models.CharField(max_length=100)
    nonce = models.CharField(max_length=128)
    request_timestamp = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["service_id", "nonce"], name="unique_studio_bridge_nonce")]
        indexes = [models.Index(fields=["service_id", "expires_at"], name="studio_bridge_nonce_exp")]


class StudioBridgeJob(models.Model):
    """Durable Studio render bridge job bound to verified account, project, script hash, and owner session."""

    class Status(models.TextChoices):
        ENQUEUED = "enqueued", "Enqueued"
        AUTHORIZED_FREE = "authorized_free", "Authorized Free"
        IN_PROGRESS = "in_progress", "In Progress"
        COMPLETED = "completed", "Completed"
        PARTIAL = "partial", "Partial"
        FAILED = "failed", "Failed"
        PAUSED = "paused", "Paused"
        REVOKED = "revoked", "Revoked"
        UNCERTAIN = "uncertain", "Uncertain"
        ADMITTED = "admitted", "Admitted"
        AWAITING_APPROVAL = "awaiting_approval", "Awaiting Approval"
        REFUSED = "refused", "Refused"
        CLOSED_NO_WORK = "closed_no_work", "Closed with no queue work recorded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    successor_of = models.OneToOneField(
        "self", null=True, blank=True, on_delete=models.PROTECT, related_name="successor"
    )
    service_id = models.CharField(max_length=100, db_index=True)
    credential_slot = models.CharField(max_length=16)
    credential_fingerprint = models.CharField(max_length=16)
    idempotency_key = models.CharField(max_length=128)
    request_sha256 = models.CharField(max_length=64)

    studio_account_id = models.CharField(max_length=128, db_index=True)
    mapped_telegram_user_id = models.BigIntegerField()
    mapped_role = models.CharField(max_length=64)
    policy_version = models.CharField(max_length=64)
    policy_sha256 = models.CharField(max_length=64)

    owning_user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="studio_bridge_jobs"
    )
    owning_session = models.ForeignKey(
        "django_ergo.ConversationSession", on_delete=models.PROTECT, related_name="studio_bridge_jobs"
    )
    bot_name = models.CharField(max_length=100)

    studio_project_id = models.CharField(max_length=128, db_index=True)
    storytime_project = models.CharField(max_length=90, db_index=True)
    episode = models.CharField(max_length=40)
    handoff_id = models.CharField(max_length=128)
    script_revision = models.PositiveIntegerField()
    script_content_sha256 = models.CharField(max_length=64)
    bible_content_sha256 = models.CharField(max_length=64, blank=True, default="")
    season_content_sha256 = models.CharField(max_length=64, blank=True, default="")
    script_approval_ref = models.CharField(max_length=255, blank=True, default="")

    origin_channel = models.CharField(max_length=32, default="studio")
    origin_request_id = models.CharField(max_length=128, blank=True, default="")
    source_job_label = models.CharField(max_length=120)

    kind = models.CharField(max_length=16, default="image")
    route_provider = models.CharField(max_length=40, default="ryan-h3")
    route_model = models.CharField(max_length=64, default="h3")
    cost_basis = models.CharField(max_length=128, blank=True, default="")
    authorized_free = models.BooleanField(default=False)
    free_authorization_id = models.CharField(max_length=64, blank=True, default="")
    auto_drain_enabled = models.BooleanField(default=False)
    max_in_flight = models.PositiveSmallIntegerField(default=2)
    max_attempts = models.PositiveSmallIntegerField(default=1)
    is_fixture = models.BooleanField(default=False)

    # PR #457 service intake: the exact request bytes and the outbox we last saw.
    intake_request_id = models.CharField(max_length=128, blank=True, default="")
    intake_body = models.TextField(blank=True, default="")
    intake_body_sha256 = models.CharField(max_length=64, blank=True, default="")
    intake_status = models.CharField(max_length=32, blank=True, default="")
    intake_response = models.JSONField(default=dict, blank=True)

    status = models.CharField(max_length=32, choices=Status.choices, default=Status.ENQUEUED, db_index=True)
    paused = models.BooleanField(default=False)
    pause_reason = models.CharField(max_length=500, blank=True, default="")
    last_error_code = models.CharField(max_length=64, blank=True, default="")
    last_error_message = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(fields=["service_id", "idempotency_key"], name="unique_studio_bridge_idempotency"),
        ]
        indexes = [
            models.Index(fields=["studio_project_id", "episode", "created_at"], name="studio_bridge_proj_ep"),
            models.Index(fields=["service_id", "status"], name="studio_bridge_svc_status"),
        ]


class StudioBridgeClosure(models.Model):
    """Immutable evidence that a stalled job was closed with no queue work recorded.

    Written only by ``studio_bridge.closure`` (an operator command). Database triggers make this
    row, the closed job, its intents and their queue bindings unchangeable. It records what the
    receiver could read; it does not assert that no provider ever saw the work.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.OneToOneField(StudioBridgeJob, on_delete=models.PROTECT, related_name="closure")
    criterion = models.CharField(max_length=80)
    evidence = models.JSONField()
    evidence_sha256 = models.CharField(max_length=64)
    authorization_ref = models.CharField(max_length=255)
    operator = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)


class StudioBridgeQueueBinding(models.Model):
    """Persistent collision and fingerprint guard for queue identifiers."""

    storytime_project = models.CharField(max_length=128)
    episode = models.CharField(max_length=128)
    queue_intent_id = models.CharField(max_length=56)
    original_intent_id = models.CharField(max_length=64)
    fingerprint = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["queue_intent_id"],
                name="unique_bridge_queue_binding",
            ),
        ]


class StudioBridgeIntent(models.Model):
    """One finite executable H3 shot intent bound to a ``StudioBridgeJob``."""

    job = models.ForeignKey(StudioBridgeJob, on_delete=models.CASCADE, related_name="intents")
    position = models.PositiveSmallIntegerField()
    intent_id = models.CharField(max_length=64)
    shot = models.CharField(max_length=80)
    revision = models.PositiveIntegerField(default=1)
    attempt = models.PositiveSmallIntegerField(default=1)
    max_attempts = models.PositiveSmallIntegerField(default=1)
    prompt = models.TextField()
    aspect_ratio = models.CharField(max_length=16, default="16:9")
    megapixels = models.CharField(max_length=16, blank=True, default="")
    expand_prompt = models.BooleanField(default=False)
    seed = models.BigIntegerField()
    # Kind-specific normalized parameters (video: speed/first frame; speech: voice/language). Empty for image.
    spec = models.JSONField(default=dict, blank=True)
    fingerprint = models.CharField(max_length=64)
    queue_fingerprint = models.CharField(max_length=64, blank=True, default="")
    state = models.CharField(max_length=40, default="queued", db_index=True)
    provider_ref = models.CharField(max_length=128, blank=True, default="")
    closed_out = models.BooleanField(default=False)
    reconciliation_required = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("position",)
        constraints = [
            models.UniqueConstraint(fields=["job", "intent_id"], name="unique_studio_bridge_job_intent"),
            models.UniqueConstraint(fields=["job", "position"], name="unique_studio_bridge_job_pos"),
        ]
        indexes = [models.Index(fields=["intent_id", "fingerprint"], name="studio_bridge_intent_fp")]


class StudioBridgeArtifact(models.Model):
    """Verified artifact bound to its originating job, intent, project, script hash, and fixture flag."""

    class Kind(models.TextChoices):
        VERIFIED_RENDER = "verified_render", "Verified Render"
        SYNTHETIC_FIXTURE = "synthetic_fixture", "Synthetic Fixture"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    job = models.ForeignKey(StudioBridgeJob, on_delete=models.CASCADE, related_name="artifacts")
    intent = models.OneToOneField(StudioBridgeIntent, on_delete=models.CASCADE, related_name="artifact")
    studio_project_id = models.CharField(max_length=128, db_index=True)
    storytime_project = models.CharField(max_length=90)
    episode = models.CharField(max_length=40)
    script_revision = models.PositiveIntegerField()
    script_content_sha256 = models.CharField(max_length=64)
    artifact_kind = models.CharField(max_length=32, choices=Kind.choices)
    is_fixture = models.BooleanField(default=False)
    content_type = models.CharField(max_length=64)
    sha256 = models.CharField(max_length=64)
    size_bytes = models.PositiveIntegerField()
    width = models.PositiveIntegerField(null=True, blank=True)
    height = models.PositiveIntegerField(null=True, blank=True)
    storage_relpath = models.CharField(max_length=500)
    verified_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at",)
        indexes = [models.Index(fields=["job", "studio_project_id"], name="studio_bridge_art_job_proj")]


class StudioBridgeAuditEvent(models.Model):
    """Append-only non-secret audit trail of bridge authorizations, operations, and denials."""

    job = models.ForeignKey(
        StudioBridgeJob, null=True, blank=True, on_delete=models.SET_NULL, related_name="audit_events"
    )
    service_id = models.CharField(max_length=100, blank=True, default="")
    credential_slot = models.CharField(max_length=16, blank=True, default="")
    credential_fingerprint = models.CharField(max_length=16, blank=True, default="")
    studio_account_id = models.CharField(max_length=128, blank=True, default="")
    mapped_telegram_user_id = models.BigIntegerField(null=True, blank=True)
    mapped_role = models.CharField(max_length=64, blank=True, default="")
    studio_project_id = models.CharField(max_length=128, blank=True, default="")
    operation = models.CharField(max_length=32)
    outcome = models.CharField(max_length=32)
    reason_code = models.CharField(max_length=64, blank=True, default="")
    detail = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=["service_id", "created_at"], name="studio_bridge_audit_svc")]
