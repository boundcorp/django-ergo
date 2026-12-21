"""Hindsight is an optional, best-effort companion to the deterministic KB."""

from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from django.test import override_settings

from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.tool_dispatch import ToolError
from django_ergo.plugins import hindsight_memory as memory


def plugin(config=None):
    bot = SimpleNamespace(name="helper")
    instance = memory.HindsightMemoryPlugin(bot, config or {})
    instance.on_load()
    return instance


def session():
    return SimpleNamespace(id="chat-1", user_id="alice", parent_id="root")


@override_settings(
    HINDSIGHT_URL="http://hindsight.test:8888", HINDSIGHT_API_KEY="test-key"
)
def test_retain_enqueued_without_http_on_turn(monkeypatch):
    queued = []
    monkeypatch.setattr(
        memory._pool, "submit", lambda fn, *args: queued.append((fn, args))
    )
    p = plugin()
    call = SimpleNamespace(pk="turn-1", metadata={}, error="")
    result = SimpleNamespace(
        text="I will do that.", error="", needs_approval=False, call=call
    )
    import asyncio

    asyncio.run(p.after_turn(session(), "Please remember tea.", result))
    assert len(queued) == 1
    fn, (bank, item) = queued[0]
    assert fn is memory._enqueue
    assert bank == "ergonaut"
    assert item["content"] == "User: Please remember tea.\nAssistant: I will do that."
    assert item["document_id"] == "ergonaut-turn-turn-1"
    assert set(item["tags"]) == {
        "bot:helper",
        "chat:chat-1",
        "user:alice",
        "thread:chat-1",
        "source:chat",
    }
    assert item["metadata"] == {
        "bot": "helper",
        "chat": "chat-1",
        "user": "alice",
        "thread": "chat-1",
        "source": "chat",
    }
    assert "helper" in item["context"]
    assert "authoritative" in item["context"]
    assert item["timestamp"]


@override_settings(
    HINDSIGHT_URL="http://hindsight.test:8888", HINDSIGHT_API_KEY="test-key"
)
def test_retain_http_payload(monkeypatch):
    response = Mock()
    response.json.return_value = {"success": True}
    post = Mock(return_value=response)
    monkeypatch.setattr(httpx, "post", post)
    memory.retain_item("ergonaut", {"content": "Tea", "tags": ["user:alice"]})
    assert (
        post.call_args.args[0]
        == "http://hindsight.test:8888/v1/default/banks/ergonaut/memories"
    )
    assert post.call_args.kwargs["json"] == {
        "items": [{"content": "Tea", "tags": ["user:alice"]}],
        "async": True,
    }
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer test-key"}


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_automated_turn_not_retained(monkeypatch):
    queued = []
    monkeypatch.setattr(memory._pool, "submit", lambda *args: queued.append(args))
    p = plugin()
    call = SimpleNamespace(
        pk="turn-1", metadata={"message_author": {"kind": "system"}}, error=""
    )
    result = SimpleNamespace(text="Done", error="", needs_approval=False, call=call)
    import asyncio

    asyncio.run(p.after_turn(session(), "Scheduled wake", result))
    assert queued == []


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888", HINDSIGHT_API_KEY="")
def test_prefetch_timeout_swallowed(monkeypatch):
    monkeypatch.setattr(httpx, "post", Mock(side_effect=httpx.TimeoutException("slow")))
    p = plugin({"prefetch": "every_turn", "timeout_seconds": 0.2})
    ctx = ToolContext(bot=p.bot, session=session())
    [source] = p.always_context_sources(ctx, "tea")
    assert source.render(1000) is None
    assert httpx.post.call_args.kwargs["timeout"] == 0.2


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888", HINDSIGHT_API_KEY="")
def test_tool_bank_cannot_be_overridden(monkeypatch):
    response = Mock()
    response.json.return_value = {"results": [{"text": "Alice likes tea"}]}
    monkeypatch.setattr(httpx, "post", Mock(return_value=response))
    p = plugin()
    toolkit = p.make_toolkit(ToolContext(bot=p.bot, session=session()))
    assert "Alice likes tea" in toolkit.execute_tool("memory_recall", {"query": "tea"})
    assert "/ergonaut/memories/recall" in httpx.post.call_args.args[0]
    with pytest.raises(ToolError, match="unknown argument"):
        toolkit.execute_tool("memory_recall", {"query": "tea", "bank": "other"})


@override_settings(HINDSIGHT_URL="", HINDSIGHT_API_KEY="")
def test_unconfigured_plugin_disabled(caplog):
    p = plugin()
    assert not p.enabled
    assert p.toolkits(ToolContext(bot=p.bot, session=session())) == []
    assert (
        p.always_context_sources(ToolContext(bot=p.bot, session=session()), "tea") == []
    )
    assert "HINDSIGHT_URL is unset" in caplog.text


# -- hygiene -------------------------------------------------------------------

import asyncio  # noqa: E402

from django_ergo import signals  # noqa: E402


def recall_response(*texts):
    response = Mock()
    response.json.return_value = {
        "results": [{"id": f"id-{i}", "text": t} for i, t in enumerate(texts)]
    }
    return response


def rendered(p, message="tea", turn=None):
    ctx = ToolContext(bot=p.bot, session=session(), turn=turn or {})
    sources = p.always_context_sources(ctx, message)
    return [s.render(1000) for s in sources]


def turn_result(text="Done.", metadata=None, **call_fields):
    call = SimpleNamespace(pk="t1", metadata=metadata or {}, error="", **call_fields)
    return SimpleNamespace(text=text, error="", needs_approval=False, call=call)


@pytest.fixture
def events():
    seen = []

    def receiver(sender, **kwargs):
        seen.append(kwargs)

    signals.memory_event.connect(receiver, weak=False)
    yield seen
    signals.memory_event.disconnect(receiver)


