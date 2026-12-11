# The (room_request, content_sha256) index, built with CREATE INDEX
# CONCURRENTLY on PostgreSQL: it takes SHARE UPDATE EXCLUSIVE, so media claims
# and sweeps keep reading and writing the table during the build. Not atomic
# (CONCURRENTLY cannot run in a transaction), so a retry finds what an earlier
# run left. A build interrupted earlier leaves an INVALID index of this name,
# which is dropped and built again. A run interrupted after the build but
# before Django recorded the migration leaves a VALID index; when its
# definition is exactly this index's, the build is done and is not repeated.
# An index of this name with any other definition stops the migration.
# The index lives in the media table's schema (where the unqualified CREATE
# INDEX puts it), which is not always current_schema(); only an index of this
# name in that schema and on that table counts, and rollback drops only that
# one. Both directions do nothing when the database router denies the media
# model, as Django's own concurrent index operations do. Other backends build
# it the ordinary way. Rollback (drops the index,
# then the columns):
#   python manage.py migrate django_ergo 0071_external_service_request

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations
from django.db import models

INDEX = "django_ergo_tgmedia_req_sha"


class AddIndexConcurrentlyOnPostgres(AddIndexConcurrently):
    """``AddIndexConcurrently`` on PostgreSQL, ``AddIndex`` elsewhere."""

    def _existing(self, schema_editor, model):
        """The media table's schema and this index's row there, if any.

        The unqualified CREATE INDEX resolves the table through search_path
        and puts the index in the table's schema, which need not be
        current_schema(): look for the index there. The row is (valid, on the
        table, its definition, this index's exact definition)."""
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
                "SELECT t.oid, n.nspname FROM pg_class t "
                "JOIN pg_namespace n ON n.oid = t.relnamespace "
                "WHERE t.oid = to_regclass(quote_ident(%s))",
                [model._meta.db_table],
            )
            table = cursor.fetchone()
            if table is None:
                return None, None
            table_oid, schema = table
            cursor.execute(
                "SELECT i.indisvalid, i.indrelid = %s::oid, "
                "pg_get_indexdef(i.indexrelid), "
                "format(%s::text, %s::text, %s::text, %s::text"
                + ", %s::text"
                * len(columns)
                + ") FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relname = %s AND n.nspname = %s",
                [table_oid, expected, self.index.name, schema]
                + [model._meta.db_table, *columns]
                + [self.index.name, schema],
            )
            return schema, cursor.fetchone()

    def _drop(self, schema_editor, schema):
        # PostgreSQL identifier quoting, embedded double quotes doubled:
        # Django's quote_name only wraps the name, so a schema such as
        # "ergo""later" would produce an unterminated identifier.
        qualified = ".".join(
            '"' + part.replace('"', '""') + '"' for part in (schema, self.index.name)
        )
        schema_editor.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {qualified}")

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            migrations.AddIndex.database_forwards(
                self, app_label, schema_editor, from_state, to_state
            )
            return
        model = to_state.apps.get_model(app_label, self.model_name)
        # The router decides before any lookup or DDL, as in Django's own
        # AddIndexConcurrently: a denied model's index is left alone.
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        schema, existing = self._existing(schema_editor, model)
        if existing is not None:
            valid, on_table, definition, expected = existing
            if not on_table or definition != expected:
                raise RuntimeError(
                    "Index %s already exists with another definition: %s "
                    "(expected %s). Drop or rename it, then migrate again."
                    % (self.index.name, definition, expected)
                )
            if valid:
                # Built by an earlier run that stopped before it was recorded.
                return
            self._drop(schema_editor, schema)
        super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor != "postgresql":
            migrations.AddIndex.database_backwards(
                self, app_label, schema_editor, from_state, to_state
            )
            return
        # Drop the index in the table's schema, and only if it is on the
        # table: an unqualified DROP would resolve the name through
        # search_path and could remove another schema's index of this name.
        model = from_state.apps.get_model(app_label, self.model_name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        schema, existing = self._existing(schema_editor, model)
        if existing is not None and existing[1]:
            self._drop(schema_editor, schema)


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
