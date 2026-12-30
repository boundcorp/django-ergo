"""0072 and 0073 (media request and content columns, then their index) under
interruption: a lock held by an open transaction, and a stop after the
concurrent build but before Django records the migration."""

import threading
from time import monotonic
from time import sleep
from unittest.mock import patch

import pytest
from django.db import OperationalError
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from django.utils import timezone

APP = "django_ergo"
BEFORE = (APP, "0071_external_service_request")
COLUMNS = (APP, "0072_telegram_media_request_content")
INDEX_MIGRATION = (APP, "0073_telegram_media_request_content_index")
TABLE = "django_ergo_telegrammediadelivery"
INDEX = "django_ergo_tgmedia_req_sha"


class StoppedBeforeRecordingError(Exception):
    """A stop after 0073's build, before Django records the migration."""


def _raw():
    raw = connection.Database.connect(**connection.get_connection_params())
    raw.autocommit = True
    return raw


def _fetch(conn, sql, args=()):
    with conn.cursor() as cursor:
        cursor.execute(sql, args)
        return cursor.fetchall() if cursor.description else None


def _columns():
    return {
        row[0]
        for row in _fetch(
            connection,
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = %s "
            "AND column_name IN ('room_request', 'content_sha256')",
            [TABLE],
        )
    }


def _index():
    return _fetch(
        connection,
        "SELECT indisvalid, indisready FROM pg_index "
        "WHERE indexrelid = to_regclass(%s)",
        [INDEX],
    )


def _recorded(migration):
    return _fetch(
        connection,
        "SELECT count(*) FROM django_migrations WHERE app = %s AND name = %s",
        list(migration),
    ) == [(1,)]


def _seed(state):
    model = state.apps.get_model(APP, "TelegramMediaDelivery")
    model.objects.create(
        operation_key="seeded-before-0072",
        bot_name="synthetic",
        chat_id=-10,
        filename="render.mp4",
        state="sent",
        claimed_at=timezone.now(),
    )


def _restore():
    if not _recorded(INDEX_MIGRATION):
        _fetch(connection, f"DROP INDEX IF EXISTS {INDEX}")
    executor = MigrationExecutor(connection)
    executor.migrate(executor.loader.graph.leaf_nodes())


@pytest.mark.skipif(connection.vendor != "postgresql", reason="PostgreSQL locks")
@pytest.mark.django_db(transaction=True)
def test_0072_gives_up_on_a_held_table_lock_and_retries_cleanly():
    """An open transaction holding the media table's lock makes 0072 fail
    with a lock timeout instead of queueing reads and writes behind its ALTER
    indefinitely; the retry after the holder ends succeeds."""
    try:
        _seed(MigrationExecutor(connection).migrate([BEFORE]))
        blocker = _raw()
        blocker.autocommit = False
        _fetch(blocker, f"SELECT count(*) FROM {TABLE}")  # holds AccessShareLock
        observed = {}

        def queue_behind_the_alter():
            try:
                with _raw() as watcher:
                    deadline = monotonic() + 10
                    while not _fetch(
                        watcher,
                        "SELECT 1 FROM pg_locks WHERE relation = to_regclass(%s) "
                        "AND mode = 'AccessExclusiveLock' AND NOT granted",
                        [TABLE],
                    ):
                        assert monotonic() < deadline, "0072 never waited on the lock"
                        sleep(0.02)
                    # Generous bound: without a migration lock timeout these
                    # would wait as long as the blocker stays open.
                    _fetch(watcher, "SET lock_timeout = '15s'")
                    start = monotonic()
                    observed["read"] = _fetch(watcher, f"SELECT count(*) FROM {TABLE}")
                    _fetch(
                        watcher,
                        f"UPDATE {TABLE} SET filename = filename "
                        "WHERE operation_key = 'seeded-before-0072'",
                    )
                    observed["waited"] = monotonic() - start
            except (AssertionError, connection.Database.Error) as error:
                observed["error"] = error
            finally:
                blocker.rollback()
                blocker.close()

        thread = threading.Thread(target=queue_behind_the_alter)
        thread.start()
        try:
            with pytest.raises(OperationalError, match="lock timeout"):
                MigrationExecutor(connection).migrate([COLUMNS])
        finally:
            thread.join(30)
        assert "error" not in observed, observed
        assert observed["read"] == [(1,)]
        assert observed["waited"] < 10, observed
        assert _columns() == set()
        assert not _recorded(COLUMNS)

        MigrationExecutor(connection).migrate([COLUMNS])
        assert _columns() == {"room_request", "content_sha256"}
        assert _recorded(COLUMNS)
    finally:
        _restore()