@pytest.mark.parametrize(
    "turn",
    [
        {"message_author": {"kind": "system"}},
        {"message_author": {"kind": "bot"}},
        {"message_provenance": {"kind": "message"}},
        {"recurring_wake": "w1"},
        {"periodic_checkins": True},
        {"message_author": {"kind": "telegram_user", "ref": "9"}},
    ],
)
@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_prefetch_skipped_on_machine_turns(monkeypatch, events, turn):
    post = Mock(return_value=recall_response("a fact"))
    monkeypatch.setattr(httpx, "post", post)
    assert (
        plugin().always_context_sources(
            ToolContext(
                bot=SimpleNamespace(name="helper"), session=session(), turn=turn
            ),
            "Worker finished",
        )
        == []
    )
    post.assert_not_called()
    assert events[-1]["outcome"] == "skipped"
    assert events[-1]["event"] == "prefetch"


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_prefetch_runs_for_human_and_mapped_telegram_turns(monkeypatch):
    monkeypatch.setattr(
        httpx, "post", Mock(return_value=recall_response("Alice likes tea"))
    )
    p = plugin({"telegram_users": [9]})
    for turn in (
        {},
        {"message_author": {"kind": "django_user", "ref": "1"}},
        {"message_author": {"kind": "telegram_user", "ref": "9"}},
    ):
        [section] = rendered(p, turn=turn)
        assert "Alice likes tea" in section.body


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_toolcontext_turn_reaches_plugin_from_runtime():
    assert ToolContext().turn == {}


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_recall_payload_hygiene_and_bot_first_scope(monkeypatch):
    calls = []

    def post(url, json, headers, timeout):
        calls.append(json)
        if "tag_groups" in json:
            return recall_response("bot fact one", "bot fact two", "bot fact three")
        return recall_response("bot fact one", "shared fact about quota")

    monkeypatch.setattr(httpx, "post", post)
    p = plugin({"min_score": 0.4, "top_k": 5})
    [section] = rendered(p)
    bot_call = next(c for c in calls if "tag_groups" in c)
    shared_call = next(c for c in calls if "tags" in c)
    assert bot_call["prefer_observations"] is True
    assert bot_call["query_timestamp"]
    assert bot_call["min_scores"] == {"reranker": 0.4}
    leaves = bot_call["tag_groups"][0]["and"]
    assert [leaf["tags"] for leaf in leaves] == [["bot:helper"], ["user:alice"]]
    assert shared_call["tags"] == ["user:alice"]
    assert shared_call["min_scores"]["reranker"] == 0.8
    lines = section.body.splitlines()
    # duplicate "bot fact one" from the shared pass is dropped
    assert lines == [
        "- bot fact one",
        "- bot fact two",
        "- bot fact three",
        "- shared fact about quota",
    ]
    facts = section.details["hindsight"]["facts"]
    assert [f["scope"] for f in facts] == ["bot", "bot", "bot", "shared"]
    assert section.details["hindsight"]["ids"] == ["id-0", "id-1", "id-2", "id-1"]


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_bot_pass_limited_to_top_k_minus_two(monkeypatch):
    def post(url, json, headers, timeout):
        if "tag_groups" in json:
            return recall_response(*[f"alpha {i} unique{i}" for i in range(9)])
        return recall_response("shared zebra")

    monkeypatch.setattr(httpx, "post", post)
    [section] = rendered(plugin({"top_k": 5}))
    assert len(section.body.splitlines()) == 4  # 3 bot slots + 1 shared


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_user_scope_makes_one_user_wide_request(monkeypatch):
    post = Mock(return_value=recall_response("a fact"))
    monkeypatch.setattr(httpx, "post", post)
    rendered(plugin({"scope": "user", "min_score": 0.3}))
    assert post.call_count == 1
    payload = post.call_args.kwargs["json"]
    assert payload["tags"] == ["user:alice"]
    assert "tag_groups" not in payload
    assert payload["min_scores"] == {"reranker": 0.3}


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_nothing_above_floor_gives_empty_block(monkeypatch, events):
    monkeypatch.setattr(httpx, "post", Mock(return_value=recall_response()))
    assert rendered(plugin()) == [None]
    assert events[-1]["outcome"] == "empty"
    assert events[-1]["count"] == 0


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_prefetch_outcomes_recorded(monkeypatch, events):
    monkeypatch.setattr(httpx, "post", Mock(return_value=recall_response("a fact")))
    rendered(plugin())
    assert (events[-1]["event"], events[-1]["outcome"], events[-1]["count"]) == (
        "prefetch",
        "ok",
        1,
    )
    assert events[-1]["duration"] >= 0
    monkeypatch.setattr(httpx, "post", Mock(side_effect=httpx.TimeoutException("x")))
    assert rendered(plugin({"timeout_seconds": 0.2})) == [None]
    assert events[-1]["outcome"] == "error"


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_prefetch_timeout_outcome(monkeypatch, events):
    import time

    monkeypatch.setattr(
        httpx, "post", lambda *a, **k: time.sleep(1) or recall_response("x")
    )
    assert rendered(plugin({"timeout_seconds": 0.2})) == [None]
    assert events[-1]["outcome"] == "timeout"


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_mental_models_block_and_cache(monkeypatch):
    memory._models_cache.clear()
    gets = []

    def get(url, headers, timeout):
        gets.append(url)
        response = Mock()
        response.json.return_value = {
            "name": "App A",
            "content": "Release 1.4 is in review.",
        }
        return response

    monkeypatch.setattr(httpx, "get", get)
    monkeypatch.setattr(
        httpx,
        "post",
        Mock(return_value=recall_response(*[f"fact {n} z{n}" for n in range(6)])),
    )
    p = plugin({"mental_models": ["mm-1"], "top_k": 5})
    [section] = rendered(p)
    assert section.body.startswith("### App A\nRelease 1.4 is in review.")
    assert section.body.count("\n- ") <= 3
    assert section.details["hindsight"]["mental_models"] == ["mm-1"]
    rendered(p)
    assert len(gets) == 1  # cached
    assert gets[0].endswith("/ergonaut/mental-models/mm-1")


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_mental_models_off_by_default_and_never_block(monkeypatch):
    import time

    memory._models_cache.clear()
    monkeypatch.setattr(httpx, "get", lambda *a, **k: time.sleep(1))
    monkeypatch.setattr(httpx, "post", Mock(return_value=recall_response("a fact")))
    assert plugin().mental_models == []
    started = time.monotonic()
    [section] = rendered(plugin({"mental_models": ["mm-1"], "timeout_seconds": 0.3}))
    assert time.monotonic() - started < 0.9
    assert "a fact" in section.body and "###" not in section.body


# -- retain filter -------------------------------------------------------------


