"""MessageHistoryToolkit: tools for an agent to page and search message history.

Works over any mix of sources (DB sessions, Claude Code and Codex transcripts
on disk). Scope it to one session to let a chat search its own past, or give
it many sources to search across them::

    toolkit = MessageHistoryToolkit([SessionSource(session)])
    toolkit = MessageHistoryToolkit(
        [SessionSource(s) for s in sessions]
        + sources_from_paths(default_cli_paths())
    )

Every read takes a ``granularity`` (conversation, reasoning, full) and prints
each message with its source id, line number and timestamp, which are the
keys the other tools take for paging.

``ergo_chat_history_open_link`` opens a link to one message of a chat
(``https://<host>/s/<session id>#m-<line>``, as the Ergonaut web app copies
it). Pass ``link_loader`` to resolve chats that aren't among the sources.
"""

from __future__ import annotations

import re
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING

from django_ergo.conversation.history import Granularity
from django_ergo.conversation.history import HistoryMessage
from django_ergo.conversation.history import MessageSource
from django_ergo.conversation.history import SessionSource
from django_ergo.conversation.history import is_visible
from django_ergo.conversation.history import render_message
from django_ergo.conversation.tag_syntax import MessageTagCatalog
from django_ergo.conversation.tag_syntax import validate_key
from django_ergo.conversation.toolkit import Toolkit

if TYPE_CHECKING:
    from collections.abc import Callable

    from django_ergo.conversation.adapters import ToolAdapter

DEFAULT_LIMIT = 20
SOURCES_LIMIT = 50
MAX_LIMIT = 200
SNIPPET_CHARS = 300

_SOURCE = {
    "type": "string",
    "required": False,
    "description": (
        "Source id from ergo_chat_history_sources, a chat id, or a chat link. "
        "Optional when only one source exists."
    ),
}
# search and by_date read every source in scope when source_id is left out.
_ANY_SOURCE = {
    "type": "string",
    "required": False,
    "description": (
        "Source id from ergo_chat_history_sources, a chat id, or a chat link. "
        "Leave it out to cover every conversation you can read."
    ),
}
_GRANULARITY = {
    "type": "string",
    "required": False,
    "description": (
        "conversation (user and assistant messages only, default), reasoning "
        "(adds thinking and tool call summaries), or full (adds tool inputs "
        "and results verbatim)"
    ),
}
_LIMIT = {
    "type": "integer",
    "required": False,
    "description": f"Max messages to return (default {DEFAULT_LIMIT})",
}
_TAGS_FILTER = {
    "type": "array",
    "items": {"type": "string"},
    "required": False,
    "description": (
        "Optional list of message tag slugs (or aliases) to filter matching messages"
    ),
}