def _stop_before_recording(record):
    def stop(executor, *args, **kwargs):
        if isinstance(args[0], str):
            key = args[:2]
            forward = args[2] if len(args) > 2 else kwargs.get("forward", True)
        else:
            key = (args[0].app_label, args[0].name)
            forward = args[1] if len(args) > 1 else kwargs.get("forward", True)
        if key == INDEX_MIGRATION and forward:
            raise StoppedBeforeRecordingError
        return record(executor, *args, **kwargs)

    return stop


def test_stop_before_recording_supports_executor_signatures():
    from types import SimpleNamespace
    from unittest.mock import Mock

    record = Mock()
    stop = _stop_before_recording(record)
    migration = SimpleNamespace(app_label=INDEX_MIGRATION[0], name=INDEX_MIGRATION[1])
    with pytest.raises(StoppedBeforeRecordingError):
        stop(None, migration)
    with pytest.raises(StoppedBeforeRecordingError):
        stop(None, *INDEX_MIGRATION, forward=True)
    stop(None, *INDEX_MIGRATION, forward=False)
    record.assert_called_once_with(None, *INDEX_MIGRATION, forward=False)


@pytest.mark.skipif(connection.vendor != "postgresql", reason="CONCURRENTLY")
@pytest.mark.django_db(transaction=True)
def test_0073_retry_accepts_its_built_index_after_a_stop_before_recording():
    """A stop after CREATE INDEX CONCURRENTLY committed but before the
    migration history row leaves a valid index; a fresh retry finishes."""
    try:
        _seed(MigrationExecutor(connection).migrate([COLUMNS]))
        record = MigrationExecutor.record_migration

        stop_before_recording = _stop_before_recording(record)

        with (
            patch.object(MigrationExecutor, "record_migration", stop_before_recording),
            pytest.raises(StoppedBeforeRecordingError),
        ):
            MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert _index() == [(True, True)]
        assert not _recorded(INDEX_MIGRATION)

        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert _index() == [(True, True)]
        assert _recorded(INDEX_MIGRATION)

        MigrationExecutor(connection).migrate([COLUMNS])
        assert _index() == []
        assert _columns() == {"room_request", "content_sha256"}
    finally:
        _restore()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="CONCURRENTLY")
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "definition",
    [
        f"CREATE INDEX {INDEX} ON {TABLE} (content_sha256, room_request)",
        f"CREATE UNIQUE INDEX {INDEX} ON {TABLE} (room_request, content_sha256)",
        f"CREATE INDEX {INDEX} ON {TABLE} (room_request)",
        f"CREATE INDEX {INDEX} ON {TABLE} (room_request, content_sha256) "
        "WHERE room_request IS NOT NULL",
        f"CREATE INDEX {INDEX} ON {TABLE} USING hash (room_request)",
    ],
    ids=["reordered", "unique", "one-column", "partial", "hash"],
)
def test_0073_refuses_an_index_of_its_name_with_another_definition(definition):
    try:
        MigrationExecutor(connection).migrate([COLUMNS])
        _fetch(connection, definition)
        with pytest.raises(RuntimeError, match="another definition"):
            MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert not _recorded(INDEX_MIGRATION)
    finally:
        _restore()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="CONCURRENTLY")
@pytest.mark.django_db(transaction=True)
def test_0073_rebuilds_an_invalid_index_of_its_definition():
    try:
        MigrationExecutor(connection).migrate([COLUMNS])
        # A concurrent build cancelled while it waits for an open writer
        # leaves an INVALID index of exactly this definition.
        writer = _raw()
        writer.autocommit = False
        _fetch(writer, f"UPDATE {TABLE} SET filename = filename")
        try:
            with _raw() as builder:
                _fetch(builder, "SET statement_timeout = '300ms'")
                with pytest.raises(connection.Database.Error):
                    _fetch(
                        builder,
                        f"CREATE INDEX CONCURRENTLY {INDEX} "
                        f"ON {TABLE} (room_request, content_sha256)",
                    )
        finally:
            writer.rollback()
            writer.close()
        assert _index()[0][0] is False
        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert _index() == [(True, True)]
        assert _recorded(INDEX_MIGRATION)
    finally:
        _restore()


# The media table resolves through a later search_path entry (here public,
# behind an empty first schema), so the unqualified CREATE INDEX puts the
# index in public while current_schema() is the first schema.
FIRST = "ergo_first"


def _behind_a_first_schema():
    _fetch(connection, f"CREATE SCHEMA {FIRST}")
    _fetch(connection, f"SET search_path = {FIRST}, public")
    assert _fetch(
        connection,
        "SELECT current_schema(), n.nspname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.oid = to_regclass(%s)",
        [TABLE],
    ) == [(FIRST, "public")]