def retained(monkeypatch):
    queued = []
    monkeypatch.setattr(memory._pool, "submit", lambda fn, *a: queued.append(a))
    return queued


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_suggestions_and_status_stripped_from_retained_text(monkeypatch, events):
    queued = retained(monkeypatch)
    reply = (
        "We settled on the native CLI for workers.\n"
        "Status: waiting on CI\n"
        "\n"
        "Want me to open the PR?\n"
        "\n"
        "Suggested replies:\n- Yes\n- No\n"
    )
    asyncio.run(plugin().after_turn(session(), "use native CLIs", turn_result(reply)))
    [(bank, item)] = queued
    assert (
        item["content"]
        == "User: use native CLIs\nAssistant: We settled on the native CLI for workers."
    )
    assert events[-1]["outcome"] == "queued"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Done.\nWhich do you prefer?\n- A\n- B\n- C", "Done."),
        ("Shipped it.\nNext check-in: 03:28 UTC", "Shipped it."),
        ("Merged #12.\nShall I deploy?", "Merged #12."),
        ("Steps:\n- one\n- two", "Steps:\n- one\n- two"),
        ("Plain answer.", "Plain answer."),
    ],
)
def test_clean_assistant_text(text, expected):
    assert memory.clean_assistant_text(text) == expected


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_config_only_turn_skipped_unless_decision(monkeypatch, events):
    queued = retained(monkeypatch)
    monkeypatch.setattr(
        memory.HindsightMemoryPlugin,
        "_tool_names",
        staticmethod(lambda s, c: ["ergo_self_read", "ergo_skill_load"]),
    )
    p = plugin()
    asyncio.run(p.after_turn(session(), "what are your rules?", turn_result()))
    assert queued == []
    assert (events[-1]["outcome"], events[-1]["reason"]) == ("skipped", "config_only")
    asyncio.run(
        p.after_turn(session(), "from now on use codex for reviews", turn_result())
    )
    assert len(queued) == 1


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_mixed_tool_turn_retained(monkeypatch):
    queued = retained(monkeypatch)
    monkeypatch.setattr(
        memory.HindsightMemoryPlugin,
        "_tool_names",
        staticmethod(lambda s, c: ["ergo_self_read", "send_reply"]),
    )
    asyncio.run(plugin().after_turn(session(), "what happened?", turn_result()))
    assert len(queued) == 1


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_telegram_author_retained_only_when_mapped(monkeypatch, events):
    queued = retained(monkeypatch)
    meta = {"message_author": {"kind": "telegram_user", "ref": "9"}}
    asyncio.run(
        plugin().after_turn(session(), "dinner is at six", turn_result(metadata=meta))
    )
    assert queued == []
    assert events[-1]["reason"] == "telegram_unmapped"
    asyncio.run(
        plugin({"telegram_users": ["9"]}).after_turn(
            session(), "dinner is at six", turn_result(metadata=meta)
        )
    )
    assert len(queued) == 1


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_machine_turn_retain_skip_recorded(monkeypatch, events):
    retained(monkeypatch)
    meta = {"message_provenance": {"kind": "message"}}
    asyncio.run(plugin().after_turn(session(), "hi", turn_result(metadata=meta)))
    assert (events[-1]["event"], events[-1]["outcome"], events[-1]["reason"]) == (
        "retain",
        "skipped",
        "provenance",
    )


def test_invalid_hygiene_config_rejected():
    with override_settings(HINDSIGHT_URL="http://x"):
        with pytest.raises(ValueError, match="scope"):
            plugin({"scope": "everything"})
        with pytest.raises(ValueError, match="min_score"):
            plugin({"min_score": 2})


@pytest.mark.django_db(transaction=True)
async def test_turn_metadata_reaches_plugin_and_injection_is_persisted(
    tmp_path, monkeypatch, settings
):
    settings.HINDSIGHT_URL = "http://hindsight.test:8888"
    from django.contrib.auth import get_user_model

    from tests.test_bots import make_bot
    from tests.test_bots import say

    post = Mock(
        side_effect=lambda *a, **k: recall_response("Alice prefers native CLIs")
    )
    monkeypatch.setattr(httpx, "post", post)
    user = await get_user_model().objects.acreate(username="cook")
    bot, engine = make_bot(
        tmp_path,
        say("Noted."),
        say("Worker done."),
        yaml_text="name: helper\nplugins: [{name: hindsight_memory}]\n",
        tools="",
    )
    root = await bot.root_session(user)

    human = await bot.ask(root, "which CLI for workers?")
    seen = post.call_count
    assert seen >= 1
    assert "Alice prefers native CLIs" in str(engine._client.calls[0]["messages"])
    sections = human.call.metadata["context"]["sections"]
    [memory_section] = [s for s in sections if s["title"] == memory.TITLE]
    assert memory_section["details"]["hindsight"]["facts"][0]["text"] == (
        "Alice prefers native CLIs"
    )

    machine = await bot.ask(
        root, "Worker finished", author={"kind": "system", "ref": "w1"}
    )
    assert post.call_count == seen  # no recall for a machine turn
    assert memory.TITLE not in str(machine.call.metadata["context"]["sections"])


# -- relevance-preserving budget truncation ------------------------------------


def _mock_models_get(models_by_id: dict[str, dict]):
    def get(url, headers, timeout):
        model_id = url.rsplit("/", 1)[-1]
        response = Mock()
        response.json.return_value = models_by_id[model_id]
        return response

    return get


