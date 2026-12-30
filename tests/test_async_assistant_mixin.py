"""Offline coverage of assistant task model hooks."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from django.apps import apps
from django.db import connection
from django.db import models
from django.db import transaction

from django_ergo.assistants import Assistant
from django_ergo.assistants import make_async_assistant_mixin
from django_ergo.assistants import zero_cash_mode
from django_ergo.async_tasks import AsyncTaskPreset
from django_ergo.async_tasks import unregister_async_task
from django_ergo.conversation.structured_types import UncertainTransportError


@pytest.fixture
def task_model():
    runner = Mock(spec=Assistant)
    runner.run.return_value = SimpleNamespace(ok=True, parsed="answer")
    base = make_async_assistant_mixin("reply", assistant=runner, metadata={"test": 1})

    class Task(base):
        answer = models.CharField(max_length=100, default="")
        project_ref = "project-1"

        class Meta:
            app_label = "django_ergo"

        def async_reply_build_prompt(self, message):
            return message

        def async_reply_apply_result(self, result):
            assert connection.in_atomic_block
            self.answer = result.parsed
            self.save(update_fields=["answer"])

    with connection.schema_editor() as editor:
        editor.create_model(Task)
    yield Task, runner
    unregister_async_task(Task, "reply")
    with connection.schema_editor() as editor:
        editor.delete_model(Task)
    apps.all_models[Task._meta.app_label].pop(Task._meta.model_name, None)
    apps.clear_cache()


@pytest.mark.django_db(transaction=True)
def test_success_metadata_and_atomic_guard(task_model):
    cls, runner = task_model
    task = cls.objects.create()
    task.async_reply_start("hello", dispatcher=lambda **_: None)
    with zero_cash_mode():
        cls.async_reply_run_direct(task.pk, "hello")
    task.refresh_from_db()
    assert task.answer == "answer"
    assert runner.run.call_args.kwargs["metadata"] == {
        "project_ref": "project-1",
        "job_ref": f"django_ergo.task:{task.pk}",
        "test": 1,
    }
    with transaction.atomic(), pytest.raises(RuntimeError, match="outside transaction"):
        task.async_reply_run_async_impl("hello")


@pytest.mark.django_db(transaction=True)
def test_uncertain_transport_is_terminal(task_model):
    cls, runner = task_model
    task = cls.objects.create()
    runner.run.side_effect = UncertainTransportError("uncertain")
    task.async_reply_start("hello", dispatcher=lambda **_: None)
    with pytest.raises(UncertainTransportError):
        cls.async_reply_run_direct(task.pk, "hello")
    task.refresh_from_db()
    assert task.async_reply_status == "failed"
    assert runner.run.call_count == 1


def test_presets_and_lazy_exports():
    from django_ergo.async_tasks import make_async_assistant_mixin as other

    assert other is make_async_assistant_mixin
    runner = Mock(spec=Assistant)
    default = make_async_assistant_mixin("first", runner)._django_ergo_async_task_spec
    assert (default.acks_late, default.reject_on_worker_lost, default.max_retries) == (
        False,
        False,
        0,
    )
    safe = make_async_assistant_mixin(
        "second", runner, preset=None
    )._django_ergo_async_task_spec
    assert (safe.acks_late, safe.reject_on_worker_lost, safe.max_retries) == (
        False,
        False,
        0,
    )
    for options in (
        {"preset": AsyncTaskPreset.IDEMPOTENT},
        {"preset": None, "acks_late": True},
        {"preset": None, "reject_on_worker_lost": True},
        {"preset": None, "max_retries": 1},
        {"preset": None, "retry_on": (RuntimeError,)},
    ):
        with pytest.raises(ValueError, match="retry|redeliver"):
            make_async_assistant_mixin("third", runner, **options)


@pytest.mark.django_db(transaction=True)
def test_cancellation_before_and_after_call(task_model):
    cls, runner = task_model
    task = cls.objects.create()
    task.async_reply_start("hello", dispatcher=lambda **_: None)
    task.async_reply_cancel()
    cls.async_reply_run_direct(task.pk, "hello")
    runner.run.assert_not_called()

    task = cls.objects.create()
    task.async_reply_start("hello", dispatcher=lambda **_: None)

    def cancel(*args, **kwargs):
        task.async_reply_cancel()
        return SimpleNamespace(ok=True, parsed="answer")

    runner.run.side_effect = cancel
    cls.async_reply_run_direct(task.pk, "hello")
    task.refresh_from_db()
    assert task.answer == ""
    assert task.async_reply_status == "cancelled"


@pytest.mark.django_db(transaction=True)
def test_decision_runner_offline():
    from django_ergo.decisions import BinaryAnswer
    from django_ergo.decisions import BinaryQuestion
    from django_ergo.decisions import DecisionAssistant
    from django_ergo.decisions import FakeDecisionClient

    class Judge(DecisionAssistant):
        kind = "test_decision_task"
        questions = {"safe": BinaryQuestion("Safe?")}
        persist = False

    client = FakeDecisionClient(answers={"safe": BinaryAnswer(noul=0.8)})
    base = make_async_assistant_mixin("judge", decision=Judge(client=client))

    class DecisionTask(base):
        answer = models.BooleanField(default=False)

        class Meta:
            app_label = "django_ergo"

        def async_judge_build_inputs(self):
            return "hello"

        def async_judge_apply_result(self, result):
            self.answer = result.ok
            self.save(update_fields=["answer"])

    with connection.schema_editor() as editor:
        editor.create_model(DecisionTask)
    try:
        task = DecisionTask.objects.create()
        task.async_judge_start(dispatcher=lambda **_: None)
        with zero_cash_mode():
            DecisionTask.async_judge_run_direct(task.pk)
        task.refresh_from_db()
        assert task.answer
        assert len(client.calls) == 1
    finally:
        unregister_async_task(DecisionTask, "judge")
        with connection.schema_editor() as editor:
            editor.delete_model(DecisionTask)
        apps.all_models[DecisionTask._meta.app_label].pop(
            DecisionTask._meta.model_name, None
        )
        apps.clear_cache()


@pytest.mark.django_db(transaction=True)
def test_spend_denial_and_attention_escalation(task_model, monkeypatch):
    from django_ergo.assistants import SpendDeniedError
    from django_ergo.attention import EscalationContext

    cls, runner = task_model
    task = cls.objects.create()
    runner.run.return_value = SimpleNamespace(
        ok=False,
        error="budget exhausted",
        call=SimpleNamespace(error_category="spend"),
    )
    task.async_reply_start("hello", dispatcher=lambda **_: None)
    with pytest.raises(SpendDeniedError, match="budget exhausted"):
        cls.async_reply_run_direct(task.pk, "hello")
    task.refresh_from_db()
    assert task.async_reply_status == "failed"
    assert runner.run.call_count == 1
    assert EscalationContext  # exercised below via a separate model

    escalation = Mock()
    monkeypatch.setattr("django_ergo.attention.escalate", escalation)
    policy = Mock()
    mixin = make_async_assistant_mixin("escalate", runner, attention_policy=policy)

    class Escalated(mixin):
        class Meta:
            app_label = "django_ergo"

        def async_escalate_build_prompt(self):
            return "hello"

        def async_escalate_apply_result(self, result):
            msg = "must not apply denied result"
            raise AssertionError(msg)

    with connection.schema_editor() as editor:
        editor.create_model(Escalated)
    try:
        row = Escalated.objects.create()
        row.async_escalate_start(dispatcher=lambda **_: None)
        with pytest.raises(SpendDeniedError):
            Escalated.async_escalate_run_direct(row.pk)
        assert escalation.call_args.args[0] is policy
        assert isinstance(escalation.call_args.args[1], EscalationContext)
    finally:
        unregister_async_task(Escalated, "escalate")
        with connection.schema_editor() as editor:
            editor.delete_model(Escalated)
        apps.all_models[Escalated._meta.app_label].pop(Escalated._meta.model_name, None)
        apps.clear_cache()


def test_attention_import_is_lazy():
    import os
    import subprocess
    import sys

    script = """