def _public_index():
    return _fetch(
        connection,
        "SELECT indisvalid, indisready, indexrelid FROM pg_index "
        "WHERE indexrelid = to_regclass(%s)",
        [f"public.{INDEX}"],
    )


def _restore_search_path():
    _fetch(connection, "RESET search_path")
    _fetch(connection, f"DROP SCHEMA IF EXISTS {FIRST} CASCADE")
    _restore()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="search_path")
@pytest.mark.django_db(transaction=True)
def test_0073_retry_finds_its_index_in_the_tables_later_schema():
    """With the table in a later search_path schema, a retry after a stop
    before recording accepts the exact valid index in the table's schema."""
    try:
        _seed(MigrationExecutor(connection).migrate([COLUMNS]))
        _behind_a_first_schema()
        record = MigrationExecutor.record_migration

        stop_before_recording = _stop_before_recording(record)

        with (
            patch.object(MigrationExecutor, "record_migration", stop_before_recording),
            pytest.raises(StoppedBeforeRecordingError),
        ):
            MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        [(valid, ready, built)] = _public_index()
        assert (valid, ready) == (True, True)
        assert not _recorded(INDEX_MIGRATION)

        connection.close()
        _fetch(connection, f"SET search_path = {FIRST}, public")
        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert _public_index() == [(True, True, built)]
        assert _recorded(INDEX_MIGRATION)
    finally:
        _restore_search_path()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="search_path")
@pytest.mark.django_db(transaction=True)
def test_0073_rebuilds_an_invalid_index_in_the_tables_later_schema():
    try:
        MigrationExecutor(connection).migrate([COLUMNS])
        _behind_a_first_schema()
        writer = _raw()
        writer.autocommit = False
        _fetch(writer, f"UPDATE public.{TABLE} SET filename = filename")
        try:
            with _raw() as builder:
                _fetch(builder, "SET statement_timeout = '300ms'")
                with pytest.raises(connection.Database.Error):
                    _fetch(
                        builder,
                        f"CREATE INDEX CONCURRENTLY {INDEX} "
                        f"ON public.{TABLE} (room_request, content_sha256)",
                    )
        finally:
            writer.rollback()
            writer.close()
        [(valid, _, invalid)] = _public_index()
        assert valid is False
        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        [(valid, ready, rebuilt)] = _public_index()
        assert (valid, ready) == (True, True)
        assert rebuilt != invalid
        assert _recorded(INDEX_MIGRATION)
    finally:
        _restore_search_path()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="search_path")
@pytest.mark.django_db(transaction=True)
def test_0073_ignores_a_same_named_index_in_an_earlier_schema():
    """An unrelated index of this name in a schema ahead of the table's does
    not block a fresh apply, and is left alone."""
    try:
        MigrationExecutor(connection).migrate([COLUMNS])
        _behind_a_first_schema()
        _fetch(connection, f"CREATE TABLE {FIRST}.other_table (name text)")
        _fetch(connection, f"CREATE INDEX {INDEX} ON {FIRST}.other_table (name)")
        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert _public_index()[0][:2] == (True, True)
        assert _recorded(INDEX_MIGRATION)
        assert _fetch(
            connection, "SELECT to_regclass(%s) IS NOT NULL", [f"{FIRST}.{INDEX}"]
        ) == [(True,)]
    finally:
        _restore_search_path()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="search_path")
@pytest.mark.django_db(transaction=True)
def test_0073_rollback_drops_its_index_not_an_earlier_schemas():
    """Rolling 0073 back drops the index on the media table in the table's
    schema, not a same-named index that search_path finds first."""
    try:
        MigrationExecutor(connection).migrate([COLUMNS])
        _behind_a_first_schema()
        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert _public_index()[0][:2] == (True, True)
        _fetch(connection, f"CREATE TABLE {FIRST}.other_table (name text)")
        _fetch(connection, f"CREATE INDEX {INDEX} ON {FIRST}.other_table (name)")

        MigrationExecutor(connection).migrate([COLUMNS])
        assert _public_index() == []
        assert not _recorded(INDEX_MIGRATION)
        assert _fetch(
            connection, "SELECT to_regclass(%s) IS NOT NULL", [f"{FIRST}.{INDEX}"]
        ) == [(True,)]
    finally:
        _restore_search_path()


def _index_oid(qualified=INDEX):
    return _fetch(connection, "SELECT to_regclass(%s)::oid", [qualified])[0][0]


class DenyMediaMigrations:
    """A router that keeps migrations off the media model on this database."""

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if (app_label, model_name) == (APP, "telegrammediadelivery"):
            return False
        return None


