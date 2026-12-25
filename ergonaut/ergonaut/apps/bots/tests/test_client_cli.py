"""The Ergo client skill's ``ergonaut-remote`` command against a live server, with an API key."""

import importlib.util
import json
import textwrap

import django_ergo.bots
import pytest
from django.contrib.auth import get_user_model
from django_ergo.bots import webhooks

from ergonaut.apps.bots.loading import load_registry
from ergonaut.apps.bots.tests.fakes import fake_registry, say, tool_call
from ergonaut.apps.users.models import ApiKey

SCRIPT = django_ergo.bots.__path__[0] + "/skill_library/ergo-client/scripts/ergonaut_remote.py"

BOT = """
name: kitchen
description: Runs the kitchen
engine: {type: claude}
tools: [tools/pantry.py]
"""

TOOLS = """
from django_ergo.bots import bot_tool

@bot_tool(requires_approval=True)
def order(item: str) -> str:
    return f"ordered {item}"
"""


@pytest.fixture
def ergo(tmp_path, monkeypatch, live_server):
    spec = importlib.util.spec_from_file_location("ergo_client_cli", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "CONFIG", tmp_path / "client.json")
    monkeypatch.delenv("ERGONAUT_URL", raising=False)
    monkeypatch.delenv("ERGONAUT_API_KEY", raising=False)
    user = get_user_model().objects.create_user("cook", "cook@example.com", "pw")
    _, key = ApiKey.issue(user, "test")
    assert module.main(["login", live_server.url, "--name", "test", "--key", key]) == 0
    return module


@pytest.fixture
def kitchen(tmp_path):
    folder = tmp_path / "kitchen"
    (folder / "tools").mkdir(parents=True)
    (folder / "agents.md").write_text("You run the kitchen.")
    (folder / "tools" / "pantry.py").write_text(textwrap.dedent(TOOLS))
    (folder / "bot.yaml").write_text(textwrap.dedent(BOT))

    def install(*responses):
        registry, client = fake_registry(folder, *responses)
        webhooks.set_registry(registry)
        return client

    yield install
    webhooks.set_registry(load_registry)


@pytest.mark.django_db(transaction=True)
def test_ergo_client_runs_a_thread_end_to_end(ergo, kitchen, capsys):
    kitchen(
        say("Hello from the kitchen."),
        tool_call("order", {"item": "eggs"}),
        say("Ordered the eggs.", status="Eggs ordered"),
    )
    assert ergo.main(["whoami"]) == 0
    assert "cook@example.com" in capsys.readouterr().out
    assert ergo.main(["bots"]) == 0
    assert "kitchen: Runs the kitchen" in capsys.readouterr().out

    assert ergo.main(["new", "kitchen", "Say hello", "--title", "Hello", "--wait", "--timeout", "20"]) == 0
    captured = capsys.readouterr()
    assert "Hello from the kitchen." in captured.out
    thread = captured.err.split()[1]

    assert ergo.main(["send", thread[:8], "Order eggs", "--wait", "--timeout", "20"]) == 0
    out = capsys.readouterr().out
    assert "Waiting for approval" in out and "order" in out

    call_id = next(
        line.removeprefix("Approval call ID: ") for line in out.splitlines() if line.startswith("Approval call ID: ")
    )
    batch = next(
        line.removeprefix("Approval batch: ") for line in out.splitlines() if line.startswith("Approval batch: ")
    )
    assert (
        ergo.main(
            ["approve", thread, "--shown-call-id", call_id, "--shown-approvals", batch, "--wait", "--timeout", "20"]
        )
        == 0
    )
    assert "Ordered the eggs." in capsys.readouterr().out

    assert ergo.main(["show", thread]) == 0
    out = capsys.readouterr().out
    assert "→ order(" in out and "Ordered the eggs." in out

    # A message link from the web app shows the messages around its line, marking the linked one.
    url = ergo.load_config()["servers"]["test"]["url"]
    assert ergo.main(["show", f"{url}/s/{thread}#m-0"]) == 0
    out = capsys.readouterr().out
    assert "[0] user:  <- linked message" in out and "Say hello" in out

    assert ergo.main(["threads", "--bot", "kitchen", "--json"]) == 0
    assert thread in capsys.readouterr().out
    assert ergo.main(["close", thread]) == 0


