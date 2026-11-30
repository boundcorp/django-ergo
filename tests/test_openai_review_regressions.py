"""Independent acceptance controls. Every key is synthetic; no request is sent."""

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from django.test import override_settings

from django_ergo.conversation.engines.openai_api import OpenAIAPIEngine
from django_ergo.conversation.runtime import EngineSpec
from django_ergo.conversation.runtime import build_engine
from django_ergo.embedding_providers import OpenAIEmbeddingProvider
from django_ergo.embedding_providers import get_embedding_provider
from django_ergo.openai_credentials import voice_openai_key

HOST = {"OPENAI_API_KEY_ENV": "REVIEW_HOST_ALIAS"}


@pytest.fixture(autouse=True)
def keys(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "fake-old")
    monkeypatch.setenv("REVIEW_HOST_ALIAS", "fake-org")
    monkeypatch.setenv("REVIEW_PRIVATE_ALIAS", "fake-private")


@pytest.mark.parametrize("path", ["engine", "wrapper", "default", "provider", "bot"])
@pytest.mark.parametrize("value", ["fake-org", None, ""])
def test_unconfigured_paths_fail_closed_independently(path, value, monkeypatch):
    from django_ergo.bots import pools
    from django_ergo.bots.definition import BotDefinition
    from django_ergo.bots.providers import parse_providers
    from django_ergo.bots.runtime import Bot

    monkeypatch.setattr(
        pools, "privacy_for", lambda *a: SimpleNamespace(restricted=False)
    )
    if value is None:
        monkeypatch.delenv("REVIEW_HOST_ALIAS")
    else:
        monkeypatch.setenv("REVIEW_HOST_ALIAS", value)

    def build():
        if path == "engine":
            return OpenAIAPIEngine({})
        if path == "wrapper":
            return build_engine(EngineSpec("openai"))
        if path == "default":
            return build_engine()
        if path == "provider":
            providers = parse_providers("providers: {org: {type: openai, models: [m]}}")
            kind, config, name = providers.engine("org/m")
            assert not name
            return build_engine(EngineSpec(kind, config=config))
        return build_engine(Bot(BotDefinition(name="inherited")).engine_spec())

    with override_settings(DJANGO_ERGO=HOST):
        if value:
            engine = build()
            assert engine.api_key == "fake-org"
            assert engine.client.api_key == "fake-org"
        else:
            with pytest.raises(ValueError, match="REVIEW_HOST_ALIAS"):
                build()


@pytest.mark.parametrize(
    "consumer", ["embedding", "configured_embedding", "voice", "transcription"]
)
@pytest.mark.parametrize("value", [None, ""])
async def test_missing_host_never_constructs_sdk(consumer, value, monkeypatch):
    import openai

    from django_ergo.conversation import spend_guard

    async def no_ledger():
        return None

    monkeypatch.setattr(spend_guard, "check_unguarded_dispatch", no_ledger)
    from django_ergo.conversation.attachments import openai_transcription

    def forbidden(**kw):
        pytest.fail("SDK constructed before missing-key refusal")

    monkeypatch.setattr(openai, "OpenAI", forbidden)
    monkeypatch.setattr(openai, "AsyncOpenAI", forbidden)
    if value is None:
        monkeypatch.delenv("REVIEW_HOST_ALIAS")
    else:
        monkeypatch.setenv("REVIEW_HOST_ALIAS", value)

    async def consume():
        if consumer == "embedding":
            OpenAIEmbeddingProvider({})
        elif consumer == "configured_embedding":
            get_embedding_provider()
        elif consumer == "voice":
            voice_openai_key()
        else:
            await openai_transcription(b"fake", "audio/wav", "fake.wav")

    with (
        override_settings(DJANGO_ERGO=HOST),
        pytest.raises(ValueError, match="REVIEW_HOST_ALIAS"),
    ):
        await consume()