import sys
from django.conf import settings
settings.configure(INSTALLED_APPS=[], DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}})
import django
django.setup()
from django_ergo.assistants import make_async_assistant_mixin
make_async_assistant_mixin("example", assistant=object())
assert "django_ergo.attention" not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "DJANGO_SETTINGS_MODULE": ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.django_db(transaction=True)
def test_spend_hook_and_zero_cash_context(task_model):
    from django_ergo.assistants import is_zero_cash_mode

    cls, runner = task_model
    task = cls.objects.create()
    hook = Mock()
    cls.async_reply_spend_hook = lambda self: hook
    observed = []

    def reply(*args, **kwargs):
        observed.append((is_zero_cash_mode(), kwargs["spend_hook"]))
        return SimpleNamespace(ok=True, parsed="answer")

    runner.run.side_effect = reply
    task.async_reply_start("hello", dispatcher=lambda **_: None)
    with zero_cash_mode():
        cls.async_reply_run_direct(task.pk, "hello")
    assert observed == [(True, hook)]


@pytest.mark.django_db(transaction=True)
def test_runner_resolution(task_model):
    cls, runner = task_model
    task = cls.objects.create()
    seen = []

    class Runner(Assistant):
        kind = "test"

        def run(self, *args, **kwargs):
            seen.append("subclass")
            return SimpleNamespace(ok=True, parsed="answer")

    class Factory:
        def __call__(self, obj):
            seen.append(obj)
            return runner

        def run(self):
            msg = "factory run must not be used"
            raise AssertionError(msg)

    class FactoryClass:
        def __init__(self, obj):
            seen.append(obj)

    class RunnerFactoryClass:
        def __new__(cls, obj):
            seen.append(obj)
            return runner

    for source in (
        runner,
        Runner,
        lambda obj: (seen.append(obj), runner)[1],
        Factory(),
        RunnerFactoryClass,
    ):
        mixin = make_async_assistant_mixin("reply", source)
        mixin.async_reply_run_async_impl(task, "hello")
    assert "subclass" in seen
    assert seen.count(task) == 3
    for source in (FactoryClass, lambda obj: object()):
        mixin = make_async_assistant_mixin("reply", source)
        with pytest.raises(TypeError, match="must return"):
            mixin.async_reply_run_async_impl(task, "hello")


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("error_type", [UncertainTransportError, RuntimeError])
def test_escalation_failure_preserves_original(
    task_model, monkeypatch, caplog, error_type
):
    from django_ergo.assistants import SpendDeniedError

    cls, runner = task_model
    task = cls.objects.create()
    monkeypatch.setattr(
        "django_ergo.attention.escalate",
        Mock(side_effect=RuntimeError("escalation failed")),
    )
    for exc in (error_type("paid failure"), SpendDeniedError("paid failure")):
        runner.run.side_effect = exc
        mixin = make_async_assistant_mixin("reply", runner, attention_policy=object())
        with pytest.raises(type(exc), match="paid failure"):
            mixin.async_reply_run_async_impl(task, "hello")
    assert "Attention escalation failed" in caplog.text


@pytest.mark.django_db(transaction=True)
def test_cancellation_and_lock_use_instance_database(task_model, monkeypatch):
    from django_ergo.async_tasks.mixin import _set_active_lease
    from django_ergo.async_tasks.types import ExecutionLease

    cls, runner = task_model
    task = cls.objects.create()
    task._state.db = "other"
    manager = cls._default_manager
    original_using = manager.using
    aliases = []

    def using(alias):
        aliases.append(alias)
        return original_using("default")

    monkeypatch.setattr(manager, "using", using)
    monkeypatch.setattr(
        "django_ergo.assistants.async_task.connections",
        {"other": connection, "default": connection},
    )
    monkeypatch.setattr(
        "django_ergo.assistants.async_task.transaction.atomic",
        lambda using: transaction.Atomic("default", True, False),
    )
    task.async_reply_run_async_impl("hello")
    assert aliases == ["other"] * 5
    aliases.clear()
    _set_active_lease(
        task, "reply", ExecutionLease(run_id="wrong", claim_token="wrong")
    )
    assert task.async_reply_is_cancelled()
    assert aliases == ["other"]