def _storytime_fixture():
    """Sanitized Storytime fixture matching observed production char sizes."""
    bot_model_lines = [
        f"- Decision {i}: keep episode packet workflow deterministic and under budget."
        for i in range(24)
    ]
    app_model_lines = [
        f"- Series note {i}: creative direction, pacing constraint, and render rule for pilot arc {i}."
        for i in range(72)
    ]
    models_by_id = {
        "bot-storytime": {
            "name": "storytime bot: intent and decisions",
            "content": "\n".join(bot_model_lines),  # ~1,800 chars
        },
        "app-storytime": {
            "name": "storytime: creative and production decisions",
            "content": "\n".join(app_model_lines),  # ~6,500 chars
        },
    }
    facts = [
        "Relaxed in-scene text rule (2026-12-05): signs and documents allowed when story needs them.",
        "Never submit a shot correction with a swapped first frame on renderer (2026-12-05, incident).",
        "Series letters reassigned to E, F, G after dropping the shelved pilot (2026-12-05).",
    ]
    return models_by_id, facts


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_storytime_oversized_models_preserve_recalled_facts_within_fixed_budget(
    monkeypatch,
):
    from django_ergo.conversation.context import estimate_tokens

    memory._models_cache.clear()
    models_by_id, facts = _storytime_fixture()
    monkeypatch.setattr(httpx, "get", _mock_models_get(models_by_id))
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, headers, timeout: (
            recall_response(facts[0])
            if "tag_groups" in json
            else recall_response(*facts[1:])
        ),
    )

    budget = 493  # exact observed Storytime MemorySource share (1,972 chars)
    p = plugin({"mental_models": ["bot-storytime", "app-storytime"], "top_k": 5})
    ctx = ToolContext(bot=p.bot, session=session(), turn={})
    [source] = p.always_context_sources(ctx, "Update shot rules for series E")

    # Baseline proof: naive concatenation + char-slice drops 100% of recalled facts.
    raw = p.prefetch_block(session(), "Update shot rules for series E", p.bot.name)
    naive = raw["text"][: max(budget * 4 - 12, 0)].rstrip() + " [truncated]"
    assert all(f not in naive for f in facts)

    # Fixed behavior: all 3 recalled facts survive AND both models are represented
    # strictly within the same 493-token budget.
    section = source.render(budget)
    assert section is not None
    assert section.tokens <= budget
    assert estimate_tokens(section.body) <= budget
    assert section.complete is True
    for fact in facts:
        assert fact in section.body
    assert "### storytime bot: intent and decisions\n" in section.body
    assert "### storytime: creative and production decisions\n" in section.body

    hs = section.details["hindsight"]
    assert hs["ids"] == ["id-0", "id-0", "id-1"]
    assert [f["text"] for f in hs["facts"]] == facts
    assert hs["recalled_count"] == 3
    assert hs["dropped_fact_ids"] == []
    assert hs["mental_models"] == ["bot-storytime", "app-storytime"]
    assert hs["truncated_models"] == ["bot-storytime", "app-storytime"]
    assert hs["omitted_models"] == []
    assert hs["truncated"] is True


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_multi_model_waterfill_and_deterministic_order_across_cache_state(monkeypatch):
    from django_ergo.conversation.context import estimate_tokens

    memory._models_cache.clear()
    models_by_id = {
        "m-short": {"name": "Short Model", "content": "- Compact standing rule."},
        "m-huge": {
            "name": "Huge Model",
            "content": "\n".join(
                f"- Entry {i}: detailed archived project summary line number {i}."
                for i in range(60)
            ),
        },
    }
    monkeypatch.setattr(httpx, "get", _mock_models_get(models_by_id))
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, headers, timeout: (
            recall_response("Primary decision fact with citation (PR #432).")
            if "tag_groups" in json
            else recall_response()
        ),
    )

    # Pre-warm ONLY the second model in cache to verify configured order is preserved.
    p = plugin({"mental_models": ["m-short", "m-huge"], "top_k": 5})
    p._fetch_model("m-huge", timeout=1.0)

    ctx = ToolContext(bot=p.bot, session=session(), turn={})
    [source] = p.always_context_sources(ctx, "what is the rule?")
    section = source.render(300)
    assert section is not None
    assert section.tokens <= 300
    assert estimate_tokens(section.body) <= 300
    # Short model appears BEFORE huge model and stays completely uncut.
    assert section.body.index("### Short Model") < section.body.index("### Huge Model")
    assert "- Compact standing rule." in section.body
    assert "Primary decision fact with citation (PR #432)." in section.body
    hs = section.details["hindsight"]
    assert hs["mental_models"] == ["m-short", "m-huge"]
    assert hs["truncated_models"] == ["m-huge"]
    assert hs["dropped_fact_ids"] == []


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_relevance_order_drops_lowest_ranked_facts_and_updates_metadata(monkeypatch):
    from django_ergo.conversation.context import estimate_tokens

    facts = [
        f"Rank {i} distinct topic{i}: " + ("important context " * 10) for i in range(5)
    ]
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, headers, timeout: (
            recall_response(*facts[:3])
            if "tag_groups" in json
            else recall_response(*facts[3:])
        ),
    )
    p = plugin({"top_k": 5})
    ctx = ToolContext(bot=p.bot, session=session(), turn={})
    [source] = p.always_context_sources(ctx, "topic query")

    # Tight budget fits the highest-ranked facts and drops the lowest-ranked tail.
    section = source.render(120)
    assert section is not None
    assert section.tokens <= 120
    assert estimate_tokens(section.body) <= 120
    assert section.complete is True
    assert "Rank 0 distinct topic0" in section.body
    assert "Rank 1 distinct topic1" in section.body
    assert "Rank 4 distinct topic4" not in section.body
    hs = section.details["hindsight"]
    assert hs["truncated"] is True
    assert hs["recalled_count"] == 5
    assert len(hs["ids"]) == len(hs["facts"])
    assert len(hs["ids"]) + len(hs["dropped_fact_ids"]) == 5
    assert hs["dropped_fact_ids"]  # lower-ranked facts explicitly recorded as dropped
    assert hs["ids"][0] == "id-0"


def test_oversize_first_fact_preserves_subsequent_facts_and_model():
    from django_ergo.conversation.context import estimate_tokens

    oversize = "Primary high-relevance finding: " + ("alpha beta gamma " * 120)
    assert len(oversize) > 2000
    models = [
        {"id": "m1", "name": "Working Model", "content": "- Key model bullet.\n" * 30}
    ]
    hits = [
        {"id": "f-huge", "scope": "bot", "text": oversize},
        {"id": "f-small-1", "scope": "shared", "text": "Secondary smaller fact."},
        {"id": "f-small-2", "scope": "shared", "text": "Third concise decision."},
    ]
    for budget in (200, 300, 493):
        body, meta, complete = memory.render_memory_block(
            models, hits, budget_tokens=budget
        )
        assert body
        assert estimate_tokens(body) <= budget
        assert complete is False
        assert "### Working Model\n" in body
        assert "Primary high-relevance finding:" in body
        assert "Secondary smaller fact." in body
        assert "Third concise decision." in body
        assert meta["ids"] == ["f-huge", "f-small-1", "f-small-2"]
        assert meta["dropped_fact_ids"] == []
        assert meta["mental_models"] == ["m1"]
        # Provenance records the actually injected truncated snippet (capped at 500 chars).
        assert meta["facts"][0]["truncated"] is True
        assert f"- {meta['facts'][0]['text']}" in body
        huge_line = next(
            line
            for line in body.splitlines()
            if line.startswith("- Primary high-relevance finding:")
        )
        assert huge_line.endswith(memory.TRUNCATED_SUFFIX)
        if len(huge_line) - 2 <= 500:
            assert meta["facts"][0]["text"] == huge_line[2:]
        assert meta["facts"][1]["text"] == "Secondary smaller fact."
        assert meta["facts"][2]["text"] == "Third concise decision."


