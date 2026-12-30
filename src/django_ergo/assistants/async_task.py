"""Run assistant calls in model-backed tasks without holding a transaction open."""

from __future__ import annotations

import logging
from typing import Any

from django.db import connections
from django.db import transaction

from django_ergo.assistants.assistant import Assistant
from django_ergo.assistants.spend import SpendDeniedError
from django_ergo.async_tasks.mixin import make_async_task_mixin
from django_ergo.async_tasks.types import AsyncTaskPreset
from django_ergo.conversation.structured_types import UncertainTransportError
from django_ergo.decisions.assistant import DecisionAssistant

logger = logging.getLogger(__name__)


def make_async_assistant_mixin(  # noqa: C901, PLR0913, PLR0915
    task_name: str,
    assistant: Any = None,
    *,
    decision: Any = None,
    preset: str = AsyncTaskPreset.NON_IDEMPOTENT_PAID,
    spend_hook: Any = None,
    metadata: Any = None,
    attention_policy: Any = None,
    **task_options: Any,
) -> type:
    """Make an abstract task mixin for an assistant or decision runner.

    Supply an instance, a no-argument class, or a factory taking the model.
    Implement ``async_<name>_build_prompt`` (or ``_build_inputs`` for decisions)
    and ``async_<name>_apply_result``. The latter runs under a row lock after I/O.
    Optional ``async_<name>_metadata`` and ``async_<name>_spend_hook`` methods
    can provide per-model overrides. Automatic retries are disallowed because a
    transport exception may represent a paid call that already completed.
    """
    if (assistant is None) == (decision is None):
        msg = "Specify exactly one of assistant or decision"
        raise ValueError(msg)
    base = make_async_task_mixin(task_name, preset=preset, **task_options)
    spec = base._django_ergo_async_task_spec  # noqa: SLF001
    if (
        spec.acks_late
        or spec.reject_on_worker_lost
        or spec.max_retries
        or spec.retry_on
    ):
        msg = "Assistant tasks cannot automatically retry or redeliver paid I/O"
        raise ValueError(msg)
    prefix = f"async_{task_name}"
    source = decision if decision is not None else assistant

    def run_async_impl(self, *args, **kwargs):  # noqa: C901, PLR0912, PLR0915
        db = self._state.db or "default"
        if connections[db].in_atomic_block or connections["default"].in_atomic_block:
            msg = "Assistant task must run outside transaction.atomic() before AI I/O"
            raise RuntimeError(msg)
        if getattr(self, f"{prefix}_is_cancelled")():
            return
        if isinstance(source, Assistant | DecisionAssistant):
            runner = source
        elif isinstance(source, type) and issubclass(
            source, Assistant | DecisionAssistant
        ):
            runner = source()
        elif callable(source):
            runner = source(self)
        else:
            runner = source

        is_decision = isinstance(runner, DecisionAssistant)
        if not isinstance(runner, Assistant | DecisionAssistant):
            msg = "assistant factory must return an Assistant or DecisionAssistant"
            raise TypeError(msg)
        hook_name = (
            f"{prefix}_build_inputs" if is_decision else f"{prefix}_build_prompt"
        )
        build = getattr(self, hook_name, None)
        if not callable(build):
            msg = f"{type(self).__name__} must implement {hook_name}(*args, **kwargs)"
            raise NotImplementedError(msg)
        apply = getattr(self, f"{prefix}_apply_result", None)
        if not callable(apply):
            msg = f"{type(self).__name__} must implement {prefix}_apply_result(result)"
            raise NotImplementedError(msg)
        extra = metadata(self) if callable(metadata) else metadata
        meta_hook = getattr(self, f"{prefix}_metadata", None)
        extra = {
            **dict(extra or {}),
            **(dict(meta_hook()) if callable(meta_hook) else {}),
        }
        project = getattr(self, "project_ref", None)
        extra = {
            "project_ref": project,
            **extra,
            "job_ref": f"{self._meta.app_label}.{self._meta.model_name}:{self.pk}",
        }
        hook = getattr(self, f"{prefix}_spend_hook", None)
        hook = hook() if callable(hook) else spend_hook
        prompt = build(*args, **kwargs)
        if connections[db].in_atomic_block or connections["default"].in_atomic_block:
            msg = "Assistant task must run outside transaction.atomic() before AI I/O"
            raise RuntimeError(msg)
        if getattr(self, f"{prefix}_is_cancelled")():
            return
        try:
            result = runner.run(prompt, metadata=extra, spend_hook=hook)
            if not result.ok:
                code = str(getattr(result, "error_code", "") or "")
                message = (
                    getattr(result, "error_message", "")
                    or getattr(result, "error", "")
                    or code
                )
                if (
                    code == "spend_denied"
                    or getattr(getattr(result, "call", None), "error_category", "")
                    == "spend"
                ):
                    raise SpendDeniedError(message)  # noqa: TRY301
                if code in {"timeout", "transport_error"} or getattr(
                    result, "http_status", None
                ) in {502, 504}:
                    raise UncertainTransportError(message)  # noqa: TRY301
                raise RuntimeError(message or "Assistant call failed")  # noqa: TRY301
        except Exception as exc:
            if attention_policy is not None:
                from django_ergo.attention import EscalationContext
                from django_ergo.attention import escalate

                try:
                    escalate(
                        attention_policy,
                        EscalationContext(
                            subject_type=f"{self._meta.app_label}.{self._meta.model_name}",
                            subject_id=str(self.pk),
                            error=exc,
                            metadata=extra,
                        ),
                    )
                except Exception as escalation_error:
                    logger.exception(
                        "Attention escalation failed (%s)",
                        type(escalation_error).__name__,
                        exc_info=False,
                    )
            if isinstance(exc, UncertainTransportError):
                msg = f"uncertain_transport: {exc}"
                raise UncertainTransportError(
                    msg,
                    provider=exc.provider,
                    model=exc.model,
                    status_code=exc.status_code,
                    cause=exc,
                    attempts=exc.attempts,
                ) from exc
            if isinstance(exc, SpendDeniedError):
                msg = f"spend_denied: {exc}"
                raise SpendDeniedError(
                    msg,
                    code=exc.code,
                    metadata=exc.metadata,
                ) from exc
            raise
        if getattr(self, f"{prefix}_is_cancelled")():
            return
        with transaction.atomic(using=db):
            locked = (
                type(self)  # noqa: SLF001
                ._default_manager.using(db)
                .select_for_update()
                .get(pk=self.pk)
            )
            if getattr(self, f"{prefix}_is_cancelled")():
                return
            getattr(locked, f"{prefix}_apply_result")(result)
        return  # Celery result backends need a JSON-serializable value.

    class Meta:
        abstract = True

    return type(
        f"Async{task_name.title()}AssistantMixin",
        (base,),
        {
            "__module__": __name__,
            "Meta": Meta,
            f"{prefix}_run_async_impl": run_async_impl,
        },
    )
