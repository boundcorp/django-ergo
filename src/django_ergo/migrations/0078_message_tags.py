# Generated cleanly as a purely additive migration off 0077_decisioncall.

import django.contrib.postgres.fields
import django.contrib.postgres.indexes
import django.db.models.deletion
from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    # Release the short additive DDL locks before building the live-table index.
    atomic = False

    dependencies = [
        ("django_ergo", "0077_decisioncall"),
    ]

    operations = [
        migrations.AddField(
            model_name="conversationsession",
            name="message_tagging_enabled",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AddField(
            model_name="sessionmessage",
            name="tags",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=200),
                blank=True,
                default=list,
                db_default=[],
            ),
        ),
        AddIndexConcurrently(
            model_name="sessionmessage",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["tags"],
                name="message_tags_gin",
            ),
        ),
        migrations.CreateModel(
            name="MessageTag",
            fields=[
                (
                    "id",
                    models.AutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("key", models.CharField(max_length=64)),
                ("value", models.CharField(blank=True, default="", max_length=128)),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("user", "User"),
                            ("lens", "Lens"),
                            ("agent", "Agent"),
                            ("decision", "Decision"),
                        ],
                        max_length=10,
                    ),
                ),
                ("confidence", models.FloatField(blank=True, null=True)),
                ("actor", models.CharField(blank=True, default="", max_length=120)),
                ("reason", models.CharField(blank=True, default="", max_length=300)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "removed_at",
                    models.DateTimeField(blank=True, default=None, null=True),
                ),
                (
                    "removed_by",
                    models.CharField(blank=True, default="", max_length=120),
                ),
                (
                    "message",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="message_tags",
                        to="django_ergo.sessionmessage",
                    ),
                ),
                (
                    "session",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="message_tags",
                        to="django_ergo.conversationsession",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["session", "key", "value", "removed_at"],
                        name="msg_tag_sess_kv_rem_idx",
                    ),
                    models.Index(
                        fields=["message", "removed_at"],
                        name="msg_tag_msg_rem_idx",
                    ),
                    models.Index(
                        fields=["key", "value"],
                        name="msg_tag_kv_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("removed_at__isnull", True)),
                        fields=("message", "key", "value"),
                        name="unique_active_message_tag",
                    ),
                ],
            },
        ),
    ]
