import json

import pytest
from django.core.management import call_command
from django.test import override_settings

from tests.table_upgrade_fixtures import table_upgrade_bot  # noqa: F401


@pytest.mark.django_db(transaction=True)
def test_query_and_aggregate_are_bounded_and_safe(table_upgrade_bot):  # noqa: F811
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.table_query import aggregate
    from django_ergo.bots.table_query import query

    folder, engine = table_upgrade_bot
    call_command("ergo_bot_makemigrations", str(folder), "--name", "houses")
    call_command("ergo_bot_migrate", str(folder))
    [house] = Bot.load(folder, engine_factory=lambda: engine).tables
    house.objects.create(address="Oak", price=10, status="new")
    house.objects.create(address="Elm", price=20, status="sold")
    house.objects.create(address="Ash", price=20, status="new")

    page = query(
        house, order_by=["price"], fields=["address", "price"], limit=1, offset=1
    )
    assert page == {
        "count": 3,
        "rows": [{"address": "Elm", "price": 20}],
        "has_more": True,
        "next_offset": 2,
    }
    assert query(
        house, filters={"price__gte": 20}, exclude={"status": "sold"}, count_only=True
    ) == {"count": 1}
    assert query(
        house,
        predicate={"or": [{"address": "Oak"}, {"not": {"status": "new"}}]},
        count_only=True,
    ) == {"count": 2}
    result = aggregate(
        house,
        {"total": {"op": "sum", "field": "price"}, "n": {"op": "count"}},
        group_by=["status"],
    )
    assert result == {
        "groups": [
            {"status": "new", "total": 30, "n": 2},
            {"status": "sold", "total": 20, "n": 1},
        ]
    }
    assert aggregate(house, {"average": {"op": "avg", "field": "price"}}) == {
        "average": 50 / 3
    }
    json.dumps(query(house))
    for kwargs in (
        {"filters": {"address__regex": ".*"}},
        {"filters": {"price__in": list(range(101))}},
        {"order_by": ["?"]},
        {"fields": ["address__lower"]},
        {"limit": 201},
        {"offset": -1},
        {"predicate": {"or": []}},
    ):
        with pytest.raises(ValueError):  # noqa: PT011
            query(house, **kwargs)
    with pytest.raises(ValueError):  # noqa: PT011
        aggregate(house, {"total": {"op": "sum", "field": "address"}})
    with pytest.raises(ValueError, match="metrics"):
        aggregate(house, {f"metric{i}": {"op": "count"} for i in range(21)})
    with pytest.raises(ValueError, match="limit"):
        aggregate(house, {"n": {"op": "count"}}, group_by=["status"], limit=201)


@pytest.mark.django_db(transaction=True)
def test_query_json_paths_and_predicate_bounds(table_upgrade_bot):  # noqa: F811
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.table_query import MAX_DEPTH
    from django_ergo.bots.table_query import MAX_TERMS
    from django_ergo.bots.table_query import query

    folder, engine = table_upgrade_bot
    call_command("ergo_bot_makemigrations", str(folder))
    call_command("ergo_bot_migrate", str(folder))
    [house] = Bot.load(folder, engine_factory=lambda: engine).tables
    house.objects.create(address="Oak", tags={"place": {"city": "York"}, "list": ["a"]})
    assert query(house, filters={"tags__place__city__icontains": "yor"})["count"] == 1
    assert query(house, filters={"tags__list__0": "a"})["count"] == 1
    with pytest.raises(ValueError, match="not allowed"):
        query(house, filters={"tags__place__regex": ".*"})
    predicate = {"address": "Oak"}
    for _ in range(MAX_DEPTH):
        predicate = {"not": predicate}
    assert query(house, predicate=predicate)["count"] == (0 if MAX_DEPTH % 2 else 1)
    with pytest.raises(ValueError, match="deeply nested"):
        query(house, predicate={"not": predicate})
    with pytest.raises(ValueError, match="Too many"):
        query(house, predicate={"or": [{"address": "Oak"}] * MAX_TERMS})
    with pytest.raises(ValueError, match="bounded JSON"):
        query(house, filters={"tags": {"a": list(range(MAX_TERMS))}})


