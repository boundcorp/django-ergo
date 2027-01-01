"""Bots API facade and ordered router assembly.

All original symbols remain available here. Implementation modules resolve
collaborators through this facade so existing patch and monkeypatch targets
continue to affect endpoint execution. Keep route registration in its original
order: Django Ninja preserves insertion order when constructing URL patterns.
"""

# ruff: noqa: F401
# Dependency imports intentionally preserve the original facade and patch surface.

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys as _sys
import time
import unicodedata
import uuid
from datetime import datetime
from typing import Any, Literal

from asgiref.sync import async_to_sync, sync_to_async
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Case, CharField, Count, Exists, OuterRef, Q, Subquery, Value, When
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Coalesce, Greatest, Lower, NullIf, StrIndex, Substr
from django.http import FileResponse, HttpResponse
from django.shortcuts import aget_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django_ergo.bots import archival, messaging, recurring_wakes, webhooks
from django_ergo.bots.message_tags import (
    active_message_tag_entries,
    set_message_tags,
)
from django_ergo.bots.pages import text_page, view_kind
from django_ergo.bots.registry import may_use
from django_ergo.bots.runtime import Bot
from django_ergo.bots.tags import (
    TagError,
    TagHints,
    active_tag_entries,
    filter_sessions,
    set_tags,
    slugify_tag_value,
    tag_hints_for,
)
from django_ergo.bots.todos import get_todos
from django_ergo.bots.wakes import pending_wakes
from django_ergo.conversation import roles
from django_ergo.conversation.attachments import save_session_file
from django_ergo.conversation.history import _CONTEXT_PREFIXES, SessionSource, as_aware
from django_ergo.conversation.inference_policy import FIREWORKS_KEY_ENV, PolicyError
from django_ergo.conversation.links import GITHUB_PR, pull_request_out, pull_request_urls
from django_ergo.conversation.models import (
    ConversationAttachment,
    ConversationSession,
    MessageBlock,
    SessionMessage,
    StructuredCall,
    ThreadMessage,
    Worker,
)
from django_ergo.conversation.tag_syntax import MessageTagCatalog, validate_key
from django_ergo.protected_env import scrubbed_env
from ninja import File, Query, Router, Schema, UploadedFile
from ninja.errors import HttpError
from ninja.params.models import Param
from pydantic import field_validator

from ergonaut.api.auth import user_auth
from ergonaut.api.page_assets import asset_urls, user_for_token
from ergonaut.apps.bots.tasks import (
    notify,
    peek_inbox,
    queue_message,
    queue_turn,
    recover_stopped_session,
    request_stop,
    revalidate_pending,
    unsend,
)
from ergonaut.observability.middleware import request_phase

# These imports are also part of the historical facade's import surface.
logger = logging.getLogger(__name__)
router = Router(tags=["bots"], auth=user_auth)


def _load_implementations():
    from importlib import import_module

    for module_name in (
        "constants",
        "schemas",
        "history",
        "catalog",
        "sessions",
        "calls",
        "bot_routes",
        "transcripts",
        "turns",
        "models",
        "tags",
        "attachments",
        "pages",
        "files",
        "changes",
    ):
        module = import_module(f"{__name__}.{module_name}")
        for name in module.__all__:
            value = getattr(module, name)
            if callable(value) and getattr(value, "__module__", None) == module.__name__:
                value.__module__ = __name__
            globals()[name] = value


_load_implementations()
del _load_implementations

# A module reference keeps route declarations explicit while implementations are
# reexported above, including the private helpers used by existing callers.
_facade = _sys.modules[__name__]

