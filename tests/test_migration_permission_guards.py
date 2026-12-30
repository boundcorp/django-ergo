from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import patch

import pytest

from django_ergo.migration_operations import _mirror_grants
from django_ergo.migration_operations import mirror_permissions


@pytest.mark.parametrize("missing", ["contenttypes", "auth", "user"])
def test_missing_permission_apps_are_safe(missing):
    apps = Mock()

    def get_model(label, *args):
        if label == missing or (missing == "user" and "." in label):
            raise LookupError(label)
        return Mock()

    apps.get_model.side_effect = get_model
    mirror_permissions(
        apps,
        SimpleNamespace(connection=SimpleNamespace(alias="default")),
        "target",
        ["Thing"],
    )


def test_router_blocks_permission_tables():
    apps = Mock()
    model = Mock()
    apps.get_model.return_value = model
    with patch(
        "django_ergo.migration_operations.router.allow_migrate_model",
        return_value=False,
    ):
        mirror_permissions(
            apps,
            SimpleNamespace(connection=SimpleNamespace(alias="default")),
            "target",
            ["Thing"],
        )
    model.objects.using.assert_not_called()


@pytest.mark.parametrize("blocked", ["model", "through"])
def test_router_blocks_grant_tables(blocked):
    model = Mock()
    field = Mock()
    field.name = "permissions"
    model._meta.get_fields.return_value = [field]
    model._meta.get_field.return_value = field
    through = field.remote_field.through
    with patch(
        "django_ergo.migration_operations.router.allow_migrate_model",
        side_effect=lambda alias, candidate: candidate
        is not (model if blocked == "model" else through),
    ):
        _mirror_grants(model, "permissions", Mock(), Mock(), "default")
    through.objects.using.assert_not_called()
