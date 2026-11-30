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
    assert session.metadata == {}  # no credential-bearing kwargs persisted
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