# Preserve the original registration sequence, including static routes.
router.get("/bots/{bot_name}/tables/{table}/rows")(_facade.table_rows)
router.post("/bots/spoke/report-work", auth=_facade.user_auth)(_facade.report_work)
router.get("/bots", response=list[_facade.BotOut])(_facade.list_bots)
router.get("/bots/session-search", response=list[_facade.SessionSearchOut])(_facade.search_sessions)
router.get("/sessions", response=list[_facade.SessionOut])(_facade.list_sessions)
router.get("/workers")(_facade.list_active_workers)
router.post("/bots/{bot}/root", response=_facade.SessionOut)(_facade.open_root)
router.post("/bots/{bot}/chats/{name}", response=_facade.SessionOut)(_facade.open_chat)
router.get("/bots/{bot}", response=_facade.BotDetailOut)(_facade.bot_detail)
router.get("/bots/{bot}/tags", response=_facade.TagHintsOut)(_facade.bot_tag_hints)
router.get("/bots/{bot}/message-tags", response=_facade.BotMessageTagsOut)(_facade.bot_message_tags)
router.post("/bots/{bot}/threads", response=_facade.SessionOut)(_facade.new_thread)
router.get("/sessions/{session_id}", response=_facade.SessionDetailOut)(_facade.session_detail)
router.get("/sessions/{session_id}/messages", response=list[_facade.MessageOut])(_facade.list_session_messages)
router.get("/sessions/{session_id}/message-tags", response=list[_facade.SessionMessageTagInventoryOut])(
    _facade.session_message_tag_inventory
)
router.get("/sessions/{session_id}/recurring-wakes")(_facade.list_recurring_wakes)
router.post("/sessions/{session_id}/recurring-wakes/{schedule_id}")(_facade.control_recurring_wake)
router.get("/sessions/{session_id}/debug-shortcut")(_facade.debug_shortcut)
router.get("/sessions/{session_id}/workers/{worker_id}/log")(_facade.worker_log)
router.get("/calls/{call_id}", response=_facade.CallDetailOut)(_facade.call_detail)
router.get("/calls/{call_id}/context")(_facade.call_context)
router.get("/sessions/{session_id}/compactions/{compaction_id}")(_facade.compaction_detail)
router.post("/sessions/{session_id}/messages", response=_facade.TurnOut)(_facade.send_message)
router.post("/sessions/{session_id}/stop", response=_facade.TurnOut)(_facade.stop_turn)
router.delete("/sessions/{session_id}/inbox/{item_id}")(_facade.unsend_message)
router.post("/sessions/{session_id}/resume", response=_facade.TurnOut)(_facade.resume_session)
router.post("/calls/{call_id}/dismiss", response=_facade.CallOut)(_facade.dismiss_call)
router.post("/sessions/{session_id}/approvals", response=_facade.TurnOut)(_facade.answer_approval)
router.post("/sessions/{session_id}/approvals/revalidate", response=_facade.TurnOut)(_facade.revalidate_approval)
router.get("/bots/{bot}/models")(_facade.bot_models)
router.get("/routing")(_facade.routing)
router.post("/routing/refresh")(_facade.refresh_routing)
router.put("/routing")(_facade.save_routing)
router.delete("/routing")(_facade.reset_routing)
router.post("/sessions/{session_id}/model", response=_facade.SessionOut)(_facade.set_session_model)
router.post("/sessions/{session_id}/effort", response=_facade.SessionOut)(_facade.set_session_effort)
router.post("/sessions/{session_id}/close", response=_facade.SessionOut)(_facade.close_session)
router.post("/sessions/{session_id}/title")(_facade.rename_session)
router.post("/sessions/{session_id}/permanent", response=_facade.SessionOut)(_facade.set_session_permanent)
router.post("/sessions/{session_id}/reply-updates", response=_facade.SessionOut)(_facade.set_reply_updates)
router.post("/sessions/{session_id}/pin", response=_facade.SessionOut)(_facade.pin_session)
router.post("/sessions/{session_id}/tags", response=_facade.SessionTagsOut)(_facade.set_session_tags)
router.patch("/sessions/{session_id}/tags", response=_facade.SessionTagsOut)(_facade.patch_session_tags)
router.post("/sessions/{session_id}/message-tagging", response=_facade.SessionOut)(_facade.set_message_tagging)
router.post("/sessions/{session_id}/messages/{line}/tags", response=_facade.MessageTagsOut)(
    _facade.set_one_message_tags
)
router.patch("/sessions/{session_id}/messages/{line}/tags", response=_facade.MessageTagsOut)(
    _facade.patch_one_message_tags
)
router.delete("/sessions/{session_id}/messages/{line}/tags/{tag}", response=_facade.MessageTagsOut)(
    _facade.remove_one_message_tag
)
router.get("/bots/{bot}/kbs", response=list[_facade.KBOut])(_facade.list_kbs)
router.get("/bots/{bot}/kbs/{kb_id}/article", response=_facade.KBArticleDetailOut)(_facade.read_kb_article)
router.get("/sessions/{session_id}/attachments", response=list[_facade.AttachmentOut])(_facade.list_attachments)
router.post("/sessions/{session_id}/attachments", response=_facade.AttachmentOut)(_facade.upload_attachment)
router.post("/bots/{bot}/actions/{name}")(_facade.page_action_call)
router.get("/authors/{kind}/{ref}/avatar")(_facade.author_avatar)
router.get("/attachments/{attachment_id}/download")(_facade.download_attachment)
router.get("/attachments/{attachment_id}/thumbnail")(_facade.attachment_thumbnail)
router.post("/attachments/{attachment_id}/pin", response=_facade.AttachmentOut)(_facade.pin_attachment)
router.delete("/attachments/{attachment_id}")(_facade.delete_attachment)
router.get("/sessions/{session_id}/pins")(_facade.session_pins)
router.get("/bot-errors")(_facade.bot_errors)
router.get("/pins")(_facade.all_pins)
router.get("/bots/{bot_name}/files/{path:path}")(_facade.bot_file)
router.get("/bots/{bot_name}/assets/{token}/{path:path}", auth=None)(_facade.bot_asset)
router.get("/bots/{bot_name}/tree")(_facade.bot_tree)
router.get("/bots/{bot_name}/source/{path:path}")(_facade.bot_source)
router.get("/bots/{bot_name}/proposals")(_facade.bot_proposals)
router.get("/bots/{bot}/changes", response=_facade.ChangesOut)(_facade.bot_changes)
router.get("/bots/{bot}/changes/{number}/diff")(_facade.bot_change_diff)
router.post("/bots/{bot}/changes/{number}/merge")(_facade.merge_bot_change)
router.post("/bots/{bot}/changes/{number}/close")(_facade.close_bot_change)
router.post("/bots/{bot}/changes/draft/discard")(_facade.discard_bot_draft)
