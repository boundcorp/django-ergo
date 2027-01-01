"""Compatibility contract captured from bots.py at fc7e8976 before splitting.

Response schema digests use sorted JSON from Pydantic's model_json_schema().
The route snapshot includes path-operation order, auth, names and response schemas;
registration_order separately records the original decorator execution order.
"""

from __future__ import annotations

import ast
import hashlib
import inspect
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from asgiref.sync import async_to_sync

from ergonaut.api import bots
from ergonaut.api.bots import catalog, transcripts, turns

BASELINE = json.loads(Path(__file__).with_name("bots_package_baseline.json").read_text())


def route_snapshot(router):
    routes = []
    for path, path_view in router.path_operations.items():
        for operation in path_view.operations:
            responses = {}
            for code, model in operation.response_models.items():
                schema = model.model_json_schema() if hasattr(model, "model_json_schema") else str(model)
                responses[str(code)] = hashlib.sha256(json.dumps(schema, sort_keys=True).encode()).hexdigest()
            routes.append(
                {
                    "path": path,
                    "methods": operation.methods,
                    "handler": operation.view_func.__name__,
                    "module": operation.view_func.__module__,
                    "url_name": path_view.url_name,
                    "auth": re.sub(r" at 0x[0-9a-f]+", "", str(operation.auth_param)),
                    "operation_id": operation.operation_id,
                    "summary": operation.summary,
                    "description": operation.description,
                    "response": responses,
                }
            )
    return routes


def test_original_facade_exports():
    assert all(hasattr(bots, name) for name in BASELINE["exports"])
    for name in BASELINE["functions"] + BASELINE["classes"]:
        symbol = getattr(bots, name)
        assert callable(symbol)
        assert symbol.__module__ == "ergonaut.api.bots"
    assert bots.session_detail is transcripts.session_detail
    assert bots.send_message is turns.send_message
    assert bots.router.auth is bots.user_auth
    assert bots.router.tags == ["bots"]


def test_exact_route_contract():
    assert sum(len(path.operations) for path in bots.router.path_operations.values()) == 70
    assert route_snapshot(bots.router) == BASELINE["routes"]
    paths = list(bots.router.path_operations)
    assert paths.index("/bots/session-search") < paths.index("/bots/{bot}")
    assert paths.index("/bots/spoke/report-work") < paths.index("/bots/{bot}")


def test_original_registration_order():
    declarations = []
    for statement in ast.parse(inspect.getsource(bots)).body:
        if not isinstance(statement, ast.Expr) or not isinstance(statement.value, ast.Call):
            continue
        registration = statement.value
        decorator = registration.func
        if not isinstance(decorator, ast.Call) or not isinstance(decorator.func, ast.Attribute):
            continue
        if not isinstance(decorator.func.value, ast.Name) or decorator.func.value.id != "router":
            continue
        declarations.append(
            {
                "path": ast.literal_eval(decorator.args[0]),
                "method": decorator.func.attr.upper(),
                "handler": registration.args[0].attr,
            }
        )
    assert declarations == BASELINE["registration_order"]


@pytest.mark.parametrize("filtered", [False, True])
def test_transcript_facade_patches(monkeypatch, filtered):
    """Both paging branches must use live patched history and call providers."""
    session = Mock(id="session", user_id="other-owner")
    session.compactions.all.return_value = []
    session.messages.filter.return_value.order_by.return_value.values_list.return_value = [7]
    query = Mock()
    query.filter.return_value.first.return_value = session
    monkeypatch.setattr(bots, "visible_sessions", Mock(return_value=query))
    monkeypatch.setattr(bots, "with_open_counts", lambda rows: rows)
    monkeypatch.setattr(bots, "uuid_or_404", lambda value: value)
    monkeypatch.setattr(bots, "_session_message_catalog", Mock(return_value=bots.MessageTagCatalog()))
    monkeypatch.setattr(bots, "page_start", Mock(return_value=7))
    monkeypatch.setattr(bots, "attach_attention", Mock())
    summary = Mock(return_value={"id": "patched-session"})
    monkeypatch.setattr(bots, "session_out", summary)
    for name in (
        "debug_shortcut_available",
        "requests_out",
        "workers_out",
        "get_todos",
        "pending_wakes",
        "peek_inbox",
        "sent_out",
        "retry_model_for",
        "session_prs",
    ):
        monkeypatch.setattr(bots, name, Mock(return_value=[]))
    monkeypatch.setattr(bots.recurring_wakes, "list_schedules", Mock(return_value=[]))
    monkeypatch.setattr(bots, "call_out", lambda call: {"id": call})
    with (
        patch("ergonaut.api.bots.calls_in", return_value=["paged-call"]) as calls_in,
        patch("ergonaut.api.bots.calls_at_sequences", return_value=["tagged-call"]) as calls_at_sequences,
        patch("ergonaut.api.bots.SessionSource") as history,
    ):
        history.return_value.messages.return_value = []
        result = transcripts.session_detail(
            SimpleNamespace(auth=SimpleNamespace(pk="viewer")), "session", tag=["tagged"] if filtered else []
        )
        assert result["session"] == {"id": "patched-session"}
        summary.assert_called_once_with(session)
        if filtered:
            calls_at_sequences.assert_called_once_with(session, {7})
            calls_in.assert_not_called()
            history.assert_called_once_with(session, sequences={7}, include_attribution=False)
            assert result["calls"] == [{"id": "tagged-call"}]
        else:
            calls_in.assert_called_once_with(session, 7, None)
            calls_at_sequences.assert_not_called()
            history.assert_called_once_with(session, first_line=7, before_line=None, include_attribution=False)
            assert result["calls"] == [{"id": "paged-call"}]


def test_queue_message_facade_patch(monkeypatch):
    session = SimpleNamespace(id="session", bot_name="bot", status="active")
    request = SimpleNamespace(auth=SimpleNamespace(pk="user", is_authenticated=True), _ergonaut_auth_method="api_key")
    monkeypatch.setattr(bots, "get_session", AsyncMock(return_value=session))
    monkeypatch.setattr(bots, "get_bot", Mock())
    latest = Mock(return_value={"queued": True})
    monkeypatch.setattr(bots, "latest_turn", latest)
    with patch("ergonaut.api.bots.queue_message", return_value=True) as enqueue:
        assert async_to_sync(turns.send_message)(request, "session", bots.MessageIn(text="hello")) == {"queued": True}
    enqueue.assert_called_once_with(
        "session",
        "hello",
        [],
        authenticated_user_id=None,
        author_user_id="user",
        api_key_user_id="user",
        interrupt=False,
        active_tag_scope=None,
    )
    latest.assert_called_once_with(session, queued=True)


def test_cross_module_facade_helpers(monkeypatch):
    lookup = Mock(return_value="patched-bot")
    serialize = Mock(return_value=[{"id": "patched-kb"}])
    monkeypatch.setattr(bots, "get_bot", lookup)
    monkeypatch.setattr(bots, "bot_kbs", serialize)
    assert catalog.list_kbs(SimpleNamespace(auth="user"), "bot") == [{"id": "patched-kb"}]
    lookup.assert_called_once_with("bot", "user")
    serialize.assert_called_once_with("patched-bot")