@pytest.fixture
def dated_bot(tmp_path):
    from django.apps import apps
    from django.db import connection
    from django.db.migrations.recorder import MigrationRecorder

    from tests.test_bots import write_bot
    from tests.test_conversation_structured import claude_engine

    folder = write_bot(
        tmp_path,
        "name: dated\ntools: [tools/pantry.py]\ntables: [tables.py]\n",
        name="dated",
    )
    (folder / "tables.py").write_text(
        """
from django.db import models
from django_ergo.bots import BotTable


class Event(BotTable):
    \"\"\"Scheduled events for testing relative date filters.\"\"\"

    title = models.CharField(max_length=100)
    priority = models.IntegerField(default=1)
    due_on = models.DateField(null=True, blank=True)
    happened_at = models.DateTimeField()
    tags = models.JSONField(default=dict, blank=True)
"""
    )
    yield folder, claude_engine()
    label = "ergo_bot_dated"
    with connection.schema_editor() as editor:
        for model in reversed(list(apps.all_models.get(label, {}).values())):
            if model._meta.db_table in connection.introspection.table_names():
                editor.delete_model(model)
    MigrationRecorder.Migration.objects.filter(app=label).delete()


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("use_tz", [False, True])
def test_relative_date_tokens_across_lookups_and_tools(
    dated_bot, monkeypatch, settings, use_tz
):
    from datetime import UTC
    from datetime import date
    from datetime import datetime

    from django.utils import timezone

    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.table_query import query

    settings.USE_TZ = use_tz
    folder, engine = dated_bot
    call_command("ergo_bot_makemigrations", str(folder), "--name", "events")
    call_command("ergo_bot_migrate", str(folder))
    bot = Bot.load(folder, engine_factory=lambda: engine)
    [event] = bot.tables

    fixed_now = datetime(2026, 6, 15, 14, 30, 0, tzinfo=UTC)
    monkeypatch.setattr(
        timezone,
        "now",
        lambda: fixed_now if use_tz else fixed_now.replace(tzinfo=None),
    )

    def make_dt(dt):
        return dt if use_tz else dt.replace(tzinfo=None)

    event.objects.create(
        title="-7d",
        priority=1,
        due_on=date(2025, 12, 1),
        happened_at=make_dt(datetime(2025, 12, 1, 12, 0, tzinfo=UTC)),
        tags={"date": "today"},
    )
    event.objects.create(
        title="today",
        priority=2,
        due_on=date(2026, 3, 17),
        happened_at=make_dt(datetime(2026, 3, 17, 0, 0, tzinfo=UTC)),
        tags={"date": "-90d"},
    )
    event.objects.create(
        title="recent",
        priority=3,
        due_on=date(2026, 6, 8),
        happened_at=make_dt(datetime(2026, 6, 14, 14, 0, tzinfo=UTC)),
    )
    event.objects.create(
        title="half-hour",
        priority=4,
        due_on=date(2026, 6, 15),
        happened_at=make_dt(datetime(2026, 6, 15, 14, 15, tzinfo=UTC)),
    )
    event.objects.create(
        title="future",
        priority=5,
        due_on=date(2026, 6, 22),
        happened_at=make_dt(datetime(2026, 6, 22, 14, 30, tzinfo=UTC)),
    )

    # Required relative tokens on DateTimeField
    assert query(event, filters={"happened_at__gte": "-90d"}, count_only=True) == {
        "count": 3
    }
    assert query(event, filters={"happened_at__gte": "-180d"}, count_only=True) == {
        "count": 4
    }
    assert query(event, filters={"happened_at__gte": "-7d"}, count_only=True) == {
        "count": 3
    }
    assert query(event, filters={"happened_at__gte": "-24h"}, count_only=True) == {
        "count": 2
    }
    assert query(event, filters={"happened_at__gte": "-30m"}, count_only=True) == {
        "count": 2
    }
    assert query(event, filters={"happened_at__lte": "+7d"}, count_only=True) == {
        "count": 5
    }
    assert query(event, filters={"happened_at__gt": "now"}, count_only=True) == {
        "count": 1
    }
    assert query(event, filters={"happened_at__gte": "today"}, count_only=True) == {
        "count": 2
    }
    assert query(event, filters={"happened_at__gte": "now-90d"}, count_only=True) == {
        "count": 3
    }
    assert (
        query(event, filters={"happened_at__exact": "today-90d"})["rows"][0]["title"]
        == "today"
    )
    assert query(event, filters={"happened_at": "today-90d"})["rows"][0]["title"] == (
        "today"
    )
    assert query(event, filters={"happened_at__lt": "now+1w"}, count_only=True) == {
        "count": 4
    }
    assert query(
        event, filters={"happened_at__range": ["-24h", "now"]}, count_only=True
    ) == {"count": 1}
    assert query(
        event,
        filters={"happened_at__range": ["2026-06-15T00:00:00+00:00", "+7d"]},
        count_only=True,
    ) == {"count": 2}

    # DateField lookups and UTC date semantics
    assert query(event, filters={"due_on__exact": "today"})["rows"][0]["title"] == (
        "half-hour"
    )
    assert query(event, filters={"due_on": "now"})["rows"][0]["title"] == "half-hour"
    assert query(event, filters={"due_on__exact": "+7d"})["rows"][0]["title"] == (
        "future"
    )
    assert query(event, filters={"due_on__gte": "-7d"}, count_only=True) == {"count": 3}
    assert query(event, filters={"due_on__gte": "today-90d"}, count_only=True) == {
        "count": 4
    }
    assert query(event, filters={"due_on__gt": "now-90d"}, count_only=True) == {
        "count": 3
    }
    assert query(
        event, filters={"due_on__range": ["today-7d", "today"]}, count_only=True
    ) == {"count": 2}
    assert query(
        event, filters={"due_on__range": ["2026-06-08", "today"]}, count_only=True
    ) == {"count": 2}

    # Existing ISO strings continue to work identically
    assert query(event, filters={"due_on__gte": "2026-06-15"}, count_only=True) == {
        "count": 2
    }
    assert query(
        event,
        filters={"happened_at__gte": "2026-06-15T00:00:00Z"},
        count_only=True,
    ) == {"count": 2}


