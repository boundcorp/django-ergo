"""Import-isolation, minimal-wheel, and optional-plugin boundary tests."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

import pytest

FORBIDDEN_FACTORY_MODULES = (
    "django_ergo.plugins.orca",
    "django_ergo.plugins.orca_instructions",
    "django_ergo.plugins.orca_omp_session",
    "django_ergo.plugins.orca_residue",
    "django_ergo.plugins.orca_scope",
    "django_ergo.plugins.orca_screen",
    "django_ergo.plugins.orca_trust",
    "django_ergo.plugins.telegram",
    "django_ergo.plugins.runpod",
    "django_ergo.plugins.cost_runpod",
    "django_ergo.plugins.browser",
    "django_ergo.plugins.browser_secrets",
    "django_ergo.plugins.kubectl",
    "django_ergo.plugins.observability",
    "django_ergo.plugins.analysis",
    "django_ergo.plugins.analysis_service",
    "django_ergo.epub.parser",
    "telethon",
    "playwright",
    "kubernetes",
    "matplotlib",
    "pandas",
    "duckdb",
    "pyarrow",
    "openpyxl",
)

EMBEDDABLE_CORE_ENTRYPOINTS = (
    "django_ergo.assistants",
    "django_ergo.decisions",
    "django_ergo.async_tasks",
    "django_ergo.costs",
    "django_ergo.knowledge",
    "django_ergo.conversation",
    "django_ergo.conversation.attachments",
    "django_ergo.apps",
    "django_ergo.plugins",
    "django_ergo.bots.plugins",
)


def _run_isolated(script: str) -> subprocess.CompletedProcess[str]:
    environment = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if os.environ.get("ERGO_TEST_INSTALLED") == "1":
        environment.pop("PYTHONPATH", None)
    try:
        return subprocess.run(
            [sys.executable, "-c", script],
            env=environment,
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        pytest.fail(f"Isolated boundary script timed out after 60s:\n{script}\n{exc}")


def test_embeddable_core_imports_do_not_load_factory_modules():
    """Importing each embeddable core package never loads factory/EPUB modules."""
    for target in EMBEDDABLE_CORE_ENTRYPOINTS:
        script = f"""
import importlib
import importlib.abc
import sys

FORBIDDEN = {FORBIDDEN_FACTORY_MODULES!r}

class BlockFactoryImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == name or fullname.startswith(name + '.') for name in FORBIDDEN):
            raise AssertionError('Forbidden factory/optional module imported: ' + fullname)

sys.meta_path.insert(0, BlockFactoryImports())

