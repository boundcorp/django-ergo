"""Minimal host: Django only. No pgvector, no legacy django_ergo app."""

SECRET_KEY = "embed-test-only"
INSTALLED_APPS = ["django_ergo.embed"]
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
USE_TZ = True
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
ROOT_URLCONF = "tests.embed_urls"
ERGO_EMBED_HOST = "tests.embed_host.Host"