@pytest.mark.django_db(transaction=True)
def test_relative_tokens_ignore_non_date_fields_and_work_in_tools(
    dated_bot, monkeypatch
):
    from datetime import UTC
    from datetime import date
    from datetime import datetime

    from django.utils import timezone

    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.table_query import aggregate
    from django_ergo.bots.table_query import query
    from django_ergo.bots.tables import table_tools
    from django_ergo.bots.tools import FunctionToolkit

    folder, engine = dated_bot
    call_command("ergo_bot_makemigrations", str(folder), "--name", "events")
    call_command("ergo_bot_migrate", str(folder))
    [event] = Bot.load(folder, engine_factory=lambda: engine).tables

    fixed_now = datetime(2026, 6, 15, 14, 30, 0, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: fixed_now.replace(tzinfo=None))

    event.objects.create(
        title="-7d",
        due_on=date(2025, 12, 1),
        happened_at=datetime(2025, 12, 1, 12, 0, tzinfo=UTC).replace(tzinfo=None),
        tags={"date": "today"},
    )
    event.objects.create(
        title="today",
        due_on=date(2026, 6, 14),
        happened_at=datetime(2026, 6, 14, 15, 0, tzinfo=UTC).replace(tzinfo=None),
        tags={"date": "-90d"},
    )
    event.objects.create(
        title="future",
        due_on=date(2026, 6, 20),
        happened_at=datetime(2026, 6, 20, 12, 0, tzinfo=UTC).replace(tzinfo=None),
    )

    # Non-date fields MUST NOT interpret relative-looking strings
    assert query(event, filters={"title": "-7d"})["count"] == 1
    assert query(event, filters={"title": "today"})["count"] == 1
    assert query(event, filters={"tags__date": "today"})["count"] == 1
    assert query(event, filters={"tags__date": "-90d"})["count"] == 1

    # Exclude, predicate, aggregate, and ergo_table_* tools all support relative tokens
    assert (
        query(
            event,
            predicate={"and": [{"happened_at__gte": "-24h"}, {"due_on__lte": "today"}]},
            exclude={"happened_at__gt": "now"},
            count_only=True,
        )["count"]
        == 1
    )
    assert aggregate(
        event,
        {"n": {"op": "count"}},
        filters={"happened_at__gte": "-7d"},
    ) == {"n": 2}

    toolkit = FunctionToolkit(table_tools([event]))
    tool_query = json.loads(
        toolkit.execute_tool(
            "ergo_table_query",
            {"table": "Event", "filters": {"happened_at__gte": "now-7d"}},
        )
    )
    assert tool_query["count"] == 2
    tool_agg = json.loads(
        toolkit.execute_tool(
            "ergo_table_aggregate",
            {
                "table": "Event",
                "metrics": {"n": {"op": "count"}},
                "filters": {"due_on__gte": "-7d"},
            },
        )
    )
    assert tool_agg == {"n": 2}


