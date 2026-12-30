from __future__ import annotations

import json
import re
import textwrap
from collections.abc import MutableMapping
from datetime import UTC
from datetime import datetime
from types import SimpleNamespace

import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command

from tests.test_bot_tables import realty  # noqa: F401 — fixture

pytestmark = pytest.mark.django_db(transaction=True)


def test_bot_context_supports_attributes_mapping_and_alias(realty, django_user_model):  # noqa: F811
    from django_ergo.bots import BotContext
    from django_ergo.bots import ToolContext
    from django_ergo.bots.runtime import Bot
    from django_ergo.conversation.toolkit import _is_framework_handle

    assert ToolContext is BotContext

    folder, engine = realty
    call_command("ergo_bot_makemigrations", str(folder))
    call_command("ergo_bot_migrate", str(folder))
    bot = Bot.load(folder, engine_factory=lambda: engine)
    user = django_user_model.objects.create(username="lee")
    bot.table("House").objects.create(address="10 Maple Ave", price=250000)

    ctx = BotContext(
        bot=bot,
        user=user,
        page="pages/board.jhtml",
        chat="main",
        params={"limit": 5},
        result={"ok": True},
        vars={"models": ["a", "b"]},
        steps=[{"step": 1, "kind": "python"}],
    )
    assert isinstance(ctx, ToolContext)
    assert isinstance(ctx, MutableMapping)
    assert _is_framework_handle(ctx)

    # Attribute access
    assert ctx.bot is bot
    assert ctx.user is user
    assert ctx.page == "pages/board.jhtml"
    assert ctx.chat == "main"
    assert ctx.params == {"limit": 5}
    assert ctx.result == {"ok": True}
    assert ctx.vars == {"models": ["a", "b"]}
    assert ctx.steps == [{"step": 1, "kind": "python"}]
    assert ctx.table("House").objects.count() == 1

    # Mapping access and mutation
    assert ctx["bot"] is bot
    assert ctx["user"] is user
    assert ctx["result"] == {"ok": True}
    assert ctx["models"] == ["a", "b"]
    assert ctx.get("missing", "fallback") == "fallback"
    assert "bot" in ctx
    assert "models" in ctx
    assert "missing" not in ctx
    assert set(ctx.keys()) >= {"bot", "user", "result", "page", "models"}
    assert len(ctx) == len(list(ctx.keys()))

    ctx["custom"] = 123
    assert ctx.vars["custom"] == 123
    assert ctx["custom"] == 123
    ctx["result"] = {"ok": False}
    assert ctx.result == {"ok": False}

    del ctx["custom"]
    assert "custom" not in ctx
    with pytest.raises(KeyError):
        del ctx["bot"]

    # from_mapping wraps plain dicts cleanly
    wrapped = BotContext.from_mapping({"bot": bot, "models": {"n": 2}, "result": 7})
    assert isinstance(wrapped, BotContext)
    assert wrapped.bot is bot
    assert wrapped.table("House").objects.count() == 1
    assert wrapped["models"] == {"n": 2}
    assert wrapped.result == 7


def test_bot_context_copy_is_shallow_dict_snapshot():
    from django_ergo.bots import BotContext

    ctx = BotContext(result={"ok": True}, vars={"models": ["a", "b"]})
    snapshot = ctx.copy()
    assert type(snapshot) is dict
    assert snapshot["models"] is ctx.vars["models"]
    snapshot.pop("models")
    snapshot["result"] = None
    assert ctx["models"] == ["a", "b"]
    assert ctx.result == {"ok": True}


