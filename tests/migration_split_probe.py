"""Cold-process PostgreSQL probes for legacy and factory migration topologies."""

import io
import re

from django.apps import apps
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.sql import emit_post_migrate_signal
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

SPLITS = {
    "ergo_analysis": ("AnalysisWorkspace", "AnalysisJob", "AnalysisDataset"),
    "ergo_telegram": ("TelegramMediaDelivery", "TelegramNotice"),
    "ergo_decisions": ("DecisionCall",),
    "ergo_costs": ("CostOperation", "CostObservation"),
}


def _historical_database():
    executor = MigrationExecutor(connection)
    targets = [
        node
        for node in executor.loader.graph.leaf_nodes()
        if node[0] not in {*SPLITS, "django_ergo", "ergo_assistants"}
    ] + [("django_ergo", "0078_message_tags")]
    executor.migrate(targets)
    historical = executor.loader.project_state(targets).apps
    # A real legacy migrate also initializes sites, content types and permissions.
    # Seed that completed state before comparing the upgrade with the old DB.
    emit_post_migrate_signal(0, False, connection.alias, apps=historical)
    return historical


def _seed(historical):
    user_model = historical.get_model(settings.AUTH_USER_MODEL)
    user = user_model.objects.create(username="migration-owner")
    model = lambda name: historical.get_model("django_ergo", name)  # noqa: E731
    session = model("ConversationSession").objects.create(
        user=user, engine_type="openai", transport_type="api", status="active"
    )
    call = model("StructuredCall").objects.create(
        kind="migration", user=user, session=session, status="completed"
    )
    model("StructuredCall").objects.create(
        kind="revision", user=user, session=session, parent=call
    )
    model("ConversationCompaction").objects.create(
        session=session,
        structured_call=call,
        mode="none",
        from_sequence=0,
        upto_sequence=1,
        message_count=1,
        summary="snapshot",
    )
    message = model("SessionMessage").objects.create(
        session=session, role="user", sequence=1, tags=["fixture"]
    )
    model("MessageTag").objects.create(
        message=message,
        session=session,
        key="fixture",
        source="user",
    )
    model("DecisionCall").objects.create(
        kind="migration", rubric_hash="0" * 64, model="offline", user=user
    )
    operation = model("CostOperation").objects.create(
        owner=user,
        provider="fixture",
        account_ref="account",
        operation_key="operation",
        currency="USD",
    )
    model("CostObservation").objects.create(
        operation=operation,
        provider="fixture",
        account_ref="account",
        source="fixture",
        source_event_id="event",
        kind="unknown",
        revision=1,
        payload_sha256="0" * 64,
    )
    workspace = model("AnalysisWorkspace").objects.create(session=session)
    job = model("AnalysisJob").objects.create(
        workspace=workspace, operation="inspect", request=b"{}"
    )
    model("AnalysisDataset").objects.create(
        workspace=workspace, job=job, filename="fixture.csv", version="v1", rows=1
    )
    model("TelegramNotice").objects.create(notice_key="fixture", text="fixture")
    model("TelegramMediaDelivery").objects.create(
        operation_key="fixture",
        session=session,
        chat_id=1,
        state="sent",
        claimed_at=timezone.now(),
    )
    kb = model("Knowledgebase").objects.create(name="fixture", description="fixture")
    workflow = model("Workflow").objects.create(
        name="fixture", description="fixture", instructions="fixture"
    )
    kb.workflows.add(workflow)
    model("Article").objects.create(
        knowledgebase=kb, title="fixture", content="fixture"
    )
    content_type = historical.get_model("contenttypes", "ContentType")
    permission = historical.get_model("auth", "Permission")
    group = historical.get_model("auth", "Group").objects.create(
        name="migration-viewers"
    )
    user.groups.add(group)
    for names in SPLITS.values():
        for name in names:
            ct, _ = content_type.objects.get_or_create(
                app_label="django_ergo", model=name.lower()
            )
            for action in ("add", "change", "delete", "view"):
                perm, _ = permission.objects.get_or_create(
                    content_type=ct,
                    codename=action + "_" + name.lower(),
                    defaults={"name": action + " " + name},
                )
                if action == "view":
                    user.user_permissions.add(perm)
                    group.permissions.add(perm)
    return user.pk


