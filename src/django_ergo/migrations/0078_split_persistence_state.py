"""Forget transferred models in state only; old pods retain their storage."""

from django.db import migrations


from django_ergo.migration_operations import mirror_permissions


SPLITS = {
    "ergo_analysis": ("AnalysisWorkspace", "AnalysisJob", "AnalysisDataset"),
    "ergo_telegram": ("TelegramMediaDelivery", "TelegramNotice"),
    "ergo_decisions": ("DecisionCall",),
    "ergo_costs": ("CostOperation", "CostObservation"),
}


def forward_permissions(apps, schema_editor):
    for label, names in SPLITS.items():
        if label in apps.app_configs:
            mirror_permissions(apps, schema_editor, label, names)


def reverse_permissions(apps, schema_editor):
    # migrate django_ergo 0077 need not unapply other apps. Restore grant aliases
    # at this legacy boundary too, including grants made by the newer version.
    for label, names in SPLITS.items():
        mirror_permissions(apps, schema_editor, label, names, reverse=True)


class Migration(migrations.Migration):
    dependencies = [("django_ergo", "0077_decisioncall")]
    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[],
            state_operations=[
                migrations.DeleteModel(name='AnalysisDataset'),
                migrations.DeleteModel(name='AnalysisJob'),
                migrations.DeleteModel(name='AnalysisWorkspace'),
                migrations.DeleteModel(name='TelegramMediaDelivery'),
                migrations.DeleteModel(name='TelegramNotice'),
                migrations.DeleteModel(name='CostObservation'),
                migrations.DeleteModel(name='CostOperation'),
                migrations.DeleteModel(name='DecisionCall'),
            ],
        ),
        migrations.RunPython(forward_permissions, reverse_permissions),
    ]
