import sys
import types

import pytest

from django_ergo.embed import worker
from django_ergo.embed.host import TurnControl
from django_ergo.embed.host import TurnRequest
from tests import embed_host
from tests.test_embed import ALICE  # noqa: F401
from tests.test_embed import host  # noqa: F401
from tests.test_embed import make
from tests.test_embed import submit

pytestmark = pytest.mark.django_db


def test_celery_adapter_registers_a_plain_task_calling_run_turn():
    registered = {}

    class App:
        def task(self, **opts):
            def deco(fn):
                registered[opts["name"]] = (fn, opts)
                return fn

            return deco

    from django_ergo.embed.adapters.celery import register

    task = register(App())
    assert registered["django_ergo.embed.run_turn"][1]["acks_late"] is True
    turn = submit(make())
    assert task(turn["id"]) == "completed"
    assert task(turn["id"]) == "skipped"  # duplicate broker delivery


def test_django_q_adapter_enqueues_by_dotted_path(monkeypatch):
    calls = []
    tasks = types.ModuleType("django_q.tasks")
    tasks.async_task = lambda *a, **k: calls.append(a)
    monkeypatch.setitem(sys.modules, "django_q", types.ModuleType("django_q"))
    monkeypatch.setitem(sys.modules, "django_q.tasks", tasks)
    from django_ergo.embed.adapters.django_q import enqueue

    enqueue("abc")
    assert calls == [("django_ergo.embed.worker.run_turn", "abc")]


def test_adapters_import_without_their_brokers():
    import django_ergo.embed.adapters.celery
    import django_ergo.embed.adapters.django_q  # noqa: F401


# --- legacy conversation runtime adapter (needs the legacy app: example_app) ---


def _need_legacy():
    from django.apps import apps

    if not apps.is_installed("django_ergo"):
        pytest.skip("legacy django_ergo app is not installed")


def _fake_engine_class():
    from django_ergo.conversation.engine import Engine
    from django_ergo.conversation.engine import EngineResponse

    class Fake(Engine):
        engine_type = "openai"
        configs = []

        def __init__(self, config=None):
            type(self).configs.append(dict(config or {}))
            self.api_key = (config or {}).get("api_key")

        async def start_session(self, session):
            return "fake-session"

        async def resume_session(self, session):
            return None

        async def send(self, session, message, additional_tools=None):
            yield EngineResponse(event_type="text", text=f"fake:{message}")
            yield EngineResponse(event_type="done")

        async def submit_tool_result(self, *a, **k):
            raise NotImplementedError
            yield

        def reconstruct_messages(self, session):
            return []

        async def close_session(self, session):
            return None

        def get_tool_adapter(self):
            from unittest.mock import MagicMock

            return MagicMock()

    return Fake


@pytest.mark.django_db(transaction=True)
def test_legacy_runtime_adapter_reuses_conversation_runtime(
    monkeypatch, django_user_model
):
    _need_legacy()
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.embed.legacy_runtime import api_engine

    Fake = _fake_engine_class()
    monkeypatch.setattr(
        "django_ergo.conversation.runtime.build_engine",
        lambda spec: Fake(config=spec.config),
    )
    user = django_user_model.objects.create(username="alice")
    engine = api_engine(
        engine_type="openai",
        config=lambda request: {"api_key": "sk-test-host-resolved"},
        user=lambda request: user,
    )
    monkeypatch.setattr(embed_host.Host, "engines", lambda self: {"fake": engine})
    cid = make()
    result = worker.run_turn(submit(cid, "hello")["id"])
    assert result == "completed"
    session = ConversationSession.objects.get()
    # only the embed conversation id is persisted: no credential-bearing kwargs
    assert session.metadata == {"embed_conversation_id": str(cid)}
    assert "sk-test" not in repr(list(ConversationSession.objects.values()))
    from django_ergo.embed.models import EmbedConversation

    assert EmbedConversation.objects.get(pk=cid).runtime_ref == str(session.id)
    assert Fake.configs[-1] == {"api_key": "sk-test-host-resolved"}


def test_legacy_runtime_rejects_non_api_engines_and_missing_credentials():
    _need_legacy()
    from django_ergo.embed.host import EngineUnavailable
    from django_ergo.embed.legacy_runtime import api_engine

    with pytest.raises(ValueError):
        api_engine(engine_type="claude_code", config=lambda r: {}, user=lambda r: None)
    run = api_engine(engine_type="openai", config=lambda r: None, user=lambda r: None)
    request = TurnRequest("c", "t", "x", "y", "ref", "", "m", ())
    with pytest.raises(EngineUnavailable):
        run(request, TurnControl(lambda: False))


# --- hardening: credentials, session binding, approvals ---------------------


def _request(**kw):
    base = {
        "conversation_id": "c",
        "turn_id": "t",
        "tenant": "x",
        "owner": "y",
        "engine_ref": "ref",
        "runtime_ref": "",
        "message": "m",
        "history": (),
    }
    return TurnRequest(**{**base, **kw})


@pytest.mark.parametrize(
    "cfg",
    [
        {"model": "x"},  # truthy, but no key
        {"api_key": ""},
        {"api_key": "  "},
        {"api_key": 123},
        {"api_key_env": "OPENAI_API_KEY"},
        {"api_key": "sk-ok", "api_key_env": "OPENAI_API_KEY"},
        {"api_key": "sk-ok", "_pool_account": "other"},
        {"api_key": "sk-ok", "unknown": 1},
        "sk-string",
        ["api_key"],
    ],
)
def test_truthy_config_without_an_explicit_host_key_fails_closed(cfg, monkeypatch):
    _need_legacy()
    from django_ergo.embed.host import EngineUnavailable
    from django_ergo.embed.legacy_runtime import api_engine

    monkeypatch.setenv("OPENAI_API_KEY", "sk-ENV-SENTINEL")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ENV-SENTINEL")
    built = []
    monkeypatch.setattr(
        "django_ergo.conversation.runtime.build_engine",
        lambda spec: built.append(spec),
    )
    for kind in ("openai", "claude", "google"):
        run = api_engine(engine_type=kind, config=lambda r: cfg, user=lambda r: None)
        with pytest.raises(EngineUnavailable):
            run(_request(), TurnControl(lambda: False))
    assert built == []  # no engine (so no env fallback) was ever constructed


