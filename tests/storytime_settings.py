"""Legacy consumer: no optional persistence/channel apps are installed."""

from tests.example_app.settings import DATABASES  # noqa: F401
from tests.example_app.settings import DJANGO_ERGO  # noqa: F401
from tests.example_app.settings import SECRET_KEY  # noqa: F401

INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django_ergo",
]
DEFAULT_AUTO_FIELD = "django.db.models.AutoField"
USE_TZ = False