@pytest.mark.parametrize("value", ["fake-private", None, ""])
def test_voice_override_has_priority_and_never_rescues_missing(value, monkeypatch):
    if value is None:
        monkeypatch.delenv("REVIEW_PRIVATE_ALIAS")
    else:
        monkeypatch.setenv("REVIEW_PRIVATE_ALIAS", value)
    with override_settings(
        DJANGO_ERGO={**HOST, "VOICE_OPENAI_API_KEY_ENV": "REVIEW_PRIVATE_ALIAS"}
    ):
        if value:
            assert voice_openai_key() == value
        else:
            with pytest.raises(ValueError, match="REVIEW_PRIVATE_ALIAS"):
                voice_openai_key()


@pytest.mark.parametrize("factory", ["scrub", "codex", "claude"])
def test_raw_settings_before_client_and_override(factory, monkeypatch):
    from django_ergo import openai_env
    from django_ergo.conversation.engines.claude_code import child_env as claude
    from django_ergo.conversation.engines.codex_cli import child_env as codex
    from django_ergo.protected_env import scrubbed_env

    monkeypatch.setattr(openai_env, "_NAMES", set())
    with override_settings(DJANGO_ERGO=HOST):
        env = {"REVIEW_HOST_ALIAS": "fake-org", "GEMINI_API_KEY": "fake-google"}
        out = {"scrub": scrubbed_env, "codex": codex, "claude": claude}[factory](env)
        assert "REVIEW_HOST_ALIAS" not in out
        assert out["GEMINI_API_KEY"] == "fake-google"


def test_standalone_global_selector_withheld_before_django_setup():
    # Acceptance assertion: deliberately fails if the newly introduced selector leaks.
    code = """import os,json
from django_ergo.protected_env import scrubbed_env
from django.conf import settings
assert not settings.configured
assert "REVIEW_STANDALONE_ALIAS" not in scrubbed_env()
"""
    env = {
        "PATH": os.environ["PATH"],
        "HOME": os.environ["HOME"],
        "PYTHONPATH": os.environ["PYTHONPATH"],
        "ERGONAUT_OPENAI_API_KEY_ENV": "REVIEW_STANDALONE_ALIAS",
        "REVIEW_STANDALONE_ALIAS": "fake-org",
    }
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        env=env,
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("consumer", ["chat", "embedding", "transcription"])
async def test_each_consumer_sends_org_key_with_explicit_sdk_argument(
    consumer, monkeypatch
):
    import httpx
    import openai

    from django_ergo.conversation import spend_guard
    from django_ergo.conversation.attachments import openai_transcription

    async def no_ledger():
        return None

    monkeypatch.setattr(spend_guard, "check_unguarded_dispatch", no_ledger)
    seen = []

    def handler(request):
        seen.append((request.url.path, request.headers["authorization"]))
        return httpx.Response(
            200,
            json={
                "object": "list",
                "data": [
                    {"object": "embedding", "index": 0, "embedding": [0.0] * 1536}
                ],
                "text": "fake",
            },
        )

    sync, async_ = openai.OpenAI, openai.AsyncOpenAI

    def sync_build(**kw):
        assert kw["api_key"] == "fake-org"
        return sync(
            **kw, http_client=httpx.Client(transport=httpx.MockTransport(handler))
        )

    def async_build(**kw):
        assert kw["api_key"] == "fake-org"
        return async_(
            **kw, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )

    monkeypatch.setattr(openai, "OpenAI", sync_build)
    monkeypatch.setattr(openai, "AsyncOpenAI", async_build)
    with override_settings(DJANGO_ERGO=HOST):
        if consumer == "chat":
            await OpenAIAPIEngine({}).client.models.list()
        elif consumer == "embedding":
            get_embedding_provider().generate_embedding("fake")
        else:
            await openai_transcription(b"fake", "audio/wav", "fake.wav")
    assert len(seen) == 1
    assert seen[0][1] == "Bearer fake-org"