def test_fireworks_is_not_a_host_credentialed_engine():
    _need_legacy()
    from django_ergo.embed.legacy_runtime import api_engine

    with pytest.raises(ValueError):
        api_engine(engine_type="fireworks", config=lambda r: {}, user=lambda r: None)


@pytest.mark.django_db(transaction=True)
def test_real_engines_use_only_the_explicit_host_key(monkeypatch, django_user_model):
    _need_legacy()
    from django_ergo.conversation.runtime import EngineSpec
    from django_ergo.conversation.runtime import build_engine

    monkeypatch.setenv("OPENAI_API_KEY", "sk-ENV-SENTINEL")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ENV-SENTINEL")
    for kind in ("openai", "claude", "google"):
        engine = build_engine(
            EngineSpec(engine_type=kind, config={"api_key": "sk-host-explicit"})
        )
        assert engine.api_key == "sk-host-explicit"


def _session_setup(monkeypatch, django_user_model):
    from django_ergo.conversation.models import ConversationSession
    from django_ergo.embed.legacy_runtime import api_engine

    Fake = _fake_engine_class()
    monkeypatch.setattr(
        "django_ergo.conversation.runtime.build_engine",
        lambda spec: Fake(config=spec.config),
    )
    alice = django_user_model.objects.create(username="alice")
    mallory = django_user_model.objects.create(username="mallory")
    run = api_engine(
        engine_type="openai",
        config=lambda r: {"api_key": "sk-host"},
        user=lambda r: alice if r.owner == "alice" else mallory,
    )
    return ConversationSession, run, alice, mallory


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("bad", ["not-a-uuid", "../etc", "123", "x" * 64])
def test_malformed_runtime_refs_are_refused(bad, monkeypatch, django_user_model):
    _need_legacy()
    from django_ergo.embed.host import EngineUnavailable

    _, run, _, _ = _session_setup(monkeypatch, django_user_model)
    with pytest.raises(EngineUnavailable):
        run(_request(owner="alice", runtime_ref=bad), TurnControl(lambda: False))


@pytest.mark.django_db(transaction=True)
def test_runtime_ref_cannot_attach_another_users_session_or_engine(
    monkeypatch, django_user_model
):
    _need_legacy()
    from django_ergo.embed.host import EngineUnavailable

    Session, run, alice, mallory = _session_setup(monkeypatch, django_user_model)
    own = Session.objects.create(
        user=alice,
        engine_type="openai",
        transport_type="api",
        status="active",
        metadata={"embed_conversation_id": "c1"},
    )
    ctl = TurnControl(lambda: False)
    # another user presents alice's session id
    with pytest.raises(EngineUnavailable):
        run(
            _request(owner="mallory", conversation_id="c1", runtime_ref=str(own.id)),
            ctl,
        )
    # same user, but a different embed conversation
    with pytest.raises(EngineUnavailable):
        run(
            _request(owner="alice", conversation_id="c2", runtime_ref=str(own.id)),
            ctl,
        )
    # same user and conversation, but another engine type
    own.engine_type = "claude"
    own.save()
    with pytest.raises(EngineUnavailable):
        run(
            _request(owner="alice", conversation_id="c1", runtime_ref=str(own.id)),
            ctl,
        )
    own.refresh_from_db()
    assert own.engine_type == "claude"  # untouched
    assert Session.objects.count() == 1  # nothing created or mutated
    # and the legitimate owner/engine/conversation still resumes
    own.engine_type = "openai"
    own.save()
    out = run(
        _request(owner="alice", conversation_id="c1", runtime_ref=str(own.id)), ctl
    )
    assert out.runtime_ref == str(own.id)


@pytest.mark.django_db(transaction=True)
def test_pending_approval_fails_the_turn_and_never_approves(
    monkeypatch, django_user_model
):
    _need_legacy()
    from django_ergo.conversation.runner import PendingApproval
    from django_ergo.embed.legacy_runtime import api_engine
    from django_ergo.embed.models import EmbedMessage
    from django_ergo.embed.models import EmbedTurn

    async def events(*a, **k):
        yield type("E", (), {"text": "partial before approval"})()
        yield PendingApproval(tool_use_id="1", tool_name="delete", arguments={})

    monkeypatch.setattr("django_ergo.conversation.runner.run_conversation_turn", events)
    Fake = _fake_engine_class()
    monkeypatch.setattr(
        "django_ergo.conversation.runtime.build_engine",
        lambda spec: Fake(config=spec.config),
    )
    user = django_user_model.objects.create(username="alice")
    engine = api_engine(
        engine_type="openai",
        config=lambda r: {"api_key": "sk-host"},
        user=lambda r: user,
    )
    monkeypatch.setattr(embed_host.Host, "engines", lambda self: {"fake": engine})
    turn = submit(make(), "do it")
    assert worker.run_turn(turn["id"]) == "failed"
    row = EmbedTurn.objects.get(pk=turn["id"])
    assert row.error_code == "approval_required"
    assert not EmbedMessage.objects.filter(role="assistant").exists()
