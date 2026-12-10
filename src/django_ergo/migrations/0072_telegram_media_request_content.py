# Additive only: two nullable columns with no default, a catalog-only change
# on PostgreSQL (no rewrite, no scan). Rows recorded before this migration keep
# NULLs (no backfill). The index on them is built by 0073, after this commits,
# so the table's exclusive lock is held only for the two ALTERs. Rollback:
#   python manage.py migrate django_ergo 0071_external_service_request

from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("django_ergo", "0071_external_service_request"),
    ]

    operations = [
        migrations.AddField(
            model_name="telegrammediadelivery",
            name="room_request",
            field=models.CharField(blank=True, max_length=255, null=True),
        ),
        migrations.AddField(
            model_name="telegrammediadelivery",
            name="content_sha256",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
    ]