TOOLS = [
    {
        "name": "ergo_chat_history_sources",
        "description": (
            "List the conversations you can read, newest activity first, with "
            "the bot each belongs to, message counts and date ranges. Page with "
            "offset and limit; filter by title with query."
        ),
        "parameters": {
            "query": {
                "type": "string",
                "required": False,
                "description": "Only sources whose title contains this text (case-insensitive)",
            },
            "limit": {
                "type": "integer",
                "required": False,
                "description": f"Max sources to list (default {SOURCES_LIMIT})",
            },
            "offset": {
                "type": "integer",
                "required": False,
                "description": "Skip this many sources (for the next page)",
            },
        },
    },
    {
        "name": "ergo_chat_history_read",
        "description": (
            "Read messages by line number. Give start_line to page forward, or "
            "only end_line to read the messages just before it."
        ),
        "parameters": {
            "source_id": _SOURCE,
            "start_line": {"type": "integer", "required": False},
            "end_line": {"type": "integer", "required": False},
            "limit": _LIMIT,
            "granularity": _GRANULARITY,
        },
    },
    {
        "name": "ergo_chat_history_tail",
        "description": "Read the latest messages of a conversation.",
        "parameters": {
            "source_id": _SOURCE,
            "limit": _LIMIT,
            "granularity": _GRANULARITY,
            "tags": _TAGS_FILTER,
        },
    },
    {
        "name": "ergo_chat_history_around",
        "description": "Read the messages before and after a line, e.g. to expand a search hit.",
        "parameters": {
            "source_id": _SOURCE,
            "line": {"type": "integer", "required": True},
            "before": {"type": "integer", "required": False},
            "after": {"type": "integer", "required": False},
            "granularity": _GRANULARITY,
        },
    },
    {
        "name": "ergo_chat_history_open_link",
        "description": (
            "Open a link to a chat message that someone pasted "
            "(https://<host>/s/<chat id>#m-<line>, or just the chat id): shows "
            "that message with a few around it. Without #m-<line>, the chat's "
            "latest messages."
        ),
        "parameters": {
            "link": {"type": "string", "required": True},
            "before": {"type": "integer", "required": False},
            "after": {"type": "integer", "required": False},
            "granularity": _GRANULARITY,
        },
    },
    {
        "name": "ergo_chat_history_by_date",
        "description": (
            "Read messages in a date range, oldest first, across all sources or "
            "one. Dates are ISO 8601 (2026-10-01 or 2026-10-01T14:00:00Z)."
        ),
        "parameters": {
            "since": {"type": "string", "required": False},
            "until": {"type": "string", "required": False},
            "source_id": _ANY_SOURCE,
            "limit": _LIMIT,
            "granularity": _GRANULARITY,
            "tags": _TAGS_FILTER,
        },
    },
    {
        "name": "ergo_chat_history_search",
        "description": (
            "Find messages containing all the given words (case-insensitive), "
            "searching full content including tool calls. Newest first, at most "
            "limit hits. Without source_id it searches every conversation you "
            "can read."
        ),
        "parameters": {
            "query": {"type": "string", "required": True},
            "source_id": _ANY_SOURCE,
            "since": {"type": "string", "required": False},
            "until": {"type": "string", "required": False},
            "limit": _LIMIT,
            "tags": _TAGS_FILTER,
        },
    },
    {
        "name": "ergo_chat_history_tags",
        "description": (
            "List message tag inventory, message counts, and last-used timestamps "
            "across all sources or one."
        ),
        "parameters": {
            "source_id": _ANY_SOURCE,
        },
    },
    {
        "name": "ergo_chat_history_by_tag",
        "description": (
            "Read conversational turns carrying a specific message tag slug (or "
            "alias), newest first, across all sources or one."
        ),
        "parameters": {
            "tag": {"type": "string", "required": True},
            "source_id": _ANY_SOURCE,
            "limit": _LIMIT,
        },
    },
]
TOOL_NAMES = {tool["name"] for tool in TOOLS}

_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
LINK = re.compile(
    rf"(?:/s/|session:|^)({_UUID})(?:[/?][^#\s]*)?(?:#m-(\d+))?", re.ASCII
)


def parse_link(link: str) -> tuple[str, int | None]:
    """(session id, line or None) from ``https://host/s/<id>#m-<line>``,
    ``session:<id>`` or a bare id."""
    match = LINK.search(link.strip())
    if match is None:
        msg = (
            f"Not a chat link: {link!r} (expected https://<host>/s/<chat id>#m-<line>)"
        )
        raise ValueError(msg)
    line = match.group(2)
    return match.group(1).lower(), int(line) if line is not None else None