def test_bot_context_wired_through_tool_page_action_and_workflow(tmp_path, settings):
    from asgiref.sync import async_to_sync

    from django_ergo.bots import BotContext
    from django_ergo.bots import page_action
    from django_ergo.bots import schedules
    from django_ergo.bots.page_actions import call_page_action
    from django_ergo.bots.runtime import Bot
    from django_ergo.bots.tools import FunctionToolkit
    from django_ergo.bots.tools import bot_tool
    from django_ergo.conversation.models import ScheduleRun
    from tests.test_bots import write_bot
    from tests.test_conversation_structured import claude_engine

    settings.DJANGO_ERGO = {"THREAD_MESSAGE_RUNNER": "tests.test_bots.record_message"}
    seen = {}

    folder = write_bot(
        tmp_path,
        """
        name: unified
        timezone: UTC
        tables: [tables.py]
        tools: [tools/ops.py]
        schedules:
          - name: sync
            cron: "0 9 * * *"
            users: [lee]
            workflow:
              - python: tools/ops.py:step_one
                args: {tag: "nightly"}
                save_as: summary
              - if: var_from_ctx == "propagated"
              - python: tools/ops.py:step_two
              - python: tools/ops.py:save_value
                save_as: session
              - python: tools/ops.py:save_value
                save_as: params
              - python: tools/ops.py:save_value
                save_as: steps
              - python: tools/ops.py:save_value
                save_as: page
              - python: tools/ops.py:save_value
                save_as: chat
              - python: tools/ops.py:save_value
                save_as: turn
              - python: tools/ops.py:save_value
                save_as: request
              - python: tools/ops.py:check_collisions
                args: {tag: metadata}
              - python: tools/ops.py:check_synced
        """,
        name="unified",
    )
    (folder / "tables.py").write_text(
        textwrap.dedent(
            """
            from django.db import models
            from django_ergo.bots import BotTable

            class Item(BotTable):
                name = models.CharField(max_length=100)
                source = models.CharField(max_length=50, default="tool")
            """
        )
    )
    (folder / "tools").mkdir(exist_ok=True)
    (folder / "tools" / "ops.py").write_text(
        textwrap.dedent(
            """
            from django_ergo.bots import BotContext, bot_tool, page_action

            @bot_tool(takes_context=True)
            def record_item(ctx, name: str) -> dict:
                \"\"\"Record an item.\"\"\"
                assert isinstance(ctx, BotContext)
                row = ctx.table("Item").objects.create(name=name, source=ctx["chat"] or "tool")
                return {"id": row.pk, "bot": ctx["bot"].name, "chat": ctx.chat}

            @page_action
            def add_from_page(ctx, name: str) -> dict:
                assert isinstance(ctx, BotContext)
                row = ctx.table("Item").objects.create(name=name, source="page")
                return {
                    "id": row.pk,
                    "page": ctx["page"],
                    "params": ctx.params,
                    "user": ctx["user"].username,
                }

            def step_one(ctx, *, tag: str):
                assert isinstance(ctx, BotContext)
                assert ctx.bot.name == "unified"
                assert ctx["user"].username == "lee"
                assert ctx.run.schedule == "sync"
                assert ctx.params == {"tag": "nightly"}
                ctx.table("Item").objects.create(name=f"sched-{tag}", source="workflow")
                ctx["var_from_ctx"] = "propagated"
                ctx["scratch_obj"] = object()  # non-JSON scratch stays local without crashing
                return {"count": ctx.table("Item").objects.count(), "tag": tag}

            def step_two(ctx):
                assert isinstance(ctx, BotContext)
                assert ctx["summary"] == ctx.result
                assert ctx.vars["var_from_ctx"] == "propagated"
                assert len(ctx.steps) >= 2
                return {"ok": True, "count": ctx.table("Item").objects.count()}

            def save_value(ctx):
                return 23

            def check_collisions(ctx, *, tag):
                keys = ("session", "params", "steps", "page", "chat", "turn", "request")
                snapshot = ctx.copy()
                assert type(snapshot) is dict
                assert len(ctx) == len(set(ctx))
                for key in keys:
                    assert ctx[key] == ctx.get(key) == dict(ctx)[key] == snapshot[key] == 23
                    assert dict(ctx.items())[key] == 23
                    ctx[key] = 99
                assert list(ctx.values()).count(99) >= len(keys)
                snapshot.pop("session")
                assert ctx["session"] == 99
                assert ctx.session is None and ctx.page is None and ctx.chat is None
                assert ctx.turn == {} and ctx.request is None
                assert ctx.params == {"tag": "metadata"}
                assert isinstance(ctx.steps, list) and len(ctx.steps) >= 1

            def check_synced(ctx):
                for key in ("session", "params", "steps", "page", "chat", "turn", "request"):
                    assert ctx[key] == 99
                return {"ok": True, "count": ctx.table("Item").objects.count()}
            """
        )
    )
    call_command("ergo_bot_makemigrations", str(folder))
    call_command("ergo_bot_migrate", str(folder))
    bot = Bot.load(folder, engine_factory=lambda: claude_engine([]))
    user_model = get_user_model()
    user = user_model.objects.create(username="lee")
    session = async_to_sync(bot.main_session)(user)

    # 1. @bot_tool(takes_context=True)
    tool_ctx = bot.tool_context(session)
    assert isinstance(tool_ctx, BotContext)
    assert tool_ctx.chat == "main"
    kit = FunctionToolkit(
        [t for m in bot.tool_modules for t in m.tools],
        tool_ctx,
    )
    tool_res = json.loads(kit.execute_tool("record_item", {"name": "apples"}))
    assert tool_res["bot"] == "unified"
    assert tool_res["chat"] == "main"

    # 2. @page_action
    page_outcome = call_page_action(
        bot,
        "add_from_page",
        {"name": "flour"},
        user=user,
        session=session,
        page="pages/ops.jhtml",
    )
    assert page_outcome.result["page"] == "pages/ops.jhtml"
    assert page_outcome.result["params"] == {"name": "flour"}
    assert page_outcome.result["user"] == "lee"

    # 3. Schedule workflow: python:
    ran = schedules.run_due([bot], datetime(2026, 10, 5, 9, 0, tzinfo=UTC))
    assert ran == ["unified/sync/lee"]
    run = ScheduleRun.objects.get()
    assert run.status == "completed", run.error
    assert run.steps[-1]["result"] == {"ok": True, "count": 3}

    # Check ad-hoc @bot_tool and @page_action decorators remain importable/usable
    assert callable(bot_tool) and callable(page_action)
    assert seen == {}