@pytest.mark.django_db(transaction=True)
def test_relative_date_token_validation_and_aggregate_ordering(dated_bot):
    from datetime import UTC
    from datetime import date
    from datetime import datetime

    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.table_query import TableQueryError
    from django_ergo.bots.table_query import aggregate
    from django_ergo.bots.table_query import query

    folder, engine = dated_bot
    call_command("ergo_bot_makemigrations", str(folder), "--name", "events")
    call_command("ergo_bot_migrate", str(folder))
    [event] = Bot.load(folder, engine_factory=lambda: engine).tables

    for bad_token in (
        "-0d",
        "+0h",
        "now+0d",
        "today-0w",
        "-7y",
        "now-1s",
        "7d",
        "NOW",
        "Today",
        "-7D",
        "now-7",
        "today+",
        "-",
        "+",
        "-90d extra",
        " -90d",
        "-90d ",
        "-999999d",
        "+100000w",
        "-99999999m",
        "-99999999999d",
        "yesterday",
        "2026-02-30",
    ):
        with pytest.raises(TableQueryError):
            query(event, filters={"happened_at__gte": bad_token})
        with pytest.raises(TableQueryError):
            query(event, exclude={"happened_at__gte": bad_token})
        with pytest.raises(TableQueryError):
            query(event, predicate={"happened_at__range": [bad_token, "now"]})

    # Sub-day units are explicitly rejected on DateField
    for subday in ("-24h", "-30m", "now-30m", "today+1h"):
        with pytest.raises(TableQueryError, match="DateField"):
            query(event, filters={"due_on__gte": subday})
        with pytest.raises(TableQueryError, match="DateField"):
            query(event, filters={"due_on__range": [subday, "today"]})

    # aggregate order_by validation and ordering
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    event.objects.create(title="a", due_on=date(2026, 6, 15), happened_at=now)
    event.objects.create(title="b", due_on=date(2026, 6, 15), happened_at=now)
    event.objects.create(title="b", due_on=date(2026, 6, 15), happened_at=now)
    assert aggregate(
        event,
        {"n": {"op": "count"}},
        group_by=["title"],
        order_by=["-n"],
    ) == {"groups": [{"title": "b", "n": 2}, {"title": "a", "n": 1}]}

    with pytest.raises(TableQueryError, match="group_by"):
        aggregate(event, {"n": {"op": "count"}}, order_by=["-n"])
    with pytest.raises(TableQueryError, match="metric or group_by"):
        aggregate(
            event, {"n": {"op": "count"}}, group_by=["title"], order_by=["priority"]
        )


@pytest.mark.django_db(transaction=True)
def test_ergo_table_aggregate_tool_supports_order_by(dated_bot):
    from datetime import UTC
    from datetime import date
    from datetime import datetime

    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.tables import table_tools
    from django_ergo.bots.tools import FunctionToolkit

    folder, engine = dated_bot
    call_command("ergo_bot_makemigrations", str(folder), "--name", "events")
    call_command("ergo_bot_migrate", str(folder))
    [event] = Bot.load(folder, engine_factory=lambda: engine).tables

    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC).replace(tzinfo=None)
    event.objects.create(title="a", due_on=date(2026, 6, 15), happened_at=now)
    event.objects.create(title="b", due_on=date(2026, 6, 15), happened_at=now)
    event.objects.create(title="b", due_on=date(2026, 6, 15), happened_at=now)

    tools = table_tools([event])
    agg_tool = next(t for t in tools if t.name == "ergo_table_aggregate")
    assert agg_tool.parameters["order_by"]["type"] == "array"
    assert agg_tool.parameters["order_by"]["items"] == {"type": "string"}

    toolkit = FunctionToolkit(tools)
    desc = json.loads(
        toolkit.execute_tool(
            "ergo_table_aggregate",
            {
                "table": "Event",
                "metrics": {"n": {"op": "count"}},
                "group_by": ["title"],
                "order_by": ["-n"],
            },
        )
    )
    assert desc == {"groups": [{"title": "b", "n": 2}, {"title": "a", "n": 1}]}

    asc = json.loads(
        toolkit.execute_tool(
            "ergo_table_aggregate",
            {
                "table": "Event",
                "metrics": {"n": {"op": "count"}},
                "group_by": ["title"],
                "order_by": ["title"],
            },
        )
    )
    assert asc == {"groups": [{"title": "a", "n": 1}, {"title": "b", "n": 2}]}


