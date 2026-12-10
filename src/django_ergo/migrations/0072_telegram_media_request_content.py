# Additive only: two nullable columns and one index. Rows recorded before this
# migration keep NULLs (no backfill). Rollback:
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
        migrations.AddIndex(
            model_name="telegrammediadelivery",
            index=models.Index(
                fields=["room_request", "content_sha256"],
                name="django_ergo_tgmedia_req_sha",
            ),
        ),
    ]