from django.conf import settings
settings.configure(
    INSTALLED_APPS=[
        'django.contrib.contenttypes',
        'django.contrib.auth',
        'django_ergo.knowledge',
    ],
    DATABASES={{'default': {{'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}}},
    SECRET_KEY='boundary-test-only',
)
import django
django.setup()

importlib.import_module({target!r})

loaded_forbidden = [
    m for m in sys.modules
    if any(m == name or m.startswith(name + '.') for name in FORBIDDEN)
]
assert not loaded_forbidden, f'Loaded forbidden modules for {target}: {{loaded_forbidden}}'
"""
        result = _run_isolated(script)
        assert result.returncode == 0, (
            f"Boundary check failed for {target}:\n{result.stderr}"
        )


MINIMAL_LEAVES = (
    "django_ergo.costs.types",
    "django_ergo.async_tasks.admin",
    "django_ergo.async_tasks.mixin",
    "django_ergo.async_tasks.reaper",
    "django_ergo.async_tasks.registry",
    "django_ergo.async_tasks.types",
    "django_ergo.async_tasks.tasks",
    "django_ergo.decisions.assistant",
    "django_ergo.decisions.client",
    "django_ergo.decisions.constants",
    "django_ergo.decisions.ranking",
    "django_ergo.decisions.requests",
    "django_ergo.decisions.types",
    "django_ergo.assistants.spend",
    "django_ergo.knowledge.apps",
    "django_ergo.knowledge.models",
    "django_ergo.knowledge.articles",
    "django_ergo.knowledge.backends",
    "django_ergo.knowledge.changes",
    "django_ergo.knowledge.database",
    "django_ergo.knowledge.git",
    "django_ergo.knowledge.hierarchy",
    "django_ergo.knowledge.ingestion",
    "django_ergo.knowledge.paths",
    "django_ergo.knowledge.retrieval",
    "django_ergo.knowledge.schema",
    "django_ergo.knowledge.service",
    "django_ergo.knowledge.toolkit",
    "django_ergo.knowledge.usage",
    "django_ergo.knowledge.usage_files",
    "django_ergo.knowledge.management.commands.ergo_corpus",
)


def _check_leaf_imports(*, persisted: bool):
    modules = MINIMAL_LEAVES + (
        (
            "django_ergo.costs.models",
            "django_ergo.costs.ledger",
            "django_ergo.costs.adapters",
            "django_ergo.costs.coverage",
            "django_ergo.decisions.models",
            "django_ergo.decisions.accounting",
            "django_ergo.assistants",
            "django_ergo.assistants.assistant",
        )
        if persisted
        else ()
    )
    script = f"""
import importlib
import importlib.abc
import sys
FORBIDDEN = {FORBIDDEN_FACTORY_MODULES!r}
class BlockFactoryImports(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == n or fullname.startswith(n + '.') for n in FORBIDDEN):
            raise AssertionError('Forbidden module: ' + fullname)
sys.meta_path.insert(0, BlockFactoryImports())
from django.conf import settings
settings.configure(INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth'] +
    (['django_ergo'] if {persisted!r} else []) + ['django_ergo.knowledge'],
    DATABASES={{'default': {{'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}}}},
    SECRET_KEY='boundary-test-only')
import django
django.setup()
for module in {modules!r}:
    importlib.import_module(module)
from django_ergo.async_tasks import make_async_task_mixin
from django_ergo.decisions import DecisionSpec, FakeDecisionClient, StubDecisionClient
assert callable(make_async_task_mixin) and DecisionSpec and FakeDecisionClient and StubDecisionClient
if not {persisted!r}:
    from django_ergo.decisions import BinaryAnswer, BinaryQuestion, DecisionAssistant
    runner = DecisionAssistant(kind='safety', questions={{'safe': BinaryQuestion('Is this safe?')}},
        persist=False, client=FakeDecisionClient(answers={{'safe': BinaryAnswer(0.9)}}))
    assert runner.run('A harmless example').ok
if {persisted!r}:
    from django_ergo.decisions import DecisionCall
    assert DecisionCall
loaded = [m for m in sys.modules if any(m == n or m.startswith(n + '.') for n in FORBIDDEN)]
assert not loaded, loaded
"""
    result = _run_isolated(script)
    assert result.returncode == 0, result.stderr


def test_minimal_leaf_imports_do_not_load_factory_modules():
    _check_leaf_imports(persisted=False)


def test_persisted_leaf_imports_do_not_load_factory_modules():
    if os.environ.get("ERGO_TEST_INSTALLED") == "1" and (
        importlib.util.find_spec("pgvector") is None
        or importlib.util.find_spec("psycopg") is None
    ):
        pytest.skip("Minimal wheel has no legacy database dependencies")
    _check_leaf_imports(persisted=True)


def test_plugins_attachments_does_not_eagerly_import_epub_parser():
    """Importing attachments keeps EPUB detection cheap and the parser lazy."""
    conv_script = """
import importlib.abc
import sys

class BlockEpubParser(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'django_ergo.epub.parser' or fullname.startswith('django_ergo.epub.parser.'):
            raise AssertionError('Eagerly imported EPUB parser: ' + fullname)

sys.meta_path.insert(0, BlockEpubParser())

from django.conf import settings
settings.configure(
    INSTALLED_APPS=[
        'django.contrib.contenttypes',
        'django.contrib.auth',
        'django_ergo.knowledge',
    ],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='boundary-test-only',
)
import django
django.setup()

import django_ergo.epub as epub_pkg
import django_ergo.conversation.attachments as conv_att
assert epub_pkg.EPUB_MEDIA_TYPE == 'application/epub+zip'
assert conv_att.is_epub('application/epub+zip', 'book.epub')
assert 'django_ergo.epub.parser' not in sys.modules
"""
    conv_result = _run_isolated(conv_script)
    assert conv_result.returncode == 0, conv_result.stderr

    # Also verify plugins.attachments when legacy deps (pgvector/psycopg) are present.
    plugin_script = """
import importlib.abc
import importlib.util
import sys

if importlib.util.find_spec('pgvector') is None or importlib.util.find_spec('psycopg') is None:
    raise SystemExit(0)

class BlockEpubParser(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'django_ergo.epub.parser' or fullname.startswith('django_ergo.epub.parser.'):
            raise AssertionError('Eagerly imported EPUB parser: ' + fullname)

sys.meta_path.insert(0, BlockEpubParser())

from django.conf import settings
settings.configure(
    INSTALLED_APPS=[
        'django.contrib.contenttypes',
        'django.contrib.auth',
        'django_ergo',
        'django_ergo.knowledge',
    ],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='boundary-test-only',
)
import django
django.setup()

import django_ergo.plugins.attachments as plug_att
assert plug_att.EPUB_MEDIA_TYPE == 'application/epub+zip'
assert 'django_ergo.epub.parser' not in sys.modules
"""
    plugin_result = _run_isolated(plugin_script)
    assert plugin_result.returncode == 0, plugin_result.stderr


def test_conversation_epub_shim_preserves_backward_compatibility():
    """Legacy django_ergo.conversation.epub imports remain 100% functional."""
    script = """
from django_ergo.conversation.epub import (
    DEFAULT_EPUB_LIMITS,
    EPUB_MEDIA_TYPE,
    EpubError,
    EpubLimits,
    _ArchiveReader,
    _is_allowed_doctype,
    _parse_xml_bytes,
    _precheck_eocd_entries,
    format_epub_document,
    is_epub,
    parse_epub_bytes,
    read_bounded_bytes,
    read_epub_from_file,
    render_epub_bytes,
)

assert EPUB_MEDIA_TYPE == 'application/epub+zip'
assert is_epub(EPUB_MEDIA_TYPE, 'guide.epub')
assert DEFAULT_EPUB_LIMITS.max_entries > 0
assert callable(parse_epub_bytes)
assert callable(render_epub_bytes)
assert callable(read_epub_from_file)
assert issubclass(EpubError, Exception)
assert EpubLimits is not None
assert _ArchiveReader is not None
assert callable(_is_allowed_doctype)
assert callable(_parse_xml_bytes)
assert callable(_precheck_eocd_entries)
assert callable(format_epub_document)
assert callable(read_bounded_bytes)
"""
    result = _run_isolated(script)
    assert result.returncode == 0, result.stderr


def test_epub_alias_monkeypatch_is_transparent(monkeypatch):
    from django_ergo.conversation import epub
    from django_ergo.epub import parser

    assert epub is parser
    original_parse = parser.parse_epub_bytes
    original_format = parser.format_epub_document
    with monkeypatch.context() as patch:
        patch.setattr(epub, "parse_epub_bytes", lambda data, **kwargs: "parsed")
        patch.setattr(
            epub,
            "format_epub_document",
            lambda document, **kwargs: f"formatted {document}",
        )
        assert epub.render_epub_bytes(b"data") == "formatted parsed"
    assert parser.parse_epub_bytes is original_parse
    assert parser.format_epub_document is original_format


def test_custom_plugin_override_ignores_official_requirements():
    script = """
from django.conf import settings
settings.configure(INSTALLED_APPS=['django.contrib.contenttypes', 'django.contrib.auth'],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='test', DJANGO_ERGO={'BOT_PLUGINS': {'analysis': 'django_ergo.plugins.dev:DevPlugin'}})
import django
django.setup()
from django_ergo.bots.plugins import check_plugin_available, resolve_plugin_class
from django_ergo.plugins.dev import DevPlugin
assert check_plugin_available('analysis') == (True, '')
assert resolve_plugin_class('analysis') is DevPlugin
"""
    result = _run_isolated(script)
    assert result.returncode == 0, result.stderr


def test_optional_plugin_discovery_and_missing_extras():
    """Plugin discovery is lazy and missing extras/apps fail with actionable errors."""
    script = """
import builtins
import sys
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

settings.configure(
    INSTALLED_APPS=[
        'django.contrib.contenttypes',
        'django.contrib.auth',
        'django_ergo.knowledge',
    ],
    DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    SECRET_KEY='plugin-boundary-test-only',
)
import django
django.setup()

from django_ergo.bots.plugins import (
    OFFICIAL_PLUGINS,
    available_plugins,
    check_plugin_available,
    resolve_plugin_class,
)

discovered = available_plugins()
assert set(OFFICIAL_PLUGINS) <= set(discovered)
assert 'django_ergo.plugins.telegram' not in sys.modules
assert 'django_ergo.plugins.orca' not in sys.modules
assert 'django_ergo.plugins.runpod.plugin' not in sys.modules

# Missing INSTALLED_APPS entries fail with ImproperlyConfigured naming the app.
for plugin_name, expected_app in (
    ('runpod', 'django_ergo.plugins.runpod'),
    ('analysis', 'django_ergo'),
    ('private_exports', 'django_ergo'),
):
    ok, reason = check_plugin_available(plugin_name)
    assert not ok
    assert expected_app in reason
    try:
        resolve_plugin_class(plugin_name)
    except ImproperlyConfigured as exc:
        assert expected_app in str(exc)
    else:
        raise AssertionError(f'Expected ImproperlyConfigured for {plugin_name}')

# Missing optional Python dependencies: plugins stay importable lazily,
# check_plugin_available reports the missing extra, runtime execution raises
# an actionable ImportError, and resolve_plugin_class handles import-time failures.
import importlib.util as _iu
from unittest.mock import patch

with patch.object(_iu, 'find_spec', return_value=None):
    for plugin_name, extra in (
        ('dev', 'bots'),
        ('hindsight_memory', 'bots'),
        ('browser', 'browser'),
        ('observability', 'observability'),
    ):
        ok, reason = check_plugin_available(plugin_name)
        assert not ok
        assert f'django-ergo[{extra}]' in reason, reason

orig_import = builtins.__import__
blocked = {'yaml', 'httpx'}

def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name.split('.')[0] in blocked:
        exc = ModuleNotFoundError(f'No module named {name!r}')
        exc.name = name.split('.')[0]
        raise exc
    return orig_import(name, globals, locals, fromlist, level)

for mod in list(sys.modules):
    if mod.split('.')[0] in blocked or mod in (
        'django_ergo.plugins.dev',
        'django_ergo.plugins.hindsight_memory',
    ):
        sys.modules.pop(mod, None)

builtins.__import__ = fake_import
try:
    dev_cls = resolve_plugin_class('dev')
    hm_cls = resolve_plugin_class('hindsight_memory')
    assert dev_cls.name == 'dev'
    assert hm_cls.name == 'hindsight_memory'

    import django_ergo.plugins.dev as dev_mod
    try:
        dev_mod._definitions()
    except ImportError as exc:
        assert 'django-ergo[bots]' in str(exc)
    else:
        raise AssertionError('Expected ImportError when dev calls _definitions() without yaml')

    import django_ergo.plugins.hindsight_memory as hm_mod
    try:
        hm_mod._request('GET', 'bank', 'path', None, 1.0)
    except ImportError as exc:
        assert 'django-ergo[bots]' in str(exc)
    else:
        raise AssertionError('Expected ImportError when hindsight_memory calls _request() without httpx')

    # If a known plugin fails at import time due to a missing dependency,
    # resolve_plugin_class surfaces the extra instead of "Unknown bot plugin".
    with patch('django_ergo.bots.plugins.import_string', side_effect=ModuleNotFoundError("No module named 'yaml'", name='yaml')):
        try:
            resolve_plugin_class('dev')
        except ImportError as exc:
            assert 'yaml' in str(exc)
            assert 'django-ergo[bots]' in str(exc)
        else:
            raise AssertionError('Expected ImportError from resolve_plugin_class for missing dep')
finally:
    builtins.__import__ = orig_import

# Unknown plugin names still raise ValueError.
try:
    resolve_plugin_class('definitely_not_a_plugin')
except ValueError as exc:
    assert 'Unknown bot plugin' in str(exc)
else:
    raise AssertionError('Expected ValueError for unknown plugin')
"""
    result = _run_isolated(script)
    assert result.returncode == 0, result.stderr


def test_pyproject_defines_composable_core_and_factory_extras():
    """pyproject.toml exposes clean core/factory extras while keeping legacy ones."""
    data = tomllib.loads(
        (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text()
    )
    project = data["project"]
    from packaging.requirements import Requirement

    base_names = {Requirement(dep).name.lower() for dep in project["dependencies"]}
    assert base_names == {"django", "django-environ", "pydantic"}

    extras = project["optional-dependencies"]
    expected_extras = {
        "core",
        "attention",
        "decisions",
        "epub",
        "orca",
        "kubectl",
        "runpod",
        "factory",
        "analysis-runner",
        "analysis-controller",
        "async-tasks",
        "legacy",
        "openai",
        "google",
        "claude",
        "celery",
        "filesystem",
        "bots",
        "browser",
        "images",
        "observability",
        "telegram",
        "telemetry",
        "dev",
    }
    assert expected_extras <= set(extras)

    decisions_names = {Requirement(dep).name.lower() for dep in extras["decisions"]}
    assert {"httpx", "idna"} <= decisions_names

    factory_names = {Requirement(dep).name.lower() for dep in extras["factory"]}
    assert {
        "pyyaml",
        "jinja2",
        "markdown-it-py",
        "httpx",
        "playwright",
        "pillow",
        "matplotlib",
        "telethon",
        "kubernetes",
        "celery",
        "psycopg",
        "pgvector",
        "openai",
        "anthropic",
    } <= factory_names