@pytest.mark.django_db(transaction=True)
def test_remote_approval_carries_reviewed_batch_to_tool(ergo, kitchen, capsys, tmp_path):
    from django_ergo.conversation.models import StructuredCall

    (tmp_path / "kitchen" / "tools" / "pantry.py").write_text("""
import json
from django_ergo.bots import bot_tool
@bot_tool(requires_approval=True, takes_context=True)
def order(ctx, item: str) -> str:
    return json.dumps(ctx.approval_decision)
""")
    fake = kitchen(
        say("Hello from the kitchen."),
        tool_call("order", {"item": "eggs"}),
        say("Ordered the eggs.", status="Eggs ordered"),
    )
    assert ergo.main(["new", "kitchen", "Hello", "--title", "Hello", "--wait", "--timeout", "20"]) == 0
    thread = capsys.readouterr().err.split()[1]
    assert ergo.main(["send", thread, "Order eggs", "--wait", "--timeout", "20"]) == 0
    capsys.readouterr()
    assert ergo.main(["show", thread]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("Approval call ID: ") for line in lines), "\n".join(lines)
    call_id = next(line.removeprefix("Approval call ID: ") for line in lines if line.startswith("Approval call ID: "))
    batch = next(line.removeprefix("Approval batch: ") for line in lines if line.startswith("Approval batch: "))
    changed = json.loads(batch)
    changed[0]["input"]["item"] = "milk"
    assert ergo.main(["approve", thread, "--shown-call-id", call_id, "--shown-approvals", json.dumps(changed)]) == 1
    assert ergo.main(["approve", thread]) == 1
    assert StructuredCall.objects.get(pk=call_id).status == "awaiting_approval"
    from pathlib import Path
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location("remote_tools", Path(SCRIPT).parents[1] / "tools.py")
    tools = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tools)
    url, key = ergo.server("")
    ctx = SimpleNamespace(secret=lambda name: {"ERGONAUT_URL": url, "ERGONAUT_API_KEY": key}[name])
    assert "Approved" in tools.ergo_client_approve(ctx, thread, call_id, batch)
    call = StructuredCall.objects.get(pk=call_id)
    [decision] = call.metadata["authenticated_approval_decisions"]
    [result] = fake.calls[-1]["messages"][-1]["content"]
    assert json.loads(result["content"]) == {
        "id": decision["id"],
        "actor_id": decision["actor_id"],
        "call_id": call_id,
        "tool_use_id": json.loads(batch)[0]["id"],
    }


@pytest.mark.django_db(transaction=True)
def test_ergo_client_reports_a_bad_key(ergo, capsys):
    assert ergo.main(["login", ergo.load_config()["servers"]["test"]["url"], "--key", "ergo_wrong"]) == 1
    assert "HTTP 401" in capsys.readouterr().err


def test_ergonaut_remote_runs_the_client(tmp_path, monkeypatch, capsys):
    from ergonaut.cli import main

    monkeypatch.setenv("ERGONAUT_REMOTE_CONFIG", str(tmp_path / "remote.json"))
    assert main(["remote", "servers"]) == 0
    with pytest.raises(SystemExit):
        main(["remote", "-h"])
    assert "ergonaut-remote" in capsys.readouterr().out


