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


@pytest.mark.skipif(connection.vendor != "postgresql", reason="CONCURRENTLY")
@pytest.mark.django_db(transaction=True)
def test_0073_retry_accepts_its_built_index_after_a_stop_before_recording():
    """A stop after CREATE INDEX CONCURRENTLY committed but before the
    migration history row leaves a valid index; a fresh retry finishes."""
    try:
        _seed(MigrationExecutor(connection).migrate([COLUMNS]))
        record = MigrationExecutor.record_migration

        def stop_before_recording(executor, app_label, name, forward=True):
            if (app_label, name) == INDEX_MIGRATION and forward:
                raise StoppedBeforeRecordingError
            return record(executor, app_label, name, forward)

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