@pytest.fixture
def sqlite_event_model(django_db_blocker):
    from django.apps import apps
    from django.db import connections
    from django.db import models
    from django.db.backends.sqlite3.base import DatabaseWrapper

    from django_ergo.bots.tables import _LOADING
    from django_ergo.bots.tables import BotTable

    label = "ergo_bot_sqlite_tz_test"
    apps.all_models[label].clear()
    apps.clear_cache()
    token = _LOADING.set(label)
    try:

        class SqliteEvent(BotTable):
            title = models.CharField(max_length=100)
            due_on = models.DateField(null=True, blank=True)
            happened_at = models.DateTimeField()
    finally:
        _LOADING.reset(token)

    sqlite_config = connections.configure_settings(
        {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
    )["default"]
    sqlite_conn = DatabaseWrapper(sqlite_config, "default")
    had_default = hasattr(connections._connections, "default")
    prev_conn = getattr(connections._connections, "default", None)
    connections["default"] = sqlite_conn
    try:
        with django_db_blocker.unblock():
            with sqlite_conn.schema_editor() as editor:
                editor.create_model(SqliteEvent)
            assert connections["default"].vendor == "sqlite"
            yield SqliteEvent
    finally:
        with django_db_blocker.unblock():
            sqlite_conn.close()
        if had_default:
            connections["default"] = prev_conn
        else:
            del connections["default"]
        apps.all_models[label].clear()
        apps.clear_cache()


@override_settings(USE_TZ=False)
@pytest.mark.parametrize(
    ("time_zone", "local_now", "utc_midnight_local"),
    [
        ("UTC", (2026, 6, 15, 14, 30), (2026, 6, 15, 0, 0)),
        ("America/New_York", (2026, 6, 15, 10, 30), (2026, 6, 14, 20, 0)),
    ],
)
def test_relative_date_tokens_sqlite_use_tz_false(
    sqlite_event_model, monkeypatch, time_zone, local_now, utc_midnight_local
):
    from datetime import UTC
    from datetime import date
    from datetime import datetime
    from datetime import timedelta

    from django.utils import timezone

    from django_ergo.bots.table_query import _resolve_date_value
    from django_ergo.bots.table_query import aggregate
    from django_ergo.bots.table_query import query

    with override_settings(TIME_ZONE=time_zone):
        fixed_local_now = datetime(*local_now, tzinfo=UTC).replace(tzinfo=None)
        expected_today = datetime(*utc_midnight_local, tzinfo=UTC).replace(tzinfo=None)
        monkeypatch.setattr(timezone, "now", lambda: fixed_local_now)

        field = sqlite_event_model._meta.get_field("happened_at")
        resolved_now = _resolve_date_value(field, "now")
        resolved_today = _resolve_date_value(field, "today")
        assert timezone.is_naive(resolved_now)
        assert timezone.is_naive(resolved_today)
        assert resolved_now == fixed_local_now
        assert resolved_today == expected_today
        assert _resolve_date_value(
            sqlite_event_model._meta.get_field("due_on"), "today"
        ) == date(2026, 6, 15)

        for title, due_on, happened_at in (
            ("old", date(2026, 3, 1), fixed_local_now - timedelta(days=100)),
            ("within_90d", date(2026, 3, 18), fixed_local_now - timedelta(days=89)),
            ("within_7d", date(2026, 6, 9), resolved_today - timedelta(days=6)),
            ("within_24h", date(2026, 6, 15), fixed_local_now - timedelta(hours=2)),
            ("future", date(2026, 6, 17), fixed_local_now + timedelta(days=2)),
        ):
            sqlite_event_model.objects.create(
                title=title, due_on=due_on, happened_at=happened_at
            )

        res_90d = query(
            sqlite_event_model,
            filters={"happened_at__gte": "-90d"},
            order_by=["happened_at"],
            fields=["title"],
        )
        assert res_90d == {
            "count": 4,
            "rows": [
                {"title": "within_90d"},
                {"title": "within_7d"},
                {"title": "within_24h"},
                {"title": "future"},
            ],
            "has_more": False,
            "next_offset": None,
        }
        assert query(
            sqlite_event_model,
            filters={"happened_at__gte": "now-24h"},
            exclude={"happened_at__gt": "now"},
            fields=["title"],
        )["rows"] == [{"title": "within_24h"}]
        assert query(
            sqlite_event_model,
            filters={"happened_at__gte": "today"},
            order_by=["happened_at"],
            fields=["title"],
        )["rows"] == [{"title": "within_24h"}, {"title": "future"}]
        assert query(
            sqlite_event_model,
            filters={"happened_at__range": ["today-7d", "now"]},
            order_by=["happened_at"],
            fields=["title"],
        )["rows"] == [{"title": "within_7d"}, {"title": "within_24h"}]

        assert aggregate(
            sqlite_event_model,
            {"n": {"op": "count"}},
            filters={"happened_at__gte": "-90d"},
        ) == {"n": 4}
        assert aggregate(
            sqlite_event_model,
            {"n": {"op": "count"}},
            group_by=["title"],
            filters={"happened_at__range": ["today-7d", "today"]},
            order_by=["title"],
        ) == {"groups": [{"title": "within_7d", "n": 1}]}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("width", [4000])
def test_query_byte_limit_preserves_page_offsets(table_upgrade_bot, width):  # noqa: F811
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.table_query import query
    from django_ergo.conversation.toolkit import DEFAULT_MAX_OUTPUT_BYTES
    from django_ergo.conversation.toolkit import _format_tool_output

    folder, engine = table_upgrade_bot
    call_command("ergo_bot_makemigrations", str(folder))
    call_command("ergo_bot_migrate", str(folder))
    [house] = Bot.load(folder, engine_factory=lambda: engine).tables
    for i in range(20):
        house.objects.create(address=str(i), tags={"data": "x" * width})
    offset = 0
    addresses = []
    while True:
        page = query(
            house,
            fields=["address", "tags"],
            limit=20,
            offset=offset,
            max_output_bytes=DEFAULT_MAX_OUTPUT_BYTES,
        )
        output = _format_tool_output(page, max_output_bytes=DEFAULT_MAX_OUTPUT_BYTES)
        assert len(output.encode()) <= DEFAULT_MAX_OUTPUT_BYTES
        value = json.loads(output, parse_constant=lambda value: pytest.fail(value))
        addresses.extend(row["address"] for row in value["rows"])
        next_offset = value["next_offset"]
        if next_offset is None:
            break
        assert next_offset == offset + len(value["rows"])
        offset = next_offset
    assert addresses == [str(i) for i in range(20)]


@pytest.mark.django_db(transaction=True)
def test_oversized_wide_json_row_is_an_error(table_upgrade_bot):  # noqa: F811
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.table_query import TableQueryError
    from django_ergo.bots.table_query import query
    from django_ergo.bots.tables import table_tools
    from django_ergo.conversation.tool_dispatch import dispatch_tool
    from django_ergo.conversation.toolkit import FunctionToolkit

    folder, engine = table_upgrade_bot
    call_command("ergo_bot_makemigrations", str(folder))
    call_command("ergo_bot_migrate", str(folder))
    [house] = Bot.load(folder, engine_factory=lambda: engine).tables
    for i in range(9):
        house.objects.create(
            address=str(i), tags={f"key{j}": "x" for j in range(2500)} if i == 7 else {}
        )
    for limit in (1, 2):
        with pytest.raises(
            TableQueryError, match="offset=7.*max_output_bytes.*narrower fields"
        ):
            query(house, fields=["tags"], offset=7, limit=limit, max_output_bytes=32768)
    result, is_error = dispatch_tool(
        "ergo_table_query",
        {"table": "House", "fields": ["tags"], "offset": 7, "limit": 1},
        [FunctionToolkit(table_tools([house]))],
    )
    assert is_error
    assert "offset=7" in result and "narrower fields" in result
    assert '"next_offset": 8' not in result