def _parse_date(value: str | None, *, end: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        msg = f"Invalid date {value!r}; use ISO 8601 like 2026-10-01T14:00:00Z"
        raise ValueError(msg) from None
    if end and len(value) == len("2026-10-01"):
        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _limit(arguments: dict, default: int = DEFAULT_LIMIT) -> int:
    value = arguments.get("limit") or default
    return max(1, min(int(value), MAX_LIMIT))


def _offset(arguments: dict) -> int:
    return max(0, int(arguments.get("offset") or 0))


def source_owner(source: MessageSource) -> str:
    """The bot a source's chat belongs to ("" for files and botless chats)."""
    session = getattr(source, "session", None)
    return str(getattr(session, "bot_name", "") or "")


class MessageHistoryToolkit(Toolkit):
    def __init__(  # noqa: PLR0913
        self,
        sources: list[MessageSource],
        *,
        default_granularity: Granularity | str = Granularity.CONVERSATION,
        source_loader: Callable[[], list[MessageSource]] | None = None,
        link_loader: Callable[[str], MessageSource | None] | None = None,
        scope_note: str = "",
        tag_catalog: MessageTagCatalog | None = None,
    ):
        self.sources: dict[str, MessageSource] = {}
        # Why only these sources are readable and where to look instead
        # (a restricted actor's turn); added to the overview and to the
        # error for a chat that is not among them.
        self.scope_note = scope_note
        self.tag_catalog = tag_catalog
        for source in sources:
            self.add_source(source)
        self.default_granularity = Granularity.parse(default_granularity)
        # Called before each tool call to pick up sources created since,
        # e.g. new threads of a bot.
        self.source_loader = source_loader
        # Resolves a linked session id that isn't a source yet (None: not readable).
        self.link_loader = link_loader

    def _load_sources(self) -> None:
        if self.source_loader is None:
            return
        for source in self.source_loader():
            if source.source_id not in self.sources:
                self.add_source(source)

    def add_source(self, source: MessageSource) -> None:
        self.sources[source.source_id] = source

    # -- Toolkit protocol ---------------------------------------------------

    def has_tool(self, tool_name: str) -> bool:
        return tool_name in TOOL_NAMES

    def get_tools_schema(self, adapter: ToolAdapter) -> list[dict]:
        from django_ergo.tool_config import ToolConfig

        return [
            adapter.to_engine_schema(
                ToolConfig(
                    name=tool["name"],
                    description=tool["description"],
                    parameters=tool["parameters"],
                    readonly=True,
                )
            )
            for tool in TOOLS
        ]

    def render_overview(self) -> str:
        self._load_sources()
        return (
            "You can read and search earlier messages with the history_* tools. "
            "Messages are shown as [source L<line> <timestamp> ROLE]; pass those "
            "line numbers and timestamps back to page further. When someone pastes "
            "a chat link (.../s/<chat id>#m-<line>), open it with "
            "ergo_chat_history_open_link.\n"
            + (f"{self.scope_note}\n" if self.scope_note else "")
            + self._sources({})
        )

    def execute_tool(self, tool_name: str, arguments: dict) -> str:
        self._load_sources()
        handler = getattr(
            self, f"_{tool_name.removeprefix('ergo_chat_history_')}", None
        )
        if tool_name not in TOOL_NAMES or handler is None:
            msg = f"Unknown tool: {tool_name}"
            raise ValueError(msg)
        return handler(arguments or {})

    # -- helpers ------------------------------------------------------------
    def _session_source(self, session_id: str) -> MessageSource:
        source_id = f"session:{session_id}"
        source = self.sources.get(source_id)
        if source is None and self.link_loader is not None:
            source = self.link_loader(session_id)
            if source is not None:
                self.add_source(source)
                source = self.sources.get(source_id)
        if source is None:
            msg = f"Chat {session_id} isn't one you can read here"
            msg += f". {self.scope_note}" if self.scope_note else ""
            raise ValueError(msg)
        return source

    def _source(self, arguments: dict) -> MessageSource:
        source_id = arguments.get("source_id")
        if not source_id:
            if len(self.sources) == 1:
                source = next(iter(self.sources.values()))
            else:
                msg = (
                    "source_id is required; call ergo_chat_history_sources to list them"
                )
                raise ValueError(msg)
        else:
            source = self.sources.get(source_id)
            if source is None and LINK.search(str(source_id).strip()):
                session_id, _ = parse_link(str(source_id))
                source = self._session_source(session_id)
            if source is None:
                msg = f"Unknown source {source_id!r}; call ergo_chat_history_sources to list them"
                msg += f". {self.scope_note}" if self.scope_note else ""
                raise ValueError(msg)
        if isinstance(source, SessionSource):
            source.refresh()  # live sessions keep growing
        return source

    def _all_sources(self, arguments: dict) -> list[MessageSource]:
        if arguments.get("source_id"):
            return [self._source(arguments)]
        for source in self.sources.values():
            if isinstance(source, SessionSource):
                source.refresh()
        return list(self.sources.values())

    def _granularity(self, arguments: dict) -> Granularity:
        return Granularity.parse(
            arguments.get("granularity") or self.default_granularity
        )

    def _normalize_tags(self, raw_tags) -> list[str]:
        if raw_tags is None or raw_tags in ("", []):
            return []
        if isinstance(raw_tags, str):
            items = [part.strip() for part in raw_tags.split(",") if part.strip()]
        else:
            items = [str(part).strip() for part in raw_tags if str(part).strip()]
        if not items:
            return []
        if self.tag_catalog:
            return self.tag_catalog.normalize_many(items)
        seen: set[str] = set()
        out: list[str] = []
        for item in items:
            slug = validate_key(item)
            if slug not in seen:
                seen.add(slug)
                out.append(slug)
        return out

    @staticmethod
    def _matches_tags(message: HistoryMessage, wanted_tags: list[str]) -> bool:
        if not wanted_tags:
            return True
        msg_tags = set(getattr(message, "tags", None) or ())
        return bool(msg_tags & set(wanted_tags))

    def _render(
        self,
        messages: list[HistoryMessage],
        granularity: Granularity,
        *,
        include_source: bool,
    ) -> str:
        if not messages:
            return "(no messages)"
        return "\n".join(
            render_message(m, granularity, include_source=include_source)
            for m in messages
        )

    # -- tools --------------------------------------------------------------

    def _sources(self, arguments: dict) -> str:
        if not self.sources:
            return "No history sources."
        query = str(arguments.get("query") or "").strip().lower()
        limit = _limit(arguments, SOURCES_LIMIT)
        offset = _offset(arguments)
        sources = [
            source
            for source in self.sources.values()
            if not query or query in str(source.title).lower()
        ]
        if not sources:
            return f"No history sources match {query!r}."
        for source in sources:
            if isinstance(source, SessionSource):
                source.refresh()
        infos = [(source, source.info()) for source in sources]
        oldest = datetime.min.replace(tzinfo=UTC)
        infos.sort(key=lambda pair: pair[1].last_timestamp or oldest, reverse=True)
        page = infos[offset : offset + limit]
        lines = []
        for source, info in page:
            span = ""
            if info.first_timestamp:
                span = (
                    f", {info.first_timestamp.isoformat(timespec='seconds')} to "
                    f"{info.last_timestamp.isoformat(timespec='seconds')}"
                )
            owner = source_owner(source)
            bot = f" [bot {owner}]" if owner else ""
            lines.append(
                f"- {info.source_id} ({info.kind}){bot}: {info.title}; "
                f"{info.message_count} messages{span}"
            )
        matching = f" matching {query!r}" if query else ""
        header = (
            f"History sources{matching} ({len(infos)} total, newest first"
            + (f"; {offset + 1}-{offset + len(page)}" if page else "; none here")
            + "):"
        )
        body = header + "\n" + "\n".join(lines)
        if offset + len(page) < len(infos):
            body += f"\nMore: ergo_chat_history_sources offset={offset + len(page)}" + (
                f" query={query!r}" if query else ""
            )
        return body

    def _read(self, arguments: dict) -> str:
        source = self._source(arguments)
        granularity = self._granularity(arguments)
        limit = _limit(arguments)
        start = arguments.get("start_line")
        end = arguments.get("end_line")
        source_arg = (
            f" source_id={source.info().source_id}" if len(self.sources) > 1 else ""
        )
        visible = [m for m in source.messages() if is_visible(m, granularity)]

        if start is None and end is not None:
            before = [m for m in visible if m.line < int(end)]
            page = before[-limit:]
            notes = []
            if len(before) > len(page):
                notes.append(
                    f"Earlier: ergo_chat_history_read end_line={page[0].line}{source_arg}"
                )
        else:
            after = [
                m
                for m in visible
                if (start is None or m.line >= int(start))
                and (end is None or m.line <= int(end))
            ]
            page = after[:limit]
            notes = []
            if len(after) > len(page):
                notes.append(
                    f"More: ergo_chat_history_read start_line={after[len(page)].line}{source_arg}"
                )
        body = self._render(page, granularity, include_source=len(self.sources) > 1)
        return "\n".join([body, *notes])

    def _tail(self, arguments: dict) -> str:
        source = self._source(arguments)
        granularity = self._granularity(arguments)
        wanted_tags = self._normalize_tags(arguments.get("tags"))
        limit = _limit(arguments, default=15)
        visible = [
            m
            for m in source.messages()
            if is_visible(m, granularity) and self._matches_tags(m, wanted_tags)
        ]
        page = visible[-limit:]
        body = self._render(page, granularity, include_source=len(self.sources) > 1)
        if not wanted_tags and len(visible) > len(page):
            source_arg = (
                f" source_id={source.info().source_id}" if len(self.sources) > 1 else ""
            )
            body += (
                f"\nEarlier: ergo_chat_history_read end_line={page[0].line}{source_arg}"
            )
        return body

    def _around(self, arguments: dict) -> str:
        source = self._source(arguments)
        granularity = self._granularity(arguments)
        line = int(arguments["line"])
        before = int(5 if arguments.get("before") is None else arguments["before"])
        after = int(5 if arguments.get("after") is None else arguments["after"])
        messages = source.messages()
        visible = [m for m in messages if is_visible(m, granularity) or m.line == line]
        index = next((i for i, m in enumerate(visible) if m.line >= line), None)
        if index is None:
            msg = f"No message at or after line {line}"
            raise ValueError(msg)
        page = visible[max(index - before, 0) : index + after + 1]
        return self._render(page, granularity, include_source=len(self.sources) > 1)

    def _open_link(self, arguments: dict) -> str:
        session_id, line = parse_link(str(arguments.get("link") or ""))
        source = self._session_source(session_id)
        source_id = source.source_id
        if isinstance(source, SessionSource):
            source.refresh()
        granularity = self._granularity(arguments)
        visible = [
            m for m in source.messages() if is_visible(m, granularity) or m.line == line
        ]
        header = f"{source.title} ({source_id})"
        if line is None:
            page = visible[-15:]
            return f"{header}, latest messages:\n" + self._render(
                page, granularity, include_source=False
            )
        before = int(2 if arguments.get("before") is None else arguments["before"])
        after = int(5 if arguments.get("after") is None else arguments["after"])
        index = next((i for i, m in enumerate(visible) if m.line >= line), None)
        if index is None:
            msg = f"{header} has no message at line {line}"
            raise ValueError(msg)
        page = visible[max(index - before, 0) : index + after + 1]
        found = visible[index].line
        note = (
            f"linked message L{line}"
            if found == line
            else f"no message at L{line}; the next one is L{found}"
        )
        body = self._render(page, granularity, include_source=False)
        return (
            f"{header}, {note}:\n{body}\n"
            f"More: ergo_chat_history_read source_id={source_id} start_line=..."
        )

    def _by_date(self, arguments: dict) -> str:
        granularity = self._granularity(arguments)
        wanted_tags = self._normalize_tags(arguments.get("tags"))
        since = _parse_date(arguments.get("since"))
        until = _parse_date(arguments.get("until"), end=True)
        limit = _limit(arguments)
        matches = [
            m
            for source in self._all_sources(arguments)
            for m in source.messages()
            if m.timestamp
            and (since is None or m.timestamp >= since)
            and (until is None or m.timestamp <= until)
            and is_visible(m, granularity)
            and self._matches_tags(m, wanted_tags)
        ]
        matches.sort(key=lambda m: (m.timestamp, m.source_id, m.line))
        page = matches[:limit]
        body = self._render(page, granularity, include_source=True)
        if len(matches) > len(page):
            next_since = matches[len(page)].timestamp.isoformat()
            body += f"\nMore: ergo_chat_history_by_date since={next_since}"
        return body

    @staticmethod
    def _format_search_hit(message, text: str, position: int) -> str:
        start = max(position - SNIPPET_CHARS // 3, 0)
        snippet = text[start : start + SNIPPET_CHARS].replace("\n", " ")
        prefix = "..." if start else ""
        stamp = (
            message.timestamp.isoformat(timespec="seconds")
            if message.timestamp
            else "-"
        )
        return (
            f"[{message.source_id} L{message.line} {stamp} "
            f"{message.role_label()}] {prefix}{snippet}"
        )

    def _search(self, arguments: dict) -> str:
        terms = [t.lower() for t in str(arguments["query"]).split() if t]
        if not terms:
            msg = "query is empty"
            raise ValueError(msg)
        wanted_tags = self._normalize_tags(arguments.get("tags"))
        since = _parse_date(arguments.get("since"))
        until = _parse_date(arguments.get("until"), end=True)
        limit = _limit(arguments)
        hits = []
        for source in self._all_sources(arguments):
            for message in source.messages():
                if not self._matches_tags(message, wanted_tags):
                    continue
                if since and (not message.timestamp or message.timestamp < since):
                    continue
                if until and (not message.timestamp or message.timestamp > until):
                    continue
                text = message.searchable_text()
                lowered = text.lower()
                if all(term in lowered for term in terms):
                    hits.append((message, text, lowered.index(terms[0])))
        if not hits:
            return "(no matches)"
        min_dt = datetime.min.replace(tzinfo=UTC)
        hits.sort(key=lambda h: (h[0].timestamp or min_dt, h[0].line), reverse=True)
        lines = [
            self._format_search_hit(message, text, position)
            for message, text, position in hits[:limit]
        ]
        more = len(hits) - len(lines)
        if more > 0:
            lines.append(f"({more} more matches; narrow the query or dates)")
        lines.append(
            "Expand a hit with ergo_chat_history_around source_id=... line=..."
        )
        return "\n".join(lines)

    def _collect_tag_stats(
        self, arguments: dict
    ) -> tuple[dict[str, int], dict[str, datetime | None]]:
        counts: dict[str, int] = {}
        last_used: dict[str, datetime | None] = {}
        for source in self._all_sources(arguments):
            for message in source.messages():
                if not is_visible(message, Granularity.CONVERSATION):
                    continue
                for raw_tag in getattr(message, "tags", None) or ():
                    tag = str(raw_tag).strip()
                    if not tag:
                        continue
                    counts[tag] = counts.get(tag, 0) + 1
                    ts = message.timestamp
                    prev = last_used.get(tag)
                    if ts is not None and (prev is None or ts > prev):
                        last_used[tag] = ts
        return counts, last_used

    def _tags(self, arguments: dict) -> str:
        counts, last_used = self._collect_tag_stats(arguments)
        ordered_slugs: list[str] = []
        if self.tag_catalog:
            ordered_slugs.extend(item.slug for item in self.tag_catalog)
        ordered_slugs.extend(
            slug for slug in sorted(counts) if slug not in ordered_slugs
        )
        if not ordered_slugs:
            return "(no message tags)"

        lines: list[str] = []
        for slug in ordered_slugs:
            count = counts.get(slug, 0)
            ts = last_used.get(slug)
            last_str = ts.isoformat(timespec="seconds") if ts else "-"
            meta = self.tag_catalog.get(slug) if self.tag_catalog else None
            if meta is None:
                lines.append(f"- {slug}: {count} messages, last_used={last_str}")
                continue
            icon = f"{meta.icon} " if meta.icon else ""
            aliases = f" (aliases: {', '.join(meta.aliases)})" if meta.aliases else ""
            lines.append(
                f"- {slug} [{icon}{meta.label}]{aliases}: {count} messages, "
                f"last_used={last_str} — {meta.description}"
            )
        return "\n".join(lines)

    def _by_tag(self, arguments: dict) -> str:
        raw_tag = str(arguments.get("tag") or "").strip()
        if not raw_tag:
            msg = "tag is required"
            raise ValueError(msg)
        slug = self._normalize_tags([raw_tag])[0]
        limit = _limit(arguments)
        matches = [
            m
            for source in self._all_sources(arguments)
            for m in source.messages()
            if is_visible(m, Granularity.CONVERSATION) and self._matches_tags(m, [slug])
        ]
        if not matches:
            return f"(no messages tagged {slug!r})"
        min_dt = datetime.min.replace(tzinfo=UTC)
        matches.sort(key=lambda m: (m.timestamp or min_dt, m.line), reverse=True)
        page = matches[:limit]
        page.reverse()
        meta = self.tag_catalog.get(slug) if self.tag_catalog else None
        header = (
            f"Messages tagged {slug}"
            + (f" ({meta.icon} {meta.label})".replace("( ", "(") if meta else "")
            + f" ({len(page)} of {len(matches)}):"
        )
        body = self._render(page, Granularity.CONVERSATION, include_source=True)
        return f"{header}\n{body}"