def test_production_sized_long_facts_survive_via_waterfill():
    """Realistic 250-500 char production facts share budget without dropping the tail."""
    from django_ergo.conversation.context import estimate_tokens

    models = [
        {
            "id": "bot-devbox",
            "name": "devbox: development intent, priorities and open choices",
            "content": "- Standing rule line about workers and routing.\n" * 35,
        }
    ]
    hits = [
        {
            "id": "f1",
            "scope": "bot",
            "text": "FACT1: " + ("detail " * 43),
        },  # ~308 chars
        {
            "id": "f2",
            "scope": "bot",
            "text": "FACT2: " + ("policy " * 70),
        },  # ~497 chars
        {
            "id": "f3",
            "scope": "shared",
            "text": "FACT3: " + ("rule " * 48),
        },  # ~247 chars
    ]
    body, meta, complete = memory.render_memory_block(models, hits, budget_tokens=416)
    assert estimate_tokens(body) <= 416
    assert complete is False
    assert meta["ids"] == ["f1", "f2", "f3"]
    assert meta["dropped_fact_ids"] == []
    assert "FACT1:" in body
    assert "FACT2:" in body
    assert "FACT3:" in body
    assert "### devbox: development intent, priorities and open choices\n" in body


def test_long_model_heading_never_emits_header_only_stub_or_starves_later_model():
    from django_ergo.conversation.context import estimate_tokens

    long_heading = "X" * 120
    models = [
        {
            "id": "m-long",
            "name": long_heading,
            "content": "- Long heading content.\n" * 20,
        },
        {
            "id": "m-normal",
            "name": "Normal Model",
            "content": "- Useful bullet one.\n- Useful bullet two.\n" * 10,
        },
    ]
    hits = [{"id": "f1", "scope": "bot", "text": "Important recalled turn fact."}]

    # At budget=35 (140 chars < min_combined=162): prioritizes facts, emits no model stub.
    body35, meta35, _ = memory.render_memory_block(models, hits, budget_tokens=35)
    assert estimate_tokens(body35) <= 35
    assert "Important recalled turn fact." in body35
    assert "### " not in body35
    assert meta35["mental_models"] == []
    assert meta35["omitted_models"] == ["m-long", "m-normal"]

    # At budget=50 (200 chars): if m-long fits, it MUST include real content (never a
    # header-only stub).
    body50, meta50, _ = memory.render_memory_block(models, hits, budget_tokens=50)
    assert estimate_tokens(body50) <= 50
    assert "Important recalled turn fact." in body50
    assert f"### {long_heading}\n- Long heading" in body50
    assert meta50["mental_models"] == ["m-long"]

    # When m-long's heading + minimum snippet cannot fit models_budget (budget=45 -> 180 chars,
    # 131 chars left for models < 125 + 24), m-long is omitted cleanly and m-normal survives
    # with intact heading AND real content.
    body45, meta45, _ = memory.render_memory_block(models, hits, budget_tokens=45)
    assert estimate_tokens(body45) <= 45
    assert "Important recalled turn fact." in body45
    assert long_heading[:40] not in body45
    assert "### Normal Model\n- Useful bullet one." in body45
    assert meta45["mental_models"] == ["m-normal"]
    assert meta45["omitted_models"] == ["m-long"]


def test_tiny_budgets_never_emit_markerless_fragments():
    from django_ergo.conversation.context import estimate_tokens

    long_hits = [
        {
            "id": "f1",
            "scope": "bot",
            "text": "Relaxed in-scene text rule for storytime.",
        }
    ]
    for budget in (1, 2, 3):
        body, meta, complete = memory.render_memory_block(
            [], long_hits, budget_tokens=budget
        )
        assert estimate_tokens(body) <= budget
        assert body == ""
        assert meta["ids"] == []
        assert meta["dropped_fact_ids"] == ["f1"]
        assert complete is False

    # A short fact that genuinely fits verbatim in 3 tokens (12 chars) still renders.
    short_hits = [{"id": "f-ok", "scope": "bot", "text": "use agy"}]
    body_ok, meta_ok, complete_ok = memory.render_memory_block(
        [], short_hits, budget_tokens=3
    )
    assert body_ok == "- use agy"
    assert estimate_tokens(body_ok) <= 3
    assert meta_ok["ids"] == ["f-ok"]
    assert complete_ok is True


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_legacy_string_entry_in_models_cache_is_handled_safely(monkeypatch):
    import time

    memory._models_cache.clear()
    p = plugin({"mental_models": ["m-legacy"]})
    memory._models_cache[(p.bank, "m-legacy")] = (
        time.monotonic(),
        "### Legacy Model\n- Cached in old string format.",
    )
    monkeypatch.setattr(httpx, "post", lambda *a, **k: recall_response())
    ctx = ToolContext(bot=p.bot, session=session(), turn={})
    [source] = p.always_context_sources(ctx, "check legacy cache")
    section = source.render(200)
    assert section is not None
    assert "### Legacy Model\n- Cached in old string format." in section.body
    assert section.details["hindsight"]["mental_models"] == ["m-legacy"]