def _snapshot():
    result = {}
    with connection.cursor() as cursor:
        for table in sorted(connection.introspection.table_names(cursor)):
            if table == "django_migrations":
                continue
            cursor.execute("SELECT * FROM " + connection.ops.quote_name(table))
            result[table] = {repr(tuple(row)) for row in cursor.fetchall()}
        cursor.execute(
            "SELECT c.oid, c.relname, c.relkind FROM pg_class c JOIN pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname='public' ORDER BY c.oid"
        )
        result["catalog_objects"] = cursor.fetchall()
        cursor.execute(
            "SELECT c.oid, c.conname, c.conrelid, c.confrelid, "
            "pg_get_constraintdef(c.oid) FROM pg_constraint c JOIN pg_namespace n "
            "ON n.oid=c.connamespace WHERE n.nspname='public' ORDER BY c.oid"
        )
        result["catalog_constraints"] = cursor.fetchall()
        cursor.execute(
            "SELECT a.attrelid, a.attnum, a.attname, a.atttypid, a.attnotnull "
            "FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid "
            "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' "
            "AND a.attnum>0 AND NOT a.attisdropped ORDER BY a.attrelid,a.attnum"
        )
        result["catalog_columns"] = cursor.fetchall()
    return result


def _assert_preserved(before, after):
    # New permission namespaces and their grants are additive, including rollback.
    additive = {"django_content_type", "auth_permission", "auth_group_permissions"}
    user = get_user_model()
    additive.add(
        user._meta.get_field("user_permissions").remote_field.through._meta.db_table
    )
    assert before.keys() == after.keys(), before.keys() ^ after.keys()
    for name in before:
        if name in additive:
            assert before[name] <= after[name], name
        else:
            assert before[name] == after[name], name


def run_probe(topology):
    from django_ergo.models import Article
    from django_ergo.models import Knowledgebase

    assert Knowledgebase._meta.label == "django_ergo.Knowledgebase"
    assert Article._meta.label == "django_ergo.Article"
    assert Article._meta.get_field("knowledgebase").remote_field.model is Knowledgebase
    if topology == "fresh":
        call_command("migrate", verbosity=0, skip_checks=True)
        for model in apps.get_models():
            assert model._meta.db_table in connection.introspection.table_names()
        call_command(
            "makemigrations", check=True, dry_run=True, verbosity=0, skip_checks=True
        )
        print("FRESH_FACTORY_PASS")
        return
    historical = _historical_database()
    user_pk = _seed(historical)
    before = _snapshot()
    plan = io.StringIO()
    call_command("migrate", plan=True, stdout=plan, skip_checks=True)
    print(plan.getvalue())
    sql = []

    def capture(execute, statement, params, many, context):
        sql.append(statement)
        return execute(statement, params, many, context)

    with connection.execute_wrapper(capture):
        call_command("migrate", verbosity=0, skip_checks=True)
    _assert_preserved(before, _snapshot())
    call_command(
        "makemigrations", check=True, dry_run=True, verbosity=0, skip_checks=True
    )
    if topology != "storytime":
        user = get_user_model().objects.get(pk=user_pk)
        for label, names in SPLITS.items():
            for name in names:
                assert user.has_perm(label + ".view_" + name.lower())
                assert user.has_perm("django_ergo.view_" + name.lower())
        from django.contrib.auth.models import Permission

        user.user_permissions.add(
            Permission.objects.get(
                content_type__app_label="ergo_decisions", codename="change_decisioncall"
            )
        )
    with connection.execute_wrapper(capture):
        call_command(
            "migrate", "django_ergo", "0078_message_tags", verbosity=0, skip_checks=True
        )
    _assert_preserved(before, _snapshot())
    if topology != "storytime":
        assert (
            get_user_model()
            .objects.get(pk=user_pk)
            .has_perm("django_ergo.change_decisioncall")
        )
    ddl = [
        statement
        for statement in sql
        if re.match(
            r"^\s*(CREATE|ALTER|DROP|TRUNCATE|COMMENT|REINDEX)\b", statement, re.I
        )
    ]
    assert not ddl, ddl
    # A second upgrade must adopt the same objects and reuse all permission IDs.
    after_rollback = _snapshot()
    with connection.execute_wrapper(capture):
        call_command("migrate", verbosity=0, skip_checks=True)
    _assert_preserved(after_rollback, _snapshot())
    assert not [
        statement
        for statement in sql
        if re.match(
            r"^\s*(CREATE|ALTER|DROP|TRUNCATE|COMMENT|REINDEX)\b", statement, re.I
        )
    ]
    print(f"{topology.upper()}_PASS tables={len(before) - 3} DDL=0 SQL={len(sql)}")
