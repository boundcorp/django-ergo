import os
import sys


def _is_non_celery_cli() -> bool:
    argv0 = os.path.basename(sys.argv[0]) if sys.argv else ""
    return argv0 == "ergonaut-remote" or sys.argv[1:2] in (["init"], ["remote"])


def _is_explicit_local_cli() -> bool:
    return _is_non_celery_cli() or (sys.argv[1:2] == ["up"] and "--local" in sys.argv[2:])


def _allows_missing_celery() -> bool:
    if _is_explicit_local_cli():
        return True
    if os.environ.get("CELERY_BROKER_URL", "").strip():
        return False
    if os.environ.get("APP_ENV", "").strip().lower() == "production":
        return False
    return os.environ.get("ERGONAUT_RUNTIME", "").strip().lower() in {"", "local"}


if _is_non_celery_cli():
    celery_app = None
else:
    try:
        from .celery import app as celery_app
    except ModuleNotFoundError as exc:
        if exc.name != "celery" or not _allows_missing_celery():
            raise
        celery_app = None

__all__ = ("celery_app",)
