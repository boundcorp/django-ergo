try:
    from .celery import app as celery_app
except ModuleNotFoundError as exc:
    if exc.name != "celery":
        raise
    # CLI entrypoints must import before `up --local` / `init` selects runtime.
    import os

    os.environ.setdefault("ERGONAUT_RUNTIME", "local")
    celery_app = None

__all__ = ("celery_app",)
