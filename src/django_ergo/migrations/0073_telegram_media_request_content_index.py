# The (room_request, content_sha256) index, built with CREATE INDEX
# CONCURRENTLY on PostgreSQL: it takes SHARE UPDATE EXCLUSIVE, so media claims
# and sweeps keep reading and writing the table during the build. Not atomic
# (CONCURRENTLY cannot run in a transaction), so a retry finds what an earlier
# run left. A build interrupted earlier leaves an INVALID index of this name,
# which is dropped and built again. A run interrupted after the build but
# before Django recorded the migration leaves a VALID index; when its
# definition is exactly this index's, the build is done and is not repeated.
# An index of this name with any other definition stops the migration.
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
        model = to_state.apps.get_model(app_label, self.model_name)
        columns = [model._meta.get_field(name).column for name in self.index.fields]
        # The definition PostgreSQL reports for exactly this index: this name,
        # table and columns in this order, btree, not unique, no predicate.
        expected = (
            "CREATE INDEX %I ON %I.%I USING btree ("
            + ", ".join(["%I"] * len(columns))
            + ")"
        )
        with schema_editor.connection.cursor() as cursor:
            cursor.execute(
                "SELECT i.indisvalid, pg_get_indexdef(i.indexrelid), "
                "format(%s::text, %s::text, current_schema(), %s::text"
                + ", %s::text"
                * len(columns)
                + ") FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = %s "
                "AND c.relnamespace = current_schema()::regnamespace",
                [expected, self.index.name, model._meta.db_table, *columns]
                + [self.index.name],
            )
            existing = cursor.fetchone()
        if existing is not None:
            valid, definition, expected = existing
            if definition != expected:
                raise RuntimeError(
                    "Index %s already exists with another definition: %s "
                    "(expected %s). Drop or rename it, then migrate again."
                    % (self.index.name, definition, expected)
                )
            if valid:
                # Built by an earlier run that stopped before it was recorded.
                return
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
