"""The embed app installs, checks, migrates and runs without the legacy stack."""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = textwrap.dedent(
    """
    import importlib.abc, json, sys, tempfile, os

    BLOCKED = ('pgvector', 'psycopg', 'psycopg2', 'openai', 'anthropic', 'yaml',
               'celery', 'ninja', 'django_q', 'django_ergo.models',
               'django_ergo.conversation', 'django_ergo.bots')

    class Block(importlib.abc.MetaPathFinder):
        def find_spec(self, name, path=None, target=None):
            if any(name == b or name.startswith(b + '.') for b in BLOCKED):
                raise ModuleNotFoundError('blocked ' + name, name=name)

    sys.meta_path.insert(0, Block())
    from django.conf import settings
    db = os.path.join(tempfile.mkdtemp(), 'embed.sqlite3')
    settings.configure(
        INSTALLED_APPS=['django_ergo.embed'],
        DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': db}},
        SECRET_KEY='x', USE_TZ=True, DEFAULT_AUTO_FIELD='django.db.models.BigAutoField',
        ERGO_EMBED_HOST='tests.embed_host.Host', ROOT_URLCONF='tests.embed_urls')
    import django
    django.setup()
    from django.core.management import call_command
    call_command('check')
    call_command('migrate', verbosity=0)
    call_command('makemigrations', '--check', '--dry-run')
    from tests import embed_host
    from django_ergo.embed import service, worker
    cid = service.create_conversation('t:u', engine_ref='fake')['id']
    turn = service.submit_turn('t:u', cid, 'hi')
    assert worker.run_turn(turn['id']) == 'completed'
    print(json.dumps({'messages': [m['text'] for m in service.history('t:u', cid)['messages']],
                      'legacy_loaded': [m for m in sys.modules if m.startswith(('django_ergo.models', 'pgvector'))]}))
    """
)


def test_installs_checks_migrates_and_runs_without_legacy_stack():
    env = {**os.environ, "PYTHONPATH": f"{ROOT / 'src'}:{ROOT}"}
    env.pop("DJANGO_SETTINGS_MODULE", None)
    done = subprocess.run(
        [sys.executable, "-c", SCRIPT],
        cwd=ROOT,
        env={**env, "PYTHONPATH": f"{ROOT / 'src'}:{ROOT}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr[-2000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out == {"messages": ["hi", "echo[0]: hi"], "legacy_loaded": []}


def test_legacy_app_still_refuses_to_install_without_pgvector():
    """The documented gate: conversation storage still lives in ``django_ergo``."""
    script = textwrap.dedent(
        """
        import importlib.abc, sys
        class B(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path=None, target=None):
                if name.split('.')[0] in ('pgvector', 'psycopg', 'psycopg2'):
                    raise ModuleNotFoundError('blocked', name=name)
        sys.meta_path.insert(0, B())
        from django.conf import settings
        settings.configure(INSTALLED_APPS=['django_ergo'], SECRET_KEY='x',
            DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}})
        import django
        try:
            django.setup()
        except Exception as exc:
            print(type(exc).__name__)
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.stdout.strip() == "ImproperlyConfigured", done.stderr[-1000:]