@pytest.mark.skipif(connection.vendor != "postgresql", reason="CONCURRENTLY")
@pytest.mark.django_db(transaction=True)
def test_0073_leaves_the_index_alone_when_the_router_denies_rollback():
    """With the router denying the media model, rollback neither looks up nor
    drops the index, as Django's AddIndexConcurrently does."""
    try:
        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        built = _index_oid()
        assert built is not None
        with override_settings(DATABASE_ROUTERS=[DenyMediaMigrations()]):
            MigrationExecutor(connection).migrate([COLUMNS])
        assert _index_oid() == built
        assert not _recorded(INDEX_MIGRATION)
    finally:
        _restore()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="CONCURRENTLY")
@pytest.mark.django_db(transaction=True)
def test_0073_leaves_the_index_alone_when_the_router_denies_apply():
    """With the router denying the media model, apply does not inspect,
    drop or refuse an index of this name: it does nothing."""
    try:
        MigrationExecutor(connection).migrate([COLUMNS])
        _fetch(connection, f"CREATE INDEX {INDEX} ON {TABLE} (room_request)")
        existing = _index_oid()
        with override_settings(DATABASE_ROUTERS=[DenyMediaMigrations()]):
            MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert _index_oid() == existing
        assert _recorded(INDEX_MIGRATION)
    finally:
        # Unrecord 0073 (its rollback drops the index on the table), then
        # rebuild it the normal way.
        MigrationExecutor(connection).migrate([COLUMNS])
        _restore()


# A valid PostgreSQL schema name containing a double quote, behind an empty
# first schema so the table resolves through a later search_path entry.
QUOTED = 'ergo"later'
QUOTED_SQL = '"ergo""later"'


def _in_a_quoted_schema():
    _fetch(connection, f"CREATE SCHEMA {FIRST}")
    _fetch(connection, f"CREATE SCHEMA {QUOTED_SQL}")
    _fetch(connection, f"ALTER TABLE public.{TABLE} SET SCHEMA {QUOTED_SQL}")
    _fetch(connection, f"SET search_path = {FIRST}, {QUOTED_SQL}, public")
    assert _fetch(
        connection,
        "SELECT n.nspname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.oid = to_regclass(%s)",
        [TABLE],
    ) == [(QUOTED,)]


def _quoted_index():
    return _fetch(
        connection,
        "SELECT indisvalid, indisready, indexrelid FROM pg_index "
        "WHERE indexrelid = to_regclass(%s)",
        [f"{QUOTED_SQL}.{INDEX}"],
    )


def _restore_quoted_schema():
    _fetch(connection, "RESET search_path")
    if _fetch(connection, "SELECT to_regclass(%s)", [f"{QUOTED_SQL}.{TABLE}"])[0][0]:
        _fetch(connection, f"ALTER TABLE {QUOTED_SQL}.{TABLE} SET SCHEMA public")
    _fetch(connection, f"DROP SCHEMA IF EXISTS {QUOTED_SQL} CASCADE")
    _fetch(connection, f"DROP SCHEMA IF EXISTS {FIRST} CASCADE")
    _restore()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="search_path")
@pytest.mark.django_db(transaction=True)
def test_0073_rolls_back_in_a_schema_whose_name_has_a_double_quote():
    try:
        MigrationExecutor(connection).migrate([COLUMNS])
        _in_a_quoted_schema()
        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        assert _quoted_index()[0][:2] == (True, True)
        MigrationExecutor(connection).migrate([COLUMNS])
        assert _quoted_index() == []
        assert not _recorded(INDEX_MIGRATION)
    finally:
        _restore_quoted_schema()


@pytest.mark.skipif(connection.vendor != "postgresql", reason="search_path")
@pytest.mark.django_db(transaction=True)
def test_0073_rebuilds_an_invalid_index_in_a_schema_whose_name_has_a_double_quote():
    try:
        MigrationExecutor(connection).migrate([COLUMNS])
        _in_a_quoted_schema()
        writer = _raw()
        writer.autocommit = False
        _fetch(writer, f"UPDATE {QUOTED_SQL}.{TABLE} SET filename = filename")
        try:
            with _raw() as builder:
                _fetch(builder, "SET statement_timeout = '300ms'")
                with pytest.raises(connection.Database.Error):
                    _fetch(
                        builder,
                        f"CREATE INDEX CONCURRENTLY {INDEX} "
                        f"ON {QUOTED_SQL}.{TABLE} (room_request, content_sha256)",
                    )
        finally:
            writer.rollback()
            writer.close()
        [(valid, _, invalid)] = _quoted_index()
        assert valid is False
        MigrationExecutor(connection).migrate([INDEX_MIGRATION])
        [(valid, ready, rebuilt)] = _quoted_index()
        assert (valid, ready) == (True, True)
        assert rebuilt != invalid
        assert _recorded(INDEX_MIGRATION)
    finally:
        _restore_quoted_schema()
