from django.apps import AppConfig


class AssistantsConfig(AppConfig):
    name = "django_ergo.assistants"
    label = "ergo_assistants"
    verbose_name = "Ergo standalone calls"
    default_auto_field = "django.db.models.AutoField"
