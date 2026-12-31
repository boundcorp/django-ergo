"""Exercise the four deployment topologies in independent application registries."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CORE_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django_ergo.assistants",
    "django_ergo.decisions",
    "django_ergo.costs",
    "django_ergo.attention",
    "django_ergo.knowledge",
]


def _run(script, tmp_path):
    environment = {**os.environ, "ERGO_TEST_ISOLATED": "1"}
    for key in ("DATABASE_URL", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "TEST_OPENAI"):
        environment.pop(key, None)
    if environment.get("ERGO_TEST_INSTALLED") == "1":
        environment.pop("PYTHONPATH", None)
    else:
        environment["PYTHONPATH"] = os.pathsep.join((str(ROOT), str(ROOT / "src")))
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
def test_fresh_core_without_optional_dependencies(tmp_path, backend):
    if backend == "postgres" and os.environ.get("ERGO_TEST_INSTALLED") == "1":
        pytest.skip("Plain PostgreSQL needs the separately installed driver")
    script = f"""
import importlib.abc
import sys
FORBIDDEN = ('pgvector', 'psycopg', 'psycopg2', 'django_ergo.models',
    'django_ergo.conversation.models', 'django_ergo.analysis',
    'django_ergo.telegram', 'django_ergo.bots', 'django_ergo.plugins', 'ergonaut')
class BlockImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == n or fullname.startswith(n + '.') for n in FORBIDDEN):
            raise AssertionError('Forbidden dependency: ' + fullname)