def test_tiny_budget_zero_budget_and_no_facts_edge_cases():
    from django_ergo.conversation.context import estimate_tokens

    models = [
        {"id": "m1", "name": "Model One", "content": "- Bullet one.\n" * 40},
        {"id": "m2", "name": "Model Two", "content": "- Bullet two.\n" * 40},
    ]
    hits = [
        {"id": "f1", "scope": "bot", "text": "Critical turn decision from yesterday."},
        {
            "id": "f2",
            "scope": "shared",
            "text": "Lower priority background detail that exceeds the tiny remaining budget.",
        },
    ]

    # Zero / negative budget renders nothing.
    body0, _, _ = memory.render_memory_block(models, hits, budget_tokens=0)
    assert body0 == ""

    # Tiny budget (25 tokens = 100 chars): prioritizes recalled fact over oversized models.
    body_tiny, meta_tiny, complete_tiny = memory.render_memory_block(
        models, hits, budget_tokens=25
    )
    assert body_tiny
    assert estimate_tokens(body_tiny) <= 25
    assert complete_tiny is False
    assert "Critical turn decision from yesterday." in body_tiny
    assert meta_tiny["ids"] == ["f1"]
    assert meta_tiny["omitted_models"] == ["m1", "m2"]
    assert meta_tiny["mental_models"] == []

    # Extreme tiny budget (3 tokens = 12 chars): never overflows or crashes.
    body_ext, _, _ = memory.render_memory_block(models, hits, budget_tokens=3)
    assert estimate_tokens(body_ext) <= 3

    # No facts: models get 100% of budget, no empty "Recalled facts:" header.
    body_nf, meta_nf, complete_nf = memory.render_memory_block(
        models, [], budget_tokens=200
    )
    assert body_nf
    assert estimate_tokens(body_nf) <= 200
    assert complete_nf is False
    assert "Recalled facts:" not in body_nf
    assert "### Model One\n" in body_nf
    assert "### Model Two\n" in body_nf
    assert meta_nf["mental_models"] == ["m1", "m2"]
    assert meta_nf["recalled_count"] == 0

    # Multiple models when budget only fits a subset: trailing models recorded as omitted.
    three_models = [
        {
            "id": f"m{i}",
            "name": f"Long Model Heading Number {i}",
            "content": "- item.\n" * 20,
        }
        for i in range(1, 4)
    ]
    body_sub, meta_sub, complete_sub = memory.render_memory_block(
        three_models,
        [],
        budget_tokens=30,  # 120 chars: fits 2 models' headers+snippets, omits 3rd
    )
    assert estimate_tokens(body_sub) <= 30
    assert complete_sub is False
    assert meta_sub["mental_models"] == ["m1", "m2"]
    assert meta_sub["omitted_models"] == ["m3"]


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_memory_source_is_deterministic_and_memoizes_for_context_builder(
    monkeypatch, events
):
    from django_ergo.conversation.context import ContextBuilder
    from django_ergo.conversation.context import TextContextSource

    memory._models_cache.clear()
    models_by_id, facts = _storytime_fixture()
    monkeypatch.setattr(httpx, "get", _mock_models_get(models_by_id))
    post = Mock(
        side_effect=lambda url, json, headers, timeout: (
            recall_response(facts[0])
            if "tag_groups" in json
            else recall_response(*facts[1:])
        )
    )
    monkeypatch.setattr(httpx, "post", post)

    p = plugin({"mental_models": ["bot-storytime", "app-storytime"], "top_k": 5})
    ctx = ToolContext(bot=p.bot, session=session(), turn={})
    [source] = p.always_context_sources(ctx, "Update shot rules")

    # Repeated render calls at the same budget are byte-identical and only fetch once.
    first = source.render(493)
    second = source.render(493)
    assert first == second
    assert post.call_count == 2  # 1 bot pass + 1 shared pass total (not 4)
    assert sum(1 for e in events if e["event"] == "prefetch") == 1

    # ContextBuilder whole-budget regression: MemorySource stays bounded to its
    # allocated share (never steals spare budget from Recent messages or overflows
    # ContextBuilder.budget_tokens) on both long chats and short chats.
    from django_ergo.conversation.context import MessageContextSource
    from tests.test_conversation_context import chat_source

    post.reset_mock()
    events.clear()
    [builder_source] = p.always_context_sources(ctx, "Update shot rules")
    long_history = MessageContextSource(
        chat_source(200), granularity="conversation", weight=3
    )
    builder = (
        ContextBuilder(budget_tokens=4000)
        .add(TextContextSource("This chat", "Storytime thread.", weight=3))
        .add(TextContextSource("Skills", "Skill summary.", weight=1))
        .add(TextContextSource("Current time", "2026-12-07 18:00 UTC", weight=0.2))
        .add(long_history)
        .add(builder_source)
    )
    built = builder.build()
    assert built.tokens <= 4000
    [mem_sec] = [s for s in built.sections if s.title == memory.TITLE]
    [recent_sec] = [s for s in built.sections if s.title.startswith("Messages from")]
    # Initial weight share for w=1 out of 8.2 is int(4000 * 1 / 8.2) == 487.
    assert mem_sec.tokens <= 487
    assert mem_sec.complete is True
    # Compare against an equivalent complete=True fixed-budget memory section:
    # Recent messages must receive the exact same spare budget (0 tokens stolen).
    baseline = (
        ContextBuilder(budget_tokens=4000)
        .add(TextContextSource("This chat", "Storytime thread.", weight=3))
        .add(TextContextSource("Skills", "Skill summary.", weight=1))
        .add(TextContextSource("Current time", "2026-12-07 18:00 UTC", weight=0.2))
        .add(
            MessageContextSource(chat_source(200), granularity="conversation", weight=3)
        )
        .add(TextContextSource("Fixed memory", mem_sec.body, weight=1))
        .build()
    )
    [baseline_recent] = [
        s for s in baseline.sections if s.title.startswith("Messages from")
    ]
    assert recent_sec.tokens == baseline_recent.tokens
    assert recent_sec.tokens >= 3200
    assert post.call_count == 2
    assert sum(1 for e in events if e["event"] == "prefetch") == 1
    for fact in facts:
        assert fact in mem_sec.body

    # Short conversation (Recent messages is complete): MemorySource STILL stays
    # strictly bounded to its allocated share rather than re-inflating bloated models.
    [short_builder_source] = p.always_context_sources(ctx, "Update shot rules")
    short_builder = (
        ContextBuilder(budget_tokens=4000)
        .add(TextContextSource("This chat", "Storytime thread.", weight=3))
        .add(TextContextSource("Skills", "Skill summary.", weight=1))
        .add(TextContextSource("Current time", "2026-12-07 18:00 UTC", weight=0.2))
        .add(MessageContextSource(chat_source(1), granularity="conversation", weight=3))
        .add(short_builder_source)
    )
    built_short = short_builder.build()
    assert built_short.tokens <= 4000
    [short_mem_sec] = [s for s in built_short.sections if s.title == memory.TITLE]
    assert short_mem_sec.tokens <= 487
    for fact in facts:
        assert fact in short_mem_sec.body


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_zero_budget_render_returns_none_without_fetching(monkeypatch):
    post = Mock(return_value=recall_response("fact"))
    monkeypatch.setattr(httpx, "post", post)
    p = plugin()
    ctx = ToolContext(bot=p.bot, session=session(), turn={})
    [source] = p.always_context_sources(ctx, "tea")
    assert source.render(0) is None
    post.assert_not_called()