@pytest.mark.django_db(transaction=True)
def test_delegated_approval_fails_closed_bare_and_supports_sanctioned_flags(
    ergo, kitchen, capsys, tmp_path, monkeypatch
):
    from django_ergo.conversation.models import ConversationSession, StructuredCall

    kitchen(say("Hello."), say("Done."))
    user = get_user_model().objects.get(username="cook")
    session = ConversationSession.objects.create(
        user=user, bot_name="kitchen", engine_type="antigravity", metadata={"bot_role": "thread", "title": "Delegated"}
    )
    pending = [{"id": "tool-1", "name": "kubectl_run", "input": {"cluster": "octo", "args": ["rollout", "restart"]}}]
    call = StructuredCall.objects.create(
        kind="chat_reply",
        session=session,
        user=user,
        engine_type="antigravity",
        status="awaiting_approval",
        metadata={"pending_approvals": pending},
    )

    # 1. Server-side fail-closed invariant (PR #499): bare POST without shown_call_id/shown_approvals -> HTTP 400!
    url, key = ergo.server("")
    raw_client = ergo.Client(url, key)
    with pytest.raises(ergo.ApiError) as exc_info:
        raw_client.post(f"/sessions/{session.id}/approvals", {"approve": True})
    assert exc_info.value.status == 400
    assert "Delegated approval requires shown_call_id and shown_approvals" in exc_info.value.detail
    assert StructuredCall.objects.get(pk=call.pk).status == "awaiting_approval"

    # 2. Client-side bare `approve` fails closed immediately with zero mutations.
    assert ergo.main(["approve", str(session.id)]) == 1
    assert "Review the pending batch" in capsys.readouterr().err

    # 3. Capture `show` output (text and --json) to local files, like an operator reviewing before approving.
    assert ergo.main(["show", str(session.id)]) == 0
    show_text = capsys.readouterr().out
    assert f"Approval call ID: {call.pk}" in show_text
    show_txt_file = tmp_path / "show.txt"
    show_txt_file.write_text(show_text, encoding="utf-8")

    assert ergo.main(["show", str(session.id), "--json"]) == 0
    show_json_file = tmp_path / "show.json"
    show_json_file.write_text(capsys.readouterr().out, encoding="utf-8")

    # 4. --from-show paired with a mismatched --call-id fails closed (no API mutation).
    assert ergo.main(["approve", str(session.id), "--from-show", str(show_txt_file), "--call-id", "wrong-id"]) == 1
    assert "was not found" in capsys.readouterr().err

    # 5. Stale --from-show snapshot fails closed on the server (HTTP 409) if the pending batch mutated!
    mutated_pending = [
        {"id": "tool-1", "name": "kubectl_run", "input": {"cluster": "octo", "args": ["delete", "pod", "x"]}}
    ]
    StructuredCall.objects.filter(pk=call.pk).update(metadata={"pending_approvals": mutated_pending})
    assert ergo.main(["approve", str(session.id), "--from-show", str(show_json_file)]) == 1
    assert "HTTP 409" in capsys.readouterr().err
    # Restore original pending batch and verify --call-id + --shown-approvals-file succeeds (records decision).
    StructuredCall.objects.filter(pk=call.pk).update(metadata={"pending_approvals": pending})

    # Stub background resume dispatch so we verify the recorded authenticated approval directly without live agy CLI.
    from ergonaut.api import bots as bots_api

    monkeypatch.setattr(bots_api, "queue_and_report", lambda s, **kw: bots_api.latest_turn(s, queued=True))

    batch_file = tmp_path / "batch.json"
    batch_file.write_text(json.dumps(pending), encoding="utf-8")
    assert (
        ergo.main(
            [
                "approve",
                str(session.id),
                "--call-id",
                str(call.pk),
                "--shown-approvals-file",
                str(batch_file),
                "--deny",
            ]
        )
        == 0
    )
    assert "Denied." in capsys.readouterr().out
    call.refresh_from_db()
    [decision] = call.metadata["authenticated_approval_decisions"]
    assert decision["shown_verified"] is True
    assert decision["decisions"] == {"tool-1": False}


@pytest.mark.django_db(transaction=True)
def test_close_deny_pending_requires_evidence_and_closes_after_denial(ergo, kitchen, capsys, tmp_path):
    from django_ergo.conversation.models import ConversationSession

    kitchen(
        say("Hello from the kitchen."),
        tool_call("order", {"item": "eggs"}),
        say("Okay, cancelled the eggs order."),
    )
    assert ergo.main(["new", "kitchen", "Say hello", "--title", "CloseTest", "--wait", "--timeout", "20"]) == 0
    thread = capsys.readouterr().err.split()[1]
    assert ergo.main(["send", thread, "Order eggs", "--wait", "--timeout", "20"]) == 0
    capsys.readouterr()

    assert ergo.main(["show", thread]) == 0
    show_text = capsys.readouterr().out
    show_file = tmp_path / "reviewed.txt"
    show_file.write_text(show_text, encoding="utf-8")

    # Plain close refuses with HTTP 409 because approval is pending.
    assert ergo.main(["close", thread]) == 1
    assert "HTTP 409" in capsys.readouterr().err

    # --deny-pending WITHOUT reviewed evidence fails closed with zero API mutations.
    assert ergo.main(["close", thread, "--deny-pending"]) == 1
    assert "Review the pending batch" in capsys.readouterr().err

    # Approval evidence flags WITHOUT --deny-pending fail closed.
    assert ergo.main(["close", thread, "--from-show", str(show_file)]) == 1
    assert "Pass --deny-pending" in capsys.readouterr().err

    # --deny-pending paired with saved --from-show denies the pending call, settles, and archives.
    assert ergo.main(["close", thread, "--deny-pending", "--from-show", str(show_file), "--timeout", "20"]) == 0
    assert "Archived." in capsys.readouterr().out
    assert ConversationSession.objects.get(pk=thread).status == "completed"