sys.meta_path.insert(0, BlockImports())
from django.conf import settings
settings.configure(INSTALLED_APPS={CORE_APPS!r}, SECRET_KEY='test',
    DATABASES={{'default': {{'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}}},
    DEFAULT_AUTO_FIELD='django.db.models.AutoField', USE_TZ=True)
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0)
call_command('makemigrations', check=True, dry_run=True, verbosity=0)
from django.contrib.auth import get_user_model
from django_ergo.assistants.models import StructuredCall, get_structured_call_model
from django_ergo.decisions.models import DecisionCall
from django_ergo.costs.models import CostOperation, CostObservation
from django_ergo.attention.models import AttentionItem
from django_ergo.knowledge.models import CorpusRevision, CorpusHead, CorpusOperation, CorpusUsage
assert get_structured_call_model() is StructuredCall
user = get_user_model().objects.create_user(username='core-user')
call = StructuredCall.objects.create(kind='offline', user=user)
child = StructuredCall.objects.create(kind='revision', parent=call, user=user)
assert child.parent == call and child.session_id is None
DecisionCall.objects.create(kind='offline', rubric_hash='0'*64, model='offline', user=user)
operation = CostOperation.objects.create(owner=user, provider='test', account_ref='test',
    operation_key='test', currency='USD')
observation = CostObservation.objects.create(operation=operation, provider='test',
    account_ref='test', source='test', source_event_id='test', kind='unknown', revision=1,
    payload_sha256='0'*64)
assert operation.observations.get() == observation
from decimal import Decimal
from uuid import uuid4
from django_ergo.costs.adapters import record_structured_call
call.status = 'completed'
call.cost_usd = Decimal('0.001')
call.session_id = uuid4()
call.save()
assert all(created for _, created in record_structured_call(call=call, actor=user))
assert not any(created for _, created in record_structured_call(call=call, actor=user))
system_call = StructuredCall.objects.create(kind='system', status='completed', session_id=uuid4())
assert record_structured_call(call=system_call, system=True)
# Standalone rollback adopts the same storage on re-upgrade, without DDL.
from django.db import connection
statements = []
def capture(execute, sql, params, many, context):
    statements.append(sql)
    return execute(sql, params, many, context)
with connection.execute_wrapper(capture):
    call_command('migrate', 'ergo_assistants', 'zero', verbosity=0)
    call_command('migrate', verbosity=0)
assert StructuredCall.objects.filter(pk=call.pk).exists()
assert StructuredCall.objects.get(pk=child.pk).parent_id == call.pk
assert not any(sql.lstrip().upper().startswith(('CREATE ', 'ALTER ', 'DROP ', 'TRUNCATE '))
    for sql in statements), statements
AttentionItem.objects.create(subject_type='call', subject_id=str(call.pk), title='Review')
CorpusRevision.objects.create(collection_id='test', scope='test', revision='v1', payload={{}})
head = CorpusHead.objects.create(collection_id='test', scope='test', revision='v1')
CorpusOperation.objects.create(head=head, payload={{}})
CorpusUsage.objects.create(collection_id='test', scope='test', event_id='test', payload={{}})
for model in (StructuredCall, DecisionCall, CostOperation, CostObservation, AttentionItem,
              CorpusRevision, CorpusHead, CorpusOperation, CorpusUsage):
    assert model.objects.exists(), model
from django_ergo.decisions import BinaryAnswer, BinaryQuestion, DecisionAssistant, FakeDecisionClient
result = DecisionAssistant(kind='persisted', questions={{'safe': BinaryQuestion('Safe?')}},
    client=FakeDecisionClient(answers={{'safe': BinaryAnswer(0.9)}})).run('Offline fixture')
assert result.ok
assert DecisionCall.objects.filter(kind='persisted').exists()
loaded = [m for m in sys.modules if any(m == n or m.startswith(n + '.') for n in FORBIDDEN)]
assert not loaded, loaded
print('CORE_PERSISTENCE_PASS models=9 forbidden_imports=0 drift=0')
"""
    if backend == "postgres":
        script = script.replace("'psycopg', 'psycopg2', ", "")
        script = script.replace(
            "DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}",
            "DATABASES=__import__('tests.example_app.settings', fromlist=['DATABASES']).DATABASES",
        )
        script += """
from django.db import connection
with connection.cursor() as cursor:
    cursor.execute("SELECT count(*) FROM pg_extension WHERE extname='vector'")
    assert cursor.fetchone()[0] == 0
"""
    assert "CORE_PERSISTENCE_PASS" in _run(script, tmp_path)


@pytest.mark.skipif(
    os.environ.get("ERGO_TEST_INSTALLED") == "1",
    reason="Postgres host needs legacy extras",
)
@pytest.mark.parametrize("topology", ["seeded", "fresh", "storytime"])
def test_postgres_consumer_topologies(topology, tmp_path):
    script = f"""
import os
os.environ['DJANGO_SETTINGS_MODULE'] = (
    'tests.storytime_settings' if {topology!r} == 'storytime' else 'tests.example_app.settings')
import django
django.setup()
from tests.migration_split_probe import run_probe
run_probe({topology!r})
"""
    expected = (
        "FRESH_FACTORY_PASS" if topology == "fresh" else topology.upper() + "_PASS"
    )
    assert expected in _run(script, tmp_path)


@pytest.mark.skipif(
    os.environ.get("ERGO_TEST_INSTALLED") == "1",
    reason="Legacy host needs legacy extras",
)
@pytest.mark.parametrize("decisions_installed", [False, True])
def test_decision_admin_registration(tmp_path, decisions_installed):
    script = f"""
import django
from django.conf import settings
from tests.example_app import settings as base
values = {{k: getattr(base, k) for k in dir(base) if k.isupper()}}
values["INSTALLED_APPS"] = [app for app in base.INSTALLED_APPS if app != 'django_ergo.decisions'] + (['django_ergo.decisions'] if {decisions_installed!r} else [])
settings.configure(**values)
django.setup()
from django.contrib import admin
from django.test import RequestFactory
from django_ergo.decisions.models import DecisionCall
admin.autodiscover()
request = RequestFactory().get('/admin/')
class User:
    is_active = True
    is_staff = True
    def has_module_perms(self, app_label): return True
    def has_perm(self, perm): return True
request.user = User()
admin.site.get_app_list(request)
assert (DecisionCall in admin.site._registry) is {decisions_installed!r}
if {decisions_installed!r}:
    from django_ergo.decisions.admin import DecisionCallAdmin
    assert isinstance(admin.site._registry[DecisionCall], DecisionCallAdmin)
"""
    _run(script, tmp_path)


def test_standalone_decision_admin_registration(tmp_path):
    script = f"""
from django.conf import settings
settings.configure(INSTALLED_APPS={(["django.contrib.admin", "django.contrib.sessions", "django.contrib.messages"] + CORE_APPS)!r},
    SECRET_KEY='test',
    DATABASES={{'default': {{'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}}},
    DEFAULT_AUTO_FIELD='django.db.models.AutoField')
import django
django.setup()
from django.contrib import admin
from django_ergo.decisions.admin import DecisionCallAdmin
from django_ergo.decisions.models import DecisionCall
assert isinstance(admin.site._registry[DecisionCall], DecisionCallAdmin)
"""
    _run(script, tmp_path)


@pytest.mark.skipif(
    os.environ.get("ERGO_TEST_INSTALLED") == "1",
    reason="Legacy host needs legacy extras",
)
def test_moved_model_reexports_are_lazy(tmp_path):
    script = """
import sys
import django
from django.conf import settings
from tests.example_app import settings as base
values = {k: getattr(base, k) for k in dir(base) if k.isupper()}
values["INSTALLED_APPS"] = [a for a in base.INSTALLED_APPS if a not in ('django_ergo.analysis', 'django_ergo.costs', 'django_ergo.decisions', 'django_ergo.telegram', 'django.contrib.admin')]
settings.configure(**values)
from django_ergo.apps import DjangoErgoConfig
DjangoErgoConfig.ready = lambda self: None
django.setup()
from django_ergo import models
for app in ('analysis', 'costs', 'decisions', 'telegram'):
    assert 'django_ergo.' + app + '.models' not in sys.modules
from django_ergo.models import AnalysisDataset, AnalysisJob, AnalysisWorkspace, CostObservation, CostOperation, DecisionCall, TelegramMediaDelivery, TelegramNotice
for model in (AnalysisDataset, AnalysisJob, AnalysisWorkspace, CostObservation, CostOperation, DecisionCall, TelegramMediaDelivery, TelegramNotice):
    assert getattr(models, model.__name__) is model
"""
    _run(script, tmp_path)