def test_settings_reload_and_constructed_engine_snapshot(monkeypatch):
    with override_settings(DJANGO_ERGO=HOST):
        first = OpenAIAPIEngine({})
        assert first.api_key == "fake-org"
    with override_settings(DJANGO_ERGO={"OPENAI_API_KEY_ENV": "REVIEW_PRIVATE_ALIAS"}):
        assert OpenAIAPIEngine({}).api_key == "fake-private"
        assert voice_openai_key() == "fake-private"
        assert first.api_key == "fake-org"  # intentional instance lifetime


@pytest.mark.parametrize("boundary", ["claude", "codex", "catalog"])
async def test_global_alias_filtered_at_final_boundary_without_registration(
    boundary, monkeypatch
):
    from django_ergo import openai_env
    from django_ergo.conversation.engines import claude_code
    from django_ergo.conversation.engines import codex_cli

    monkeypatch.setattr(openai_env, "_NAMES", set())
    seen = []

    async def capture(*args, **kwargs):
        seen.append(kwargs["env"])
        message = "captured local launch"
        raise RuntimeError(message)

    monkeypatch.setattr(claude_code.asyncio, "create_subprocess_exec", capture)
    env = {
        "REVIEW_HOST_ALIAS": "fake-override",
        "CLAUDE_CODE_OAUTH_TOKEN": "fake-native",
    }

    async def launch():
        if boundary == "claude":
            await claude_code.ClaudeCodeClient(command="fake")._run([], [], env, "m")
        elif boundary == "catalog":
            await codex_cli.model_catalog("fake", [], env)
        else:
            await codex_cli._Session(SimpleNamespace(command="fake"), [], env).start()

    with (
        override_settings(DJANGO_ERGO=HOST),
        pytest.raises(RuntimeError, match="captured local launch"),
    ):
        await launch()
    assert len(seen) == 1
    assert "REVIEW_HOST_ALIAS" not in seen[0]
    assert seen[0]["CLAUDE_CODE_OAUTH_TOKEN"] == "fake-native"


@pytest.mark.parametrize("phase", ["launch", "resume"])
def test_global_alias_cannot_return_through_local_shell_overrides(phase, monkeypatch):
    from django_ergo import openai_env
    from django_ergo.plugins.local_shell import LocalShellPlugin

    monkeypatch.setattr(openai_env, "_NAMES", set())
    with override_settings(DJANGO_ERGO=HOST):
        plugin = LocalShellPlugin(
            None, {"pass_env": ["REVIEW_HOST_ALIAS"], "secrets": ["REVIEW_HOST_ALIAS"]}
        )
        plugin.on_load()
        assert "REVIEW_HOST_ALIAS" not in plugin.env(
            SimpleNamespace(secret=lambda _: "fake-private")
        )


def test_role_probe_does_not_restore_key_from_host_up_state(tmp_path, monkeypatch):
    """All state is synthetic: do not read the real HOME or running instance."""
    import runpy
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    state = tmp_path / ".ergonaut"
    state.mkdir()
    (state / "up.json").write_text(
        json.dumps(
            {
                "pid": os.getpid(),
                "env": {"BOUNDCORP_ORG_OPENAI_KEY": "fake-restored-from-up-state"},
            }
        )
    )
    monkeypatch.setenv("HOME", str(tmp_path))
    helper = runpy.run_path(
        str(root / "ergonaut/ergonaut/tests/test_openai_selector_roles.py")
    )["probe"]
    out = helper(
        {
            "ERGONAUT_OPENAI_API_KEY_ENV": "BOUNDCORP_ORG_OPENAI_KEY",
            "OPENAI_API_KEY": "fake-old",
        },
        "web",
    )
    assert out["used"] == [], (
        "keyless probe restored a credential from synthetic up.json"
    )
    assert "BOUNDCORP_ORG_OPENAI_KEY" in out["errors"]["embedding"]
