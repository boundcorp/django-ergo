"""A complete persistence consumer using only base dependencies and SQLite."""

SECRET_KEY = "embeddable-core-tests"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django_ergo.assistants",
    "django_ergo.decisions",
    "django_ergo.costs",
    "django_ergo.attention",
    "django_ergo.knowledge",
]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"
USE_TZ = True
