import uuid

from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="AttentionItem",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("subject_type", models.CharField(db_index=True, max_length=120)),
                ("subject_id", models.CharField(db_index=True, max_length=255)),
                (
                    "scope",
                    models.CharField(
                        blank=True, db_index=True, default="", max_length=255
                    ),
                ),
                (
                    "idempotency_key",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                (
                    "kind",
                    models.CharField(db_index=True, default="decision", max_length=100),
                ),
                (
                    "stage",
                    models.CharField(
                        choices=[("advisory", "Advisory"), ("blocking", "Blocking")],
                        db_index=True,
                        default="blocking",
                        max_length=20,
                    ),
                ),
                (
                    "urgency",
                    models.CharField(
                        choices=[
                            ("low", "Low"),
                            ("normal", "Normal"),
                            ("high", "High"),
                            ("critical", "Critical"),
                        ],
                        db_index=True,
                        default="normal",
                        max_length=20,
                    ),
                ),
                ("title", models.CharField(max_length=255)),
                ("summary", models.TextField(blank=True, default="")),
                ("choices", models.JSONField(blank=True, default=list)),
                ("context", models.JSONField(blank=True, default=dict)),
                (
                    "payload_hash",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                (
                    "expires_at",
                    models.DateTimeField(blank=True, db_index=True, null=True),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("open", "Open"),
                            ("resolved", "Resolved"),
                            ("dismissed", "Dismissed"),
                            ("expired", "Expired"),
                            ("superseded", "Superseded"),
                        ],
                        db_index=True,
                        default="open",
                        max_length=20,
                    ),
                ),
                (
                    "resolved_by",
                    models.CharField(blank=True, default="", max_length=255),
                ),
                ("resolved_at", models.DateTimeField(blank=True, null=True)),
                ("resolution_payload", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(
                        fields=["status", "scope", "stage"],
                        name="ergo_attn_status_scope_stage",
                    ),
                    models.Index(
                        fields=["status", "subject_type", "subject_id"],
                        name="ergo_attn_status_subject",
                    ),
                    models.Index(
                        fields=["status", "expires_at"],
                        name="ergo_attn_status_expires",
                    ),
                    models.Index(
                        fields=["status", "-created_at"],
                        name="ergo_attn_status_created",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(
                            ("status", "open"),
                            models.Q(("idempotency_key", ""), _negated=True),
                        ),
                        fields=("subject_type", "subject_id", "idempotency_key"),
                        name="ergo_attention_open_idempotency",
                    ),
                ],
            },
        ),
    ]
