from django.apps import AppConfig


class TelegramConfig(AppConfig):
    name = "django_ergo.telegram"
    label = "ergo_telegram"
    verbose_name = "Ergo Telegram channel"
    default_auto_field = "django.db.models.AutoField"
