"""Registry of concrete models using ``make_async_task_mixin`` for stale-task reaping."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING
from typing import Any

from django.db.models.signals import class_prepared

from django_ergo.async_tasks.types import model_meta
from django_ergo.async_tasks.types import validate_task_name

if TYPE_CHECKING:
    from django.db import models

_REGISTRY_LOCK = threading.Lock()
_REGISTERED_TASKS: dict[tuple[str, str, str], tuple[type[models.Model], str]] = {}

TASK_NAME_ATTR = "_django_ergo_async_task_name"


def register_async_task(model_cls: type[models.Model], task_name: str) -> None:
    """Register a concrete ``(model_cls, task_name)`` pair for stale-task reaping."""
    meta = model_meta(model_cls)
    if meta.abstract or meta.proxy or model_cls.__module__ == "__fake__":
        return
    clean_name = validate_task_name(task_name)
    key = (meta.app_label, meta.model_name, clean_name)
    with _REGISTRY_LOCK:
        _REGISTERED_TASKS[key] = (model_cls, clean_name)


def unregister_async_task(model_cls: type[models.Model], task_name: str) -> None:
    """Remove a ``(model_cls, task_name)`` pair from the reaper registry."""
    meta = model_meta(model_cls)
    key = (meta.app_label, meta.model_name, task_name)
    with _REGISTRY_LOCK:
        _REGISTERED_TASKS.pop(key, None)


def get_registered_async_tasks() -> list[tuple[type[models.Model], str]]:
    """Return a snapshot list of registered ``(model_cls, task_name)`` pairs."""
    with _REGISTRY_LOCK:
        return list(_REGISTERED_TASKS.values())


def _on_class_prepared(sender: type[models.Model], **kwargs: Any) -> None:
    """Auto-register concrete subclasses of any ``make_async_task_mixin`` base."""
    meta = model_meta(sender)
    if meta.abstract or meta.proxy or sender.__module__ == "__fake__":
        return
    seen: set[str] = set()
    for base in sender.__mro__:
        task_name = base.__dict__.get(TASK_NAME_ATTR)
        if isinstance(task_name, str) and task_name not in seen:
            seen.add(task_name)
            register_async_task(sender, task_name)


class_prepared.connect(
    _on_class_prepared,
    dispatch_uid="django_ergo.async_tasks.register_concrete_models",
)