def test_action_button_filter_bar_badge_and_card_grid(realty):  # noqa: F811
    from django_ergo.bots.pages import BLOCK_TYPES
    from django_ergo.bots.pages import PageError
    from django_ergo.bots.pages import blocks_source
    from django_ergo.bots.pages import render_page
    from django_ergo.bots.runtime import Bot

    for key in ("action_button", "filter_bar", "badge", "card_grid"):
        assert key in BLOCK_TYPES

    folder, engine = realty
    call_command("ergo_bot_makemigrations", str(folder))
    call_command("ergo_bot_migrate", str(folder))
    bot = Bot.load(folder, engine_factory=lambda: engine)
    house = bot.table("House")
    house.objects.create(
        address="12 Oak St", price=450000, status="visited", notes="Sunny"
    )
    house.objects.create(
        address="9 Elm Ave", price=300000, status="new", notes="Corner lot"
    )

    source = """
    {{ blocks.heading(text="Listings", level=1) }}
    {{ blocks.action_button("sync", "Sync now", args={"full": true}, confirm="Sync all?", style="primary") }}
    {{ blocks.action_button("bad_style", "Bad Style", style="danger\\" onclick=\\"alert(1)") }}
    {{ blocks.action_button(ask="Summarize", label="Ask bot") }}
    {{ blocks.badge(text="Active", tone="success") }}
    {{ blocks.badge(text="Fallback", tone="unknown-tone") }}
    {{ blocks.card_grid(columns=2, items=[
        {"label": "Total", "value": table("House").count(), "badge": {"text": "Live", "tone": "info"},
         "subtitle": "All tracked", "description": "Active listings", "meta": {"City": "SF"},
         "href": "/s/123", "actions": [{"action": "refresh", "label": "Refresh", "style": "ghost"}]},
        {"title": "Unsafe link", "href": "javascript:alert(1)", "badge": "Warn", "tone": "warning"}
    ]) }}
    {{ blocks.filter_bar(target_id="house-table", fields=["status", {"key": "address", "label": "Street", "options": ["12 Oak St", "9 Elm Ave"]}], search=True) }}
    {{ blocks.table(id="house-table", table="House", columns=["address", "price", "status"], order_by=["address"]) }}
    """
    html = render_page(bot, source)

    # action_button
    assert 'data-ergo-action-button="sync"' in html
    assert 'data-ergo-confirm="Sync all?"' in html
    assert 'data-ergo-refresh="true"' in html
    assert "ergo-action-btn--primary" in html
    assert "ergo-action-btn--secondary" in html
    assert "onclick=" not in html
    assert html.count("window.__ergoActionButtons = true") == 1
    # ask button defaults refresh to false
    assert 'data-ergo-action-button="ergo.ask"' in html
    assert 'data-ergo-refresh="false"' in html

    # badge
    assert '<span class="ergo-badge ergo-badge--success">Active</span>' in html
    assert '<span class="ergo-badge ergo-badge--neutral">Fallback</span>' in html

    # card_grid
    assert "ergo-card-grid--cols-2" in html
    assert 'href="/s/123"' in html
    assert "javascript:alert(1)" not in html
    assert '<span class="ergo-badge ergo-badge--info">Live</span>' in html
    assert '<span class="ergo-badge ergo-badge--warning">Warn</span>' in html
    assert "<strong>City:</strong> SF" in html

    # filter_bar & table wiring
    assert 'data-ergo-target="house-table"' in html
    assert 'id="house-table"' in html
    assert 'data-ergo-filter-field="status" data-ergo-auto-options="true"' in html
    assert 'data-ergo-filter-field="address" data-ergo-auto-options="false"' in html
    assert 'data-ergo-col="status" data-ergo-val="visited"' in html
    assert "data-ergo-filter-empty" in html
    assert html.count("window.__ergoFilterBars = true") == 1

    # blocks_source integration
    generated = blocks_source(
        "Ops",
        [
            {"type": "badge", "text": "OK", "tone": "success"},
            {"type": "action_button", "action": "sync", "label": "Sync"},
            {"type": "filter_bar", "target_id": "t"},
            {"type": "table", "id": "t", "table": "House"},
        ],
    )
    rendered_from_blocks = render_page(bot, generated)
    assert (
        'id="t"' in rendered_from_blocks
        and 'data-ergo-target="t"' in rendered_from_blocks
    )

    # Validation errors
    with pytest.raises(PageError, match="action_button needs an action"):
        render_page(bot, "{{ blocks.action_button(label='x') }}")
    with pytest.raises(PageError, match="filter_bar needs a target_id"):
        render_page(bot, "{{ blocks.filter_bar() }}")
    with pytest.raises(PageError, match="card_grid items must be a list"):
        render_page(bot, "{{ blocks.card_grid(items='nope') }}")


