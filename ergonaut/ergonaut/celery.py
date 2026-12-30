import os

from celery import Celery, Task
from celery.exceptions import Retry

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "ergonaut.settings")


class LocalAwareTask(Task):
    """Celery task whose ``retry()`` delegates to LocalDispatcher when running locally."""

    def retry(
        self,
        args=None,
        kwargs=None,
        exc=None,
        throw=True,
        eta=None,
        countdown=None,
        max_retries=None,
        **options,
    ):
        from ergonaut.apps.bots.local_runner import _current_local_execution

        dispatcher = _current_local_execution.get()
        if dispatcher is None:
            return super().retry(
                args=args,
                kwargs=kwargs,
                exc=exc,
                throw=throw,
                eta=eta,
                countdown=countdown,
                max_retries=max_retries,
                **options,
            )

        request = self.request
        retries = request.retries + 1
        limit = self.max_retries if max_retries is None else max_retries
        if not eta and countdown is None:
            countdown = self.default_retry_delay
        sig = self.signature_from_request(
            request, args, kwargs, countdown=countdown, eta=eta, retries=retries, **options
        )
        if limit is not None and retries > limit:
            if exc:
                raise exc
            raise self.MaxRetriesExceededError(
                f"Can't retry {self.name}[{request.id}] args:{sig.args} kwargs:{sig.kwargs}",
                task_args=sig.args,
                task_kwargs=sig.kwargs,
            )
        ret = Retry(exc=exc, when=eta or countdown, is_eager=False, sig=sig)
        if throw:
            raise ret
        dispatcher.dispatch(
            self,
            args=tuple(sig.args or ()),
            kwargs=dict(sig.kwargs or {}),
            countdown=countdown,
            eta=eta,
            retries=retries,
            defer_on_commit=False,
            task_id=request.id,
        )
        return ret


app = Celery("ergonaut", task_cls=LocalAwareTask)
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()

import ergonaut.observability.celery  # noqa: E402,F401

# Workers and beat report the revision they run, for deploy watches.
from ergonaut.runtime_report import connect_celery  # noqa: E402

connect_celery()