def test_sanitized_fleet_before_after_survival_within_observed_budgets():
    """Reproduce audit-shaped budgets across Storytime, Ads, Boundcorp, and Devbox."""
    from django_ergo.conversation.context import estimate_tokens

    cases = [
        # (bot, budget_tokens, model_char_sizes, fact_char_sizes)
        ("storytime", 493, [1750, 6408], [150, 165, 155]),
        ("ads", 450, [2084], [190, 185]),
        ("boundcorp", 500, [2767], [195, 200, 180]),
        ("devbox", 400, [1646], [175, 180]),
    ]
    naive_survived = 0
    fixed_survived = 0
    total_facts = 0

    for bot, budget, model_sizes, fact_sizes in cases:
        models = [
            {
                "id": f"{bot}-m{i}",
                "name": f"{bot} model {i}",
                "content": "\n".join(
                    f"- {bot} m{i} item {j:03d}: durable decision summary line."
                    for j in range(max(1, sz // 52))
                )[:sz],
            }
            for i, sz in enumerate(model_sizes)
        ]
        hits = [
            {
                "id": f"{bot}-f{i}",
                "scope": "bot",
                "text": (f"{bot.upper()}_FACT_{i}: " + ("decision detail " * 20))[:sz],
            }
            for i, sz in enumerate(fact_sizes)
        ]
        total_facts += len(hits)

        # Before: naive concatenation + char slice
        raw_models = "\n\n".join(f"### {m['name']}\n{m['content']}" for m in models)
        raw_facts = "\n".join(f"- {h['text']}" for h in hits)
        naive_full = f"{raw_models}\n\nRecalled facts:\n{raw_facts}"
        naive = (
            naive_full[: max(budget * 4 - 12, 0)].rstrip() + " [truncated]"
            if estimate_tokens(naive_full) > budget
            else naive_full
        )
        naive_survived += sum(1 for h in hits if h["text"][:40] in naive)

        # After: relevance-preserving render_memory_block within identical budget
        body, meta, _ = memory.render_memory_block(models, hits, budget_tokens=budget)
        assert estimate_tokens(body) <= budget
        survived_here = sum(1 for h in hits if h["text"] in body)
        fixed_survived += survived_here
        assert survived_here == len(hits), f"{bot} dropped facts under budget={budget}"
        assert meta["dropped_fact_ids"] == []

    # Baseline dropped the vast majority (including 100% of Storytime); fix keeps 100%.
    assert naive_survived <= 1
    assert fixed_survived == total_facts


# -- conservative dedup & repo-scoped PR disambiguation ------------------------


def _recall_items(*items):
    response = Mock()
    response.json.return_value = {"results": list(items)}
    return response


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_dedup_suppresses_near_duplicates_and_records_safe_metadata(monkeypatch):
    """Audit-shaped near-duplicates (with metadata tails) are suppressed before render."""
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, headers, timeout: (
            _recall_items(
                {
                    "id": "ac79bc5d",
                    "text": (
                        "Pending B2 approval for three yes/no calls in Episode B2. "
                        "| When: 2026-12-16"
                    ),
                },
                {
                    "id": "8a9f1e57",
                    "text": (
                        "Pending B2 approval for three yes/no calls in Episode B2. "
                        "| When: 2026-12-17"
                    ),
                },
                {
                    "id": "f3291cce",
                    "text": (
                        "Episode B2 has pending B2 approval for three yes/no calls."
                    ),
                },
                {
                    "id": "distinct-bot",
                    "text": "Storytime uses free Ryan D3 voice as the default.",
                },
            )
            if "tag_groups" in json
            else _recall_items(
                {
                    "id": "ac79bc5d",
                    "text": (
                        "Pending B2 approval for three yes/no calls in Episode B2. "
                        "| When: 2026-12-16"
                    ),
                },
                {
                    "id": "shared-release-order-1",
                    "text": "Keep batch release order #357 -> #356 -> #355 for deploy.",
                },
                {
                    "id": "shared-release-order-2",
                    "text": "Batch release order #357 -> #356 -> #355 for deploy.",
                },
            )
        ),
    )
    p = plugin({"top_k": 5})
    [section] = rendered(p, message="check B2 approvals and release order")
    hs = section.details["hindsight"]
    assert hs["ids"] == ["ac79bc5d", "distinct-bot", "shared-release-order-1"]
    assert [f["scope"] for f in hs["facts"]] == ["bot", "bot", "shared"]
    assert hs["recalled_count"] == 3
    assert hs["dropped_fact_ids"] == []
    assert hs["truncated"] is False
    assert hs["suppressed_count"] == 4
    reasons = {(s["id"], s["scope"]): s for s in hs["suppressed_facts"]}
    assert reasons[("8a9f1e57", "bot")]["reason"] == "near_duplicate"
    assert reasons[("8a9f1e57", "bot")]["kept_id"] == "ac79bc5d"
    assert reasons[("f3291cce", "bot")]["reason"] == "near_duplicate"
    assert reasons[("ac79bc5d", "shared")]["reason"] == "exact_id"
    assert reasons[("shared-release-order-2", "shared")]["reason"] == "near_duplicate"
    # No raw text or payload fields leak into suppressed_facts.
    for entry in hs["suppressed_facts"]:
        assert set(entry) <= {"id", "scope", "reason", "kept_id", "pr"}
        assert "Pending B2" not in str(entry)


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_dedup_preserves_higher_quality_item_and_bot_provenance(monkeypatch):
    """Within a scope, non-truncated/higher-score beats stub; across scopes, bot wins."""
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, headers, timeout: (
            _recall_items(
                {
                    "id": "bot-stub",
                    "score": 0.70,
                    "text": (
                        "Studio-first ownership keeps durable jobs in Studio... [truncated]"
                    ),
                },
                {
                    "id": "bot-full",
                    "score": 0.85,
                    "document_id": "ergonaut-turn-10",
                    "text": (
                        "Studio-first ownership keeps durable jobs, rendering, and receipts in Studio."
                    ),
                },
                {
                    "id": "bot-shared-dup",
                    "text": "Keep batch release order #357 -> #356 -> #355 for deploy.",
                },
            )
            if "tag_groups" in json
            else _recall_items(
                {
                    "id": "shared-dup-of-bot",
                    "score": 0.99,
                    "text": "Keep batch release order #357 -> #356 -> #355 for deploy.",
                }
            )
        ),
    )
    [section] = rendered(plugin({"top_k": 5}), message="Studio-first ownership")
    hs = section.details["hindsight"]
    assert hs["ids"] == ["bot-full", "bot-shared-dup"]
    assert [f["scope"] for f in hs["facts"]] == ["bot", "bot"]
    assert "bot-full" in hs["ids"]
    suppressed = {s["id"]: s for s in hs["suppressed_facts"]}
    assert suppressed["bot-stub"]["reason"] == "near_duplicate"
    assert suppressed["bot-stub"]["kept_id"] == "bot-full"
    # Bot-scoped provenance wins over shared pass even with higher shared score.
    assert suppressed["shared-dup-of-bot"]["scope"] == "shared"
    assert suppressed["shared-dup-of-bot"]["kept_id"] == "bot-shared-dup"


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_dedup_does_not_suppress_distinct_scoped_decisions_or_short_facts(monkeypatch):
    """Distinct PRs, episodes, platforms, polarities, and short nuances survive."""
    distinct = [
        "RevenueCat billing flags stay off until Android 1.0.3 checks pass.",
        "RevenueCat billing flags stay off until iOS 1.0.3 checks pass.",
        "Pending B2 approval for three yes/no calls.",
        "Pending C2 approval for three yes/no calls.",
        "PR #355 was merged cleanly.",
        "PR #356 was merged cleanly.",
        "Keep RevenueCat webhook flags off in prod.",
        "Turn RevenueCat webhook flags on in prod.",
        "Use D3",
        "Storytime uses D3 for previews while ElevenLabs v4 stays paid upgrade only.",
    ]
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, headers, timeout: (
            _recall_items(
                *[{"id": f"f-{i}", "text": t} for i, t in enumerate(distinct[:8])]
            )
            if "tag_groups" in json
            else _recall_items(
                *[{"id": f"f-{i + 8}", "text": t} for i, t in enumerate(distinct[8:])]
            )
        ),
    )
    [section] = rendered(plugin({"top_k": 12}), message="check all decisions")
    hs = section.details["hindsight"]
    assert hs["suppressed_count"] == 0
    assert hs["suppressed_facts"] == []
    assert len(hs["ids"]) == 10


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_repo_scoped_pr_disambiguation_stops_cross_repo_collision(monkeypatch):
    """Reproduce audit cce110c4: Storytime #371 must not inject Nov23 bare/other-repo #371."""
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, headers, timeout: (
            _recall_items(
                {
                    "id": "4376128d",
                    "text": "PRs #371 and #391 were merged. | When: 2026-11-23",
                },
                {
                    "id": "other-repo-pr",
                    "document_id": "pr:boundcorp/django-ergo#371",
                    "tags": ["repo:boundcorp/django-ergo"],
                    "text": "GitHub pull request boundcorp/django-ergo#371 merged fix.",
                },
                {
                    "id": "storytime-pr-371",
                    "text": "Storytime PR #371 updated WebVTT caption handling.",
                },
                {
                    "id": "storytime-general",
                    "text": "Storytime defaults to free Ryan D3 voice.",
                },
            )
            if "tag_groups" in json
            else _recall_items(
                {
                    "id": "tagged-storytime-pr",
                    "tags": ["repo:boundcorp/storytime"],
                    "metadata": {"repo": "boundcorp/storytime", "number": "371"},
                    "text": "PR #371 added caption export validation.",
                }
            )
        ),
    )
    p = plugin({"top_k": 5})
    for query in (
        "Check Storytime PR #371 status",
        "Check boundcorp/storytime#371",
        "See https://github.com/boundcorp/storytime/pull/371",
    ):
        [section] = rendered(p, message=query)
        hs = section.details["hindsight"]
        assert hs["ids"] == [
            "storytime-pr-371",
            "storytime-general",
            "tagged-storytime-pr",
        ]
        suppressed = {s["id"]: s for s in hs["suppressed_facts"]}
        assert suppressed["4376128d"] == {
            "id": "4376128d",
            "scope": "bot",
            "reason": "unscoped_pr_collision",
            "pr": "371",
        }
        assert suppressed["other-repo-pr"] == {
            "id": "other-repo-pr",
            "scope": "bot",
            "reason": "cross_repo_pr_mismatch",
            "pr": "371",
        }

    # Unscoped query ("PR #371" without a repo) does not suppress bare #371 facts,
    # nor does a common verb ("Merged PR #371") act as a bogus repo name.
    for unscoped_query in ("What happened in PR #371?", "Check merged PR #371"):
        [section] = rendered(p, message=unscoped_query)
        hs = section.details["hindsight"]
        assert "4376128d" in hs["ids"]
        assert hs["suppressed_count"] == 0


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_dedup_preserves_452_truncation_telemetry_with_models(monkeypatch):
    """Dedup metadata coexists with #452 reserve/truncation telemetry."""
    memory._models_cache.clear()
    models_by_id, facts = _storytime_fixture()
    monkeypatch.setattr(httpx, "get", _mock_models_get(models_by_id))
    monkeypatch.setattr(
        httpx,
        "post",
        lambda url, json, headers, timeout: (
            _recall_items(
                {"id": "bot-0", "text": facts[0]},
                {"id": "bot-0-dup", "text": f"{facts[0]} | When: 2026-12-05"},
            )
            if "tag_groups" in json
            else _recall_items(
                {"id": "sh-1", "text": facts[1]},
                {"id": "sh-2", "text": facts[2]},
            )
        ),
    )
    p = plugin({"mental_models": ["bot-storytime", "app-storytime"], "top_k": 5})
    ctx = ToolContext(bot=p.bot, session=session(), turn={})
    [source] = p.always_context_sources(ctx, "Update shot rules")
    section = source.render(493)
    assert section is not None
    assert section.tokens <= 493
    hs = section.details["hindsight"]
    assert hs["ids"] == ["bot-0", "sh-1", "sh-2"]
    assert hs["recalled_count"] == 3
    assert hs["dropped_fact_ids"] == []
    assert hs["truncated"] is True
    assert hs["mental_models"] == ["bot-storytime", "app-storytime"]
    assert hs["suppressed_count"] == 1
    assert hs["suppressed_facts"] == [
        {
            "id": "bot-0-dup",
            "scope": "bot",
            "reason": "near_duplicate",
            "kept_id": "bot-0",
        }
    ]


