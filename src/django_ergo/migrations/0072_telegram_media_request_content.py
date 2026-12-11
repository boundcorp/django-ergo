# Additive only: two nullable columns with no default, a catalog-only change
# on PostgreSQL (no rewrite, no scan). Rows recorded before this migration keep
# NULLs (no backfill). The index on them is built by 0073, after this commits,
# so the table's exclusive lock is held only for the two ALTERs.
#
# On PostgreSQL the transaction first sets a local lock_timeout. If an open
# transaction holds a lock on the table, the ALTER waits at most that long, so
# media reads and writes queued behind it are held at most that long too. The
# migration then fails with a lock timeout, rolls back without a history row,
# and is retried as is. Rollback sets the same timeout before it drops the
# columns. Rollback:
#   python manage.py migrate django_ergo 0071_external_service_request

from django.db import migrations
from django.db import models

LOCK_TIMEOUT = "5s"


def set_lock_timeout(apps, schema_editor):
    """``SET LOCAL lock_timeout`` for this migration's transaction, PostgreSQL only."""
    if schema_editor.connection.vendor != "postgresql":
        return
    schema_editor.execute("SET LOCAL lock_timeout = '%s'" % LOCK_TIMEOUT)


class Migration(migrations.Migration):
    dependencies = [
        ("django_ergo", "0071_external_service_request"),
    ]

    operations = [
        # Forwards runs first; backwards runs the last operation first.
        migrations.RunPython(set_lock_timeout, migrations.RunPython.noop),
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
        migrations.RunPython(migrations.RunPython.noop, set_lock_timeout),
    ]
