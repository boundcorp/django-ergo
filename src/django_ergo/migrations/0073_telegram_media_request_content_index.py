# The (room_request, content_sha256) index, built with CREATE INDEX
# CONCURRENTLY on PostgreSQL: it takes SHARE UPDATE EXCLUSIVE, so media claims
# and sweeps keep reading and writing the table during the build. Not atomic
# (CONCURRENTLY cannot run in a transaction). A build interrupted earlier
# leaves an INVALID index of this name, which is dropped before the retry.
# Other backends build it the ordinary way. Rollback (drops the index, then
# the columns):
#   python manage.py migrate django_ergo 0071_external_service_request

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations
from django.db import models

INDEX = "django_ergo_tgmedia_req_sha"


class AddIndexConcurrentlyOnPostgres(AddIndexConcurrently):
    """``AddIndexConcurrently`` on PostgreSQL, ``AddIndex`` elsewhere."""

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            migrations.AddIndex.database_forwards(
                self, app_label, schema_editor, from_state, to_state
            )
            return
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = %s AND c.relnamespace = current_schema()::regnamespace "
                "AND NOT i.indisvalid",
                [self.index.name],
            )
            invalid = cursor.fetchone() is not None
        if invalid:
            schema_editor.execute(
                "DROP INDEX CONCURRENTLY IF EXISTS %s"
                % schema_editor.quote_name(self.index.name)
            )
        super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            migrations.AddIndex.database_backwards(
                self, app_label, schema_editor, from_state, to_state
            )
            return
        super().database_backwards(app_label, schema_editor, from_state, to_state)


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("django_ergo", "0072_telegram_media_request_content"),
    ]

    operations = [
        AddIndexConcurrentlyOnPostgres(
            model_name="telegrammediadelivery",
            index=models.Index(
                fields=["room_request", "content_sha256"],
                name=INDEX,
            ),
        ),
    ]
