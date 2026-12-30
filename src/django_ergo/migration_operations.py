"""Stable migration primitives for adopting tables without replacing identities.

These operations intentionally retain adopted tables on reverse migration. A
rollback changes Django state and permission aliases, never physical storage.
"""

from django.apps import apps as global_apps
from django.conf import settings
from django.db import migrations
from django.db import router

GRANT_BATCH_SIZE = 1000


def legacy_installed():
    return global_apps.is_installed("django_ergo")


class AdoptModel(migrations.operations.base.Operation):
    """Apply a frozen CreateModel only when its physical table is absent."""

    reduces_to_sql = False
    reversible = True

    def __init__(self, operation):
        self.operation = operation

    def state_forwards(self, app_label, state):
        self.operation.state_forwards(app_label, state)

    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        model = to_state.apps.get_model(app_label, self.operation.name)
        if not self.allow_migrate_model(schema_editor.connection.alias, model):
            return
        tables = schema_editor.connection.introspection.table_names()
        if model._meta.db_table not in tables:  # noqa: SLF001
            self.operation.database_forwards(
                app_label, schema_editor, from_state, to_state
            )

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        # Tables may predate this app, or contain writes from a newer pod.
        # Retaining them also makes a repeated forward migration idempotent.
        pass

    def describe(self):
        return f"Adopt existing {self.operation.name} table or create it if absent"


def adopt_models(operations):
    return migrations.SeparateDatabaseAndState(
        state_operations=operations,
        database_operations=[AdoptModel(operation) for operation in operations],
    )


def mirror_permissions(apps, schema_editor, target_label, names, *, reverse=False):
    """Copy grant aliases in either direction, retaining every existing identity.

    Rollback copies any grants made under the new namespace back to the legacy
    namespace. Additive content types, permissions and grants remain available
    for overlapping application versions and a later re-upgrade.
    """
    alias = schema_editor.connection.alias
    try:
        content_type = apps.get_model("contenttypes", "ContentType")
        permission = apps.get_model("auth", "Permission")
        group = apps.get_model("auth", "Group")
        user = apps.get_model(settings.AUTH_USER_MODEL)
    except (LookupError, ValueError):
        return
    if not all(
        router.allow_migrate_model(alias, model) for model in (content_type, permission)
    ):
        return
    source_label, destination_label = (
        (target_label, "django_ergo") if reverse else ("django_ergo", target_label)
    )
    for name in names:
        source = (
            content_type.objects.using(alias)
            .filter(app_label=source_label, model=name.lower())
            .first()
        )
        if source is None:
            continue
        destination, _ = content_type.objects.using(alias).get_or_create(
            app_label=destination_label, model=name.lower()
        )
        for original in permission.objects.using(alias).filter(content_type=source):
            mirrored, _ = permission.objects.using(alias).get_or_create(
                content_type=destination,
                codename=original.codename,
                defaults={"name": original.name},
            )
            for model, relation in ((group, "permissions"), (user, "user_permissions")):
                _mirror_grants(model, relation, original, mirrored, alias)


def _mirror_grants(model, relation, original, mirrored, alias):
    # Custom AUTH_USER_MODEL implementations need not use PermissionsMixin.
    if relation not in {field.name for field in model._meta.get_fields()}:  # noqa: SLF001
        return
    if not router.allow_migrate_model(alias, model):
        return
    field = model._meta.get_field(relation)  # noqa: SLF001
    through = field.remote_field.through
    if not router.allow_migrate_model(alias, through):
        return
    source_name = field.m2m_field_name()
    permission_name = field.m2m_reverse_field_name()
    owners = through.objects.using(alias).filter(
        **{permission_name + "_id": original.pk}
    )
    grants = []
    for owner_id in owners.values_list(source_name + "_id", flat=True).iterator(
        chunk_size=GRANT_BATCH_SIZE
    ):
        grants.append(
            through(
                **{
                    source_name + "_id": owner_id,
                    permission_name + "_id": mirrored.pk,
                }
            )
        )
        if len(grants) == GRANT_BATCH_SIZE:
            through.objects.using(alias).bulk_create(grants, ignore_conflicts=True)
            grants.clear()
    if grants:
        through.objects.using(alias).bulk_create(grants, ignore_conflicts=True)
