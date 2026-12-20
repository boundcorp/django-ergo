import pytest
from django.db import connection
from django.db import models

from django_ergo.bots.table_query import aggregate
from django_ergo.bots.table_query import query
from django_ergo.bots.tables import _LOADING
from django_ergo.bots.tables import BotTable
from django_ergo.bots.tables import describe
from django_ergo.bots.tables import table_schema


@pytest.fixture
def tables():
    from django.apps import apps

    apps.all_models["ergo_bot_boundary"].clear()
    apps.clear_cache()
    token = _LOADING.set("ergo_bot_boundary")
    try:

        class Archive(BotTable):
            generic_reads = False
            generic_writes = False
            content = models.TextField()

        class Playbook(BotTable):
            """Editable playbook."""

            text = models.TextField()
            archive = models.ForeignKey(Archive, on_delete=models.CASCADE)
    finally:
        _LOADING.reset(token)
    with connection.schema_editor() as editor:
        editor.create_model(Archive)
        editor.create_model(Playbook)
    row = Archive.objects.create(content="PRIVATE_SENTINEL")
    Playbook.objects.create(text="public", archive=row)
    yield Archive, Playbook
    with connection.schema_editor() as editor:
        editor.delete_model(Playbook)
        editor.delete_model(Archive)


@pytest.mark.django_db(transaction=True)
def test_hidden_direct_and_trusted_orm(tables):
    archive, playbook = tables
    for call in (
        lambda: query(archive),
        lambda: query(archive, count_only=True),
        lambda: aggregate(archive, {"n": {"op": "count"}}),
        lambda: table_schema(archive),
        lambda: describe(archive),
    ):
        with pytest.raises(ValueError, match="unavailable"):
            call()
    assert archive.objects.get().content == "PRIVATE_SENTINEL"
    assert query(playbook)["rows"][0]["text"] == "public"
    assert "archive" not in str(table_schema(playbook))
    assert "archive" not in describe(playbook)
    assert "PRIVATE_SENTINEL" not in str(query(playbook))


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(
    "path", ["archive", "archive_id", "archive__content", "archive__pk"]
)
@pytest.mark.parametrize(
    "surface",
    ["filters", "exclude", "predicate", "fields", "order_by", "metric", "group"],
)
def test_hidden_relation_every_surface(tables, path, surface):
    _, model = tables
    with pytest.raises(ValueError, match="Relation"):  # noqa: PT012
        if surface == "metric":
            aggregate(model, {"n": {"op": "count", "field": path}})
        elif surface == "group":
            aggregate(model, {"n": {"op": "count"}}, group_by=[path])
        else:
            value = [path] if surface in {"fields", "order_by"} else {path: 1}
            if surface == "predicate":
                value = {"not": {"or": [value]}}
            query(model, **{surface: value})


def test_read_policy_type_and_inheritance():
    with pytest.raises(ValueError, match="generic_reads"):

        class Bad(BotTable):
            generic_reads = "false"

            class Meta:
                abstract = True

    class Hidden(BotTable):
        generic_reads = False

        class Meta:
            abstract = True

    class Child(Hidden):
        class Meta:
            abstract = True

    assert Child.generic_reads is False
    assert BotTable.generic_reads is True


@pytest.mark.django_db(transaction=True)
def test_tool_discovery_and_invocation(tables, monkeypatch):
    from django_ergo.bots import policy_review
    from django_ergo.bots.tables import table_tools

    monkeypatch.setattr(policy_review, "allowed_skills_for_actor", lambda ctx: None)
    tools = table_tools(list(tables))
    assert "Archive" not in str([t.description for t in tools])
    for tool in tools:
        args = {"table": "Archive"}
        if tool.name == "ergo_table_aggregate":
            args["metrics"] = {"n": {"op": "count"}}
        elif tool.name == "ergo_table_batch":
            args["operations"] = []
        elif tool.name in {"ergo_table_add", "ergo_table_update"}:
            args["values"] = {}
        if tool.name in {"ergo_table_update", "ergo_table_delete"}:
            args["id"] = 1
        with pytest.raises(ValueError, match="No table"):
            tool.function(None, **args)
    assert table_tools([tables[0]])[0].description.find("Archive") == -1


@pytest.mark.django_db(transaction=True)
def test_owner_page_and_model_preview(tables):
    from types import SimpleNamespace

    from django_ergo.bots.pages import TableView
    from django_ergo.plugins.pages import PagesPlugin

    archive, _ = tables
    assert next(iter(TableView(archive))).content == "PRIVATE_SENTINEL"
    plugin = object.__new__(PagesPlugin)
    plugin.bot = SimpleNamespace(tables=list(tables))
    assert plugin.check(None, "{{ table('Archive') }}")["ok"] is False


@pytest.mark.django_db(transaction=True)
def test_automatic_skill_context_omits_hidden(tables):
    from django_ergo.bots.tables import table_skill

    skill = table_skill(list(tables), [])
    assert "Archive" not in skill.instructions
    assert "content" not in skill.instructions
    assert "Playbook" in skill.instructions
    assert table_skill([tables[0]], []) is None


def test_preview_refuses_before_schema_or_sample_access(tmp_path, monkeypatch):
    import sys
    from types import SimpleNamespace

    from django_ergo.management.commands.ergo_bot_preview import Command

    (tmp_path / "bot.yaml").write_text("name: preview_boundary\ntables: [tables.py]\n")
    (tmp_path / "page.jhtml").write_text("{{ table('Archive') }}")
    (tmp_path / "tables.py").write_text("""
from django_ergo.bots import BotTable
from django.db import models
class Archive(BotTable):
    generic_reads = False
    content = models.TextField()
""")
    definition = SimpleNamespace(
        name="preview_boundary", root_dir=tmp_path, table_files=[tmp_path / "tables.py"]
    )
    monkeypatch.setitem(
        sys.modules,
        "django_ergo.bots.definition",
        SimpleNamespace(BotDefinition=SimpleNamespace(load=lambda _: definition)),
    )
    # No database tables exist. The guard must run before migration/sample reads.
    result = Command().preview(tmp_path, "page.jhtml", samples=True)
    assert result["ok"] is False
    assert "private tables" in result["error"]
