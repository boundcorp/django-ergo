"""Durable channel receipts without importing the Telegram transport."""

from django.db import models


class TelegramMediaDelivery(models.Model):
    """One Telegram media upload operation, claimed before it is sent.

    The at-most-once record behind ``TelegramPlugin.deliver_media``: one row
    per ``operation_key`` (unique), never evicted while the operation could be
    replayed. Only confirmed (``sent``) or refused (``rejected``) rows older
    than ``KEEP_MEDIA_RECORDS`` are ever removed; ``sending`` and ``uncertain``
    rows stay. ``notice`` is the "may already be here" notice's own state
    (``TelegramPlugin`` notice states: ``due``, ``sending``, ``sent``,
    ``unconfirmed``, ``followup_due``, ``followup_sending``, ``followup_sent``,
    ``followup_unsure``, ``failed``, or ``suppressed`` for a group room, which
    never gets one), kept apart from the upload's so a missed notice is posted
    later. ``notice_attempts`` and ``notice_retry_at`` bound
    and space out its retries.

    ``room_request`` (the group-room request the upload was made for, as its
    upload scope ``room:<bot>:<request key>``) and ``content_sha256`` (the
    source file's hash) are its provenance: an upload of the same bytes for
    the same request is found by them, whatever key it was claimed under.
    Both are NULL on rows recorded before 0072 (and ``room_request`` on
    uploads made for no room request).
    """

    operation_key = models.CharField(max_length=64, unique=True)
    bot_name = models.CharField(max_length=100, blank=True, default="")
    session = models.ForeignKey(
        "django_ergo.ConversationSession",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    chat_id = models.BigIntegerField()
    filename = models.CharField(max_length=255, blank=True, default="")
    state = models.CharField(max_length=16)
    reason = models.CharField(max_length=64, blank=True, default="")
    claimed_at = models.DateTimeField()
    message_id = models.BigIntegerField(null=True, blank=True)
    receipt = models.JSONField(default=dict, blank=True)
    notice = models.CharField(max_length=16, blank=True, default="")
    notice_target = models.JSONField(default=dict, blank=True)
    notice_at = models.DateTimeField(null=True, blank=True)
    notice_attempts = models.PositiveSmallIntegerField(null=True, blank=True)
    notice_retry_at = models.DateTimeField(null=True, blank=True)
    # NULL: recorded before 0072 (and, for room_request, made for no request).
    room_request = models.CharField(max_length=255, null=True, blank=True)  # noqa: DJ001
    content_sha256 = models.CharField(max_length=64, null=True, blank=True)  # noqa: DJ001
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "ergo_telegram"
        db_table = "django_ergo_telegrammediadelivery"
        indexes = [
            models.Index(
                fields=["bot_name", "state", "claimed_at"],
                name="django_ergo_bot_nam_2bd05a_idx",
            ),
            models.Index(
                fields=["bot_name", "notice"], name="django_ergo_bot_nam_8c8a0a_idx"
            ),
            models.Index(
                fields=["room_request", "content_sha256"],
                name="django_ergo_tgmedia_req_sha",
            ),
        ]

    def __str__(self):
        return f"{self.operation_key} {self.state}"


class TelegramNotice(models.Model):
    """A durable runtime notice to a Telegram room/topic (no model turn).

    Used for refusals (``policy_review.announce_refusal``): one row per
    ``notice_key`` (unique, so announcing the same refusal twice posts it
    once), with the same notice states, bounded retries and crash recovery
    as ``TelegramMediaDelivery.notice``. Settled rows older than
    ``KEEP_MEDIA_RECORDS`` are deleted by the plugin's sweep.
    """

    notice_key = models.CharField(max_length=64, unique=True)
    bot_name = models.CharField(max_length=100, blank=True, default="")
    kind = models.CharField(max_length=32, blank=True, default="")
    text = models.TextField()
    notice = models.CharField(max_length=16, default="due")
    notice_target = models.JSONField(default=dict, blank=True)
    notice_at = models.DateTimeField(null=True, blank=True)
    notice_attempts = models.PositiveSmallIntegerField(null=True, blank=True)
    notice_retry_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = "ergo_telegram"
        db_table = "django_ergo_telegramnotice"
        indexes = [
            models.Index(
                fields=["bot_name", "notice"], name="django_ergo_bot_nam_abba97_idx"
            )
        ]

    def __str__(self):
        return f"{self.notice_key} {self.notice}"