def test_interactive_blocks_strict_xss_escaping(realty):  # noqa: F811
    from django_ergo.bots.pages import render_page
    from django_ergo.bots.runtime import Bot

    folder, engine = realty
    call_command("ergo_bot_makemigrations", str(folder))
    call_command("ergo_bot_migrate", str(folder))
    bot = Bot.load(folder, engine_factory=lambda: engine)
    bot.table("House").objects.create(
        address='<script>alert("addr")</script>',
        price=100,
        status='" onclick="x',
        notes='" onmouseover="alert(1)',
    )

    payload = '</script><script>alert("xss")</script>'
    source = """
    {{ blocks.action_button(action="act", label=payload, args={"q": payload}, confirm=payload) }}
    {{ blocks.badge(text=payload, tone=payload) }}
    {{ blocks.card_grid(items=[
        {"title": payload, "value": payload, "subtitle": payload, "description": payload,
         "meta": {payload: payload}, "href": "java\\nscript:alert(1)"}
    ]) }}
    {{ blocks.filter_bar(target_id=payload, fields=[{"key": payload, "label": payload, "options": [payload]}], placeholder=payload) }}
    {{ blocks.table(id="houses", table="House", columns=["address", "status", "notes"]) }}
    """
    env_vars = {"payload": payload}
    from django_ergo.bots.pages import PageContext

    page = PageContext(bot)
    rendered_fragment = page.env.from_string(
        source, globals={**page.globals(), **env_vars}
    ).render()

    assert "<script>alert" not in rendered_fragment
    assert 'onmouseover="alert(1)"' not in rendered_fragment
    assert "javascript:" not in rendered_fragment.lower()
    assert "&lt;script&gt;alert" in rendered_fragment
    assert "&lt;/script&gt;" in rendered_fragment

    # Also verify full page render keeps only bridge + static delegated scripts
    full_html = render_page(
        bot,
        '{{ blocks.badge(text="<script>alert(1)</script>") }}'
        '{{ blocks.table(id="houses", table="House", columns=["address", "status"]) }}',
    )
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", full_html, flags=re.S)
    assert all("alert(1)" not in s for s in scripts)
    assert SimpleNamespace is not None
