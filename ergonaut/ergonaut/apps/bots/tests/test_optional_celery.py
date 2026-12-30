"""Exercise the local task protocol with Celery and Redis imports unavailable."""

import os
import subprocess
import sys
import textwrap


def test_local_runtime_without_distributed_packages(tmp_path):
    script = textwrap.dedent("""
        import builtins
        import os
        import threading
        from datetime import UTC, datetime, timedelta
        original_import = builtins.__import__
        def lean_import(name, *args, **kwargs):
            if name.split('.')[0] in {'celery', 'redis'}:
                raise ModuleNotFoundError(name=name.split('.')[0])
            return original_import(name, *args, **kwargs)
        builtins.__import__ = lean_import
        import django
        django.setup()
        import ergonaut
        assert ergonaut.celery_app is None
        from ergonaut.apps.bots.local_runner import LocalRunner
        from ergonaut.task_adapter import local_crontab, shared_task
        from ergonaut.apps.bots import tasks
        assert local_crontab(hour=0, minute=0).is_due(datetime.now(UTC) - timedelta(days=2))[0]
        assert local_crontab().is_due(datetime.now(UTC) - timedelta(minutes=2))[0]
        assert not local_crontab().is_due(datetime.now(UTC))[0]
        @shared_task(bind=True, name='test.local.retry', max_retries=2)
        def retry_task(self, number):
            if self.request.retries < 1:
                raise self.retry(countdown=0)
            return number + 1
        runner = LocalRunner(enable_scheduler=False, enable_boot_recovery=False)
        runner.start()
        try:
            result = runner.dispatcher.dispatch(retry_task, args=(41,), defer_on_commit=False)
            assert result.get(timeout=5) == 42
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
            runner.shutdown(timeout=5)
        print('lean runtime passed')
    """)
    env = {
        **os.environ,
        "ERGONAUT_RUNTIME": "local",
        "DJANGO_SETTINGS_MODULE": "ergonaut.settings.project",
        "DATA_DIR": str(tmp_path),
        "DATABASE_URL": "postgres://unused@127.0.0.1/unused",
    }
    # No DB work: a placeholder URL avoids starting PostgreSQL in this import/task test.
    result = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "lean runtime passed" in result.stdout