@override_settings(HINDSIGHT_URL="http://hindsight.test:8888")
def test_dedup_does_not_alter_author_or_provenance_filtering(monkeypatch, events):
    """Missing/null author remains backward compatible; forwarded/bot/system stay skipped."""
    monkeypatch.setattr(
        httpx, "post", Mock(return_value=recall_response("Alice likes tea"))
    )
    p = plugin()
    # Missing/null author (backward compatibility) still runs prefetch.
    [sec] = rendered(p, turn={})
    assert "Alice likes tea" in sec.body
    # Forwarded, bot, and system turns stay skipped.
    for blocked in (
        {
            "message_author": {"kind": "django_user", "ref": "1"},
            "message_provenance": {"kind": "forwarded"},
        },
        {"message_author": {"kind": "bot", "ref": "devbox"}},
        {"message_author": {"kind": "system", "ref": "ergo"}},
    ):
        assert rendered(p, turn=blocked) == []
        assert (events[-1]["event"], events[-1]["outcome"]) == ("prefetch", "skipped")


def test_dedup_never_merges_distinct_numeric_constraints():
    from django_ergo.plugins.hindsight_memory import _similar

    for first, second in [
        ("$5", "$10"),
        ("$5", "€5"),
        ("5%", "10%"),
        ("5 shots", "50 shots"),
        ("2026-12-13", "2026-12-20"),
    ]:
        assert not _similar(
            f"Lee approved a cumulative project image limit of {first} for the preview package only.",
            f"Lee approved a cumulative project image limit of {second} for the preview package only.",
        )
