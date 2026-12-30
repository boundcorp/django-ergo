"""Exercise the local task protocol with Celery and Redis imports unavailable."""

import os
import subprocess
import sys
import textwrap

import pytest

_BLOCK_CELERY_PRELUDE = """
import builtins
original_import = builtins.__import__
def lean_import(name, *args, **kwargs):
    if name.split('.')[0] in {'celery', 'redis'}:
        raise ModuleNotFoundError(name=name.split('.')[0])
    return original_import(name, *args, **kwargs)
builtins.__import__ = lean_import
"""


def _base_lean_env(tmp_path, **overrides):
    env = {
        **os.environ,
        "DJANGO_SETTINGS_MODULE": "ergonaut.settings.project",
        "DATA_DIR": str(tmp_path),
        "DATABASE_URL": "postgres://unused@127.0.0.1/unused",
    }
    for key in ("ERGONAUT_RUNTIME", "CELERY_BROKER_URL", "APP_ENV", "PYTEST_CURRENT_TEST", "ERGONAUT_BOTS"):
        env.pop(key, None)
    env.update(overrides)
    return env


def test_local_runtime_without_distributed_packages(tmp_path):
    script = _BLOCK_CELERY_PRELUDE + textwrap.dedent("""
        import os
        from datetime import UTC, datetime, timedelta
        import django
        django.setup()
        import ergonaut
        assert ergonaut.celery_app is None
        from ergonaut.apps.bots import local_runner
        from ergonaut.apps.bots.local_runner import LocalRunner
        from ergonaut.task_adapter import Retry, local_crontab, shared_task
        from ergonaut.apps.bots import tasks
        assert local_crontab(hour=0, minute=0).is_due(datetime.now(UTC) - timedelta(days=2))[0]
        assert local_crontab().is_due(datetime.now(UTC) - timedelta(minutes=2))[0]
        assert not local_crontab().is_due(datetime.now(UTC))[0]
        @shared_task(bind=True, name='test.local.retry', max_retries=2, queue='turns')
        def retry_task(self, number):
            if self.request.retries < 1:
                raise self.retry(countdown=0)
            return number + 1
        assert retry_task.queue == 'turns'
        # retry(..., throw=False) outside active execution must not fail with AttributeError.
        ret = retry_task.retry(throw=False)
        assert isinstance(ret, Retry)
        runner = LocalRunner(enable_scheduler=False, enable_boot_recovery=False)
        runner.start()
        local_runner._runner = runner
        try:
            # apply_async absorbs unsupported Celery kwargs (e.g. expires) cleanly.
            async_result = retry_task.apply_async(args=(41,), countdown=0, expires=60, retry=False)
            assert async_result.get(timeout=5) == 42
            assert runner.dispatcher.pool_for(retry_task) == 'turn'
            assert runner.scheduler.resolve_task('ergonaut.archive_idle_threads') is tasks.archive_idle_threads
            assert runner.scheduler.resolve_task('unknown') is None
            @shared_task(bind=True, name='test.local.exhausted', max_retries=0)
            def exhausted(self):
                raise self.retry(exc=ValueError('exhausted'), countdown=0)
            failed = runner.dispatcher.dispatch(exhausted, defer_on_commit=False)
            try:
                failed.get(timeout=5)
            except ValueError as exc:
                assert str(exc) == 'exhausted'
            else:
                raise AssertionError('Expected retry exhaustion')
        finally:
            local_runner._runner = None
            runner.shutdown(timeout=5)
        print('lean runtime passed')
    """)
    env = _base_lean_env(tmp_path, ERGONAUT_RUNTIME="local")
    # No DB work: a placeholder URL avoids starting PostgreSQL in this import/task test.
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "lean runtime passed" in result.stdout


@pytest.mark.parametrize(
    "extra_env",
    [
        {"CELERY_BROKER_URL": "redis://prod-redis:6379/0"},
        {"APP_ENV": "production"},
        {"ERGONAUT_RUNTIME": "celery"},
    ],
)
def test_missing_celery_fails_closed_for_distributed_or_production_env(tmp_path, extra_env):
    script = _BLOCK_CELERY_PRELUDE + textwrap.dedent("""
        import os
        for module_name in ("ergonaut", "ergonaut.task_adapter", "ergonaut.settings.project"):
            try:
                __import__(module_name)
            except ModuleNotFoundError as exc:
                assert exc.name == "celery", f"unexpected missing module for {module_name}: {exc.name}"
            else:
                raise AssertionError(f"expected ModuleNotFoundError importing {module_name}")
        assert os.environ.get("ERGONAUT_RUNTIME") != "local"
        print("failed closed")
    """)
    env = _base_lean_env(tmp_path, **extra_env)
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "failed closed" in result.stdout


def test_clean_local_env_does_not_mutate_ergonaut_runtime(tmp_path):
    script = _BLOCK_CELERY_PRELUDE + textwrap.dedent("""
        import os
        import ergonaut
        assert ergonaut.celery_app is None
        assert "ERGONAUT_RUNTIME" not in os.environ
        import ergonaut.task_adapter
        import ergonaut.settings.project
        assert "ERGONAUT_RUNTIME" not in os.environ
        print("clean local ok")
    """)
    env = _base_lean_env(tmp_path)
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "clean local ok" in result.stdout


def test_case_insensitive_local_runtime_consistent(tmp_path):
    script = _BLOCK_CELERY_PRELUDE + textwrap.dedent("""
        import os
        from pathlib import Path
        import django
        django.setup()
        import ergonaut
        from ergonaut.apps.bots.loading import bot_paths
        import ergonaut.task_adapter
        assert ergonaut.celery_app is None
        assert bot_paths() == [Path(os.environ["DATA_DIR"]) / "bots"]
        print("case insensitive ok")
    """)
    env = _base_lean_env(tmp_path, ERGONAUT_RUNTIME=" LOCAL ")
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "case insensitive ok" in result.stdout