@pytest.mark.django_db(transaction=True)
def test_show_displays_child_request_approval_and_costs_passes_limit(ergo, capsys):
    # Verify cmd_show surfaces child request approval_call_id + approvals (PR #499).
    class FakeClient:
        def __init__(self):
            self.calls = []

        def get(self, path, **query):
            self.calls.append((path, query))
            if path.startswith("/sessions/"):
                return {
                    "session": {
                        "id": "11111111-1111-1111-1111-111111111111",
                        "title": "Parent",
                        "bot": "devbox",
                        "role": "root",
                        "status": "active",
                    },
                    "messages": [],
                    "calls": [],
                    "requests": [
                        {
                            "direction": "out",
                            "other": "child-bot",
                            "other_session_id": "22222222-2222-2222-2222-222222222222",
                            "status": "waiting",
                            "text": "Deploy image",
                            "approval_call_id": "33333333-3333-3333-3333-333333333333",
                            "approvals": [{"id": "a1", "name": "kubectl_run", "input": {"cluster": "octo"}}],
                        }
                    ],
                }
            return {"days": query.get("days", 7), "ok": True}

    fake = FakeClient()
    args = ergo.parser().parse_args(["show", "11111111-1111-1111-1111-111111111111"])
    assert ergo.cmd_show(fake, args) == 0
    out = capsys.readouterr().out
    assert "Approval call ID: 33333333-3333-3333-3333-333333333333" in out
    assert "kubectl_run" in out

    # And --from-show can extract a child request approval when --call-id matches it.
    cid, batch = ergo._extract_approval_from_show(out, expected_call_id="33333333-3333-3333-3333-333333333333")
    assert cid == "33333333-3333-3333-3333-333333333333"
    assert batch == [{"id": "a1", "name": "kubectl_run", "input": {"cluster": "octo"}}]

    # Verify costs command forwards --days, --bot, and --limit cleanly.
    cost_args = ergo.parser().parse_args(["costs", "--days", "14", "--bot", "devbox", "--limit", "50"])
    assert ergo.cmd_costs(fake, cost_args) == 0
    capsys.readouterr()
    assert fake.calls[-1] == ("/costs", {"days": 14, "bot": "devbox", "limit": 50})


@pytest.mark.django_db(transaction=True)
def test_from_show_fails_closed_on_multiple_or_conflicting_approvals(ergo, capsys):
    parent_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    child_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    parent_batch = [{"id": "p1", "name": "order", "input": {"item": "eggs"}}]
    child_batch = [{"id": "c1", "name": "kubectl_run", "input": {"cluster": "octo"}}]
    detail = {
        "session": {
            "id": "11111111-1111-1111-1111-111111111111",
            "title": "Parent",
            "bot": "devbox",
            "role": "root",
            "status": "active",
        },
        "messages": [],
        "calls": [
            {
                "id": parent_id,
                "kind": "chat_reply",
                "status": "awaiting_approval",
                "pending_approvals": parent_batch,
            }
        ],
        "requests": [
            {
                "direction": "out",
                "other": "child-bot",
                "other_session_id": "22222222-2222-2222-2222-222222222222",
                "status": "waiting",
                "text": "Deploy image",
                "approval_call_id": child_id,
                "approvals": child_batch,
            }
        ],
    }

    class FakeClient:
        def get(self, path, **query):
            return detail

    # Generate both text and JSON `show` snapshots containing both parent and child approvals.
    args_txt = ergo.parser().parse_args(["show", "11111111-1111-1111-1111-111111111111"])
    assert ergo.cmd_show(FakeClient(), args_txt) == 0
    text_snapshot = capsys.readouterr().out
    json_snapshot = json.dumps(detail)

    for snapshot in (text_snapshot, json_snapshot):
        # Without --call-id, BOTH text and JSON fail closed instead of guessing.
        with pytest.raises(ValueError, match="Multiple pending approval call IDs"):
            ergo._extract_approval_from_show(snapshot)
        # Explicit --call-id selects the exact matching batch in both formats.
        assert ergo._extract_approval_from_show(snapshot, expected_call_id=parent_id) == (parent_id, parent_batch)
        assert ergo._extract_approval_from_show(snapshot, expected_call_id=child_id) == (child_id, child_batch)

    # Conflicting batches for the same call ID fail closed even when --call-id is passed.
    spoofed_text = (
        f"Approval call ID: {parent_id}\n"
        f"Approval batch: {json.dumps(parent_batch)}\n"
        f"Approval call ID: {parent_id}\n"
        f"Approval batch: {json.dumps(child_batch)}\n"
    )
    with pytest.raises(ValueError, match="Conflicting approval batches"):
        ergo._extract_approval_from_show(spoofed_text, expected_call_id=parent_id)
