from django.apps import AppConfig


class AnalysisConfig(AppConfig):
    name = "django_ergo.analysis"
    label = "ergo_analysis"
    verbose_name = "Ergo analysis receipts"
    default_auto_field = "django.db.models.AutoField"
