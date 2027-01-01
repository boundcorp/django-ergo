"""Request and response schemas for the bots API."""

from __future__ import annotations

from typing import Literal

from ergonaut.api import bots as _facade


class ChatOut(_facade.Schema):
    name: str  # "main" or a named chat from bot.yaml
    description: str
    session_id: str | None  # None until the user first opens it


class MessageTagDefOut(_facade.Schema):
    slug: str
    label: str
    description: str
    icon: str = ""
    aliases: list[str] = []


class MessageTagOut(_facade.Schema):
    key: str
    value: str = ""
    tag: str
    source: str
    confidence: float | None = None
    actor: str = ""
    reason: str = ""
    created_at: _facade.datetime


class MessageTagsOut(_facade.Schema):
    session_id: str
    line: int
    tags: list[str]
    entries: list[MessageTagOut]


class BotMessageTagsOut(_facade.Schema):
    message_tags: list[MessageTagDefOut] = []
    message_tagging_enabled: bool = True


class SessionMessageTagInventoryOut(_facade.Schema):
    slug: str
    label: str
    description: str = ""
    icon: str = ""
    aliases: list[str] = []
    count: int = 0
    last_used: _facade.datetime | None = None


class BotOut(_facade.Schema):
    name: str
    description: str
    icon: str = ""  # bot.yaml icon: an emoji; "" = the app's default
    color: str = ""  # bot.yaml color: a palette name or hex; "" = the app's default
    orchestration: bool
    knowledge: bool
    parent: str
    root_session_id: str | None  # the main chat's session (name kept for clients)
    chats: list[ChatOut] = []
    message_tags: list[MessageTagDefOut] = []
    message_tagging_enabled: bool = True


class ToolOut(_facade.Schema):
    name: str
    description: str
    requires_approval: bool


class SkillOut(_facade.Schema):
    name: str
    description: str
    body: str
    source: str = ""
    tools: list[ToolOut] = []
    always_in: list[str] = []  # chats (and "threads") that load it from the start


class TagValueHintOut(_facade.Schema):
    value: str
    description: str = ""


class TagKeyHintOut(_facade.Schema):
    key: str
    description: str = ""
    exclusive: bool = False
    open: bool | None = None
    values: list[TagValueHintOut] = []


class TagHintsOut(_facade.Schema):
    strict: bool = False
    keys: list[TagKeyHintOut] = []


class ThreadTagOut(_facade.Schema):
    key: str
    value: str = ""
    tag: str
    source: str
    actor: str = ""
    reason: str = ""
    created_at: _facade.datetime


class SessionTagsOut(_facade.Schema):
    id: str
    tags: list[str]
    entries: list[ThreadTagOut]


class BotDetailOut(BotOut):
    engine: str
    model: str
    timezone: str
    folder: str
    instructions: str
    plugins: list[str]
    tools: list[ToolOut]
    skills: list[SkillOut]
    manages_repo: bool = False  # has bot_management: show the Changes section
    schedules: list[dict] = []
    jobs: list[dict] = []
    tables: list[dict] = []
    pages: list[dict] = []
    tags: TagHintsOut = TagHintsOut()
    message_tags: list[MessageTagDefOut] = []
    message_tagging_enabled: bool = True


class SessionOut(_facade.Schema):
    id: str
    bot: str
    title: str
    role: str
    parent_id: str | None
    started_by: str = ""  # another bot's chat that started this thread, e.g. "boundcorp · Main"
    started_by_id: str | None = None
    status: str
    username: str
    created_at: _facade.datetime
    updated_at: _facade.datetime
    open_in: int = 0  # delegated requests this session is still answering
    open_out: int = 0  # requests it sent that are still unanswered
    busy: bool = False  # a turn is running in it right now
    unread: bool = False  # a reply came after its owner last opened it
    attention: bool = False  # the latest turn waits on the user (approval, question, failure)
    attention_items: list[dict] = []
    attention_blocking_count: int = 0
    attention_advisory_count: int = 0
    engine_type: str = ""  # openai, claude or google: the engine its latest turn ran on
    model: str = ""  # the provider/model picked for this chat ("" = the bot's default)
    effort: str = ""  # reasoning effort picked for this chat ("" = the default, medium)
    # Set when a bot resolved the thread (ergo_thread_resolve): who, and a one-line summary.
    resolved_by: str = ""
    resolved_summary: str = ""
    # Threads by status (Sidebar, Threads page): which group it sits in, why it waits,
    # the bot's one-line status from its latest reply, and what it has going.
    bucket: str = ""  # waiting, working, review (idle with an open PR), idle or resolved
    waiting_for: str = ""  # approval, question, failure or blocked (a chat it waits on needs an approval)
    status_line: str = ""
    pinned: bool = False
    is_permanent: bool = False
    reply_updates: bool = True  # owners can turn off in-place replies per chat
    last_activity: _facade.datetime | None = None  # when its latest turn moved
    workers_running: int = 0
    workers_total: int = 0
    prs: list[dict] = []
    tags: list[str] = []
    message_tagging_enabled: bool = True
    # Model pools (django_ergo.bots.pools): this chat's own pool ("" = the user's
    # default or preferred order), its last routed pool/route, and the refusal
    # it is stopped on (pool exhausted, budget, ...), with the next choices.
    pool: str = ""
    pool_version: int = 0  # the override's version, sent back when switching
    pool_rolled_from: str = ""  # set when a rollover moved this chat's pool
    pool_route: dict = {}
    pool_refusal: dict | None = None


class SessionSearchOut(_facade.Schema):
    id: str
    title: str
    bot: str
    resolved: bool
    last_activity: _facade.datetime
    snippet: str
    line: int | None


class RequestOut(_facade.Schema):
    id: str
    direction: str  # "in": sent to this session; "out": sent by it
    other_session_id: str | None
    other: str
    text: str
    status: str
    reply: str
    approvals: list[dict] = []  # "out", waiting: the tool calls the other chat waits for the user to approve
    approval_call_id: str | None = None
    created_at: _facade.datetime
    updated_at: _facade.datetime


class MessageOut(_facade.Schema):
    line: int
    role: str
    blocks: list[dict]
    timestamp: _facade.datetime | None
    author: dict
    provenance: dict
    tags: list[str] = []


class CallOut(_facade.Schema):
    id: str
    kind: str
    status: str
    request: str
    response: _facade.Any
    error: str
    first_sequence: int | None
    last_sequence: int | None
    model_name: str
    input_tokens: int
    output_tokens: int
    turns_used: int
    pending_approvals: list[dict]
    tools: list[str]
    created_at: _facade.datetime
    # A failure in plain words, and what to do about it ("" when the call didn't fail).
    error_summary: str = ""
    error_hint: str = ""
    dismissed: bool = False  # the user dismissed this failure
    context: dict | None = None


class CallDetailOut(CallOut):
    system_prompt: str
    transcript: list
    metadata: dict


class SessionDetailOut(_facade.Schema):
    session: SessionOut
    debug_shortcut: bool
    messages: list[MessageOut]
    calls: list[CallOut]
    compactions: list[dict] = []
    requests: list[RequestOut] = []
    workers: list[dict] = []
    # The chat's todo list (django_ergo.bots.todos): [{content, status}].
    todos: list[dict] = []
    # Self-wakes the bot scheduled here (django_ergo.bots.wakes): [{id, due_at, note, chain, status}].
    wakes: list[dict] = []
    recurring_wakes: list[dict] = []
    # Messages sent while a turn runs that the model hasn't taken yet (they can be unsent).
    inbox: list[dict] = []
    # Paging: the first line returned, and whether older messages exist (ask with before=first_line).
    first_line: int | None = None
    has_more: bool = False
    message_count: int = 0  # in the whole session, not just this page
    # Requests this chat sent to other chats, newest first, for thread cards (sent_out).
    sent: list[dict] = []
    # Pull requests reported in this chat (django_ergo.conversation.links).
    prs: list[dict] = []
    # For an Auto chat whose last turn a provider refused at its limit: another
    # model in its tier to retry on (Resume with ?model=). Never used on its own.
    retry_model: str = ""


class NewThreadIn(_facade.Schema):
    title: str = ""
    # The first message, when the thread starts from a prompt: the thread gets a provisional
    # title from it now and a generated one (new_thread_metadata) a moment later.
    message: str = ""
    model: str = ""  # a provider/model from providers.yaml ("" = the bot's default)


class ModelIn(_facade.Schema):
    model: str = ""  # "" goes back to the bot's default


class EffortIn(_facade.Schema):
    effort: str = ""  # low, medium, high or xhigh; "" goes back to the default (medium)


class MessageIn(_facade.Schema):
    text: str
    # Files already uploaded to the session, to send with this message so
    # the model sees them (images and PDFs natively).
    attachment_ids: list[str] = []
    # "send" steers a running turn (or starts one); "interrupt" stops the running
    # turn first, so the message starts the next one.
    mode: Literal["send", "interrupt"] = "send"
    # Active Tag Lens slugs: stamped synchronously on the human message (source='lens')
    # and used to scope context loading for this turn.
    active_tag_scope: list[str] = []


class ApprovalIn(_facade.Schema):
    approve: bool = False
    # The tool calls the user was shown; if the turn now waits on others, nothing runs.
    approval_ids: list[str] | None = None
    # Or one answer per waiting tool call, by id, in place of ``approve``/``approval_ids``.
    decisions: dict[str, bool] | None = None
    # Exact batch rendered to the approver, not merely its reusable tool IDs.
    shown_approvals: list[dict] | None = None
    shown_call_id: str | None = None


class RevalidatePendingIn(_facade.Schema):
    call_id: str
    shown_approvals: list[dict]


class TurnOut(_facade.Schema):
    context: dict | None = None
    session_id: str
    call_id: str | None
    type: str | None
    text: str
    suggestions: list[str]
    approvals: list[dict]
    error: str
    queued: bool = False  # a worker runs the turn; follow it over /events


class SpokeReportIn(_facade.Schema):
    repo: str
    summary: str
    tags: list[str] = []
    branch: str = ""
    default_branch: str = ""
    repo_root: str = ""
    bot: str = ""
    title: str = ""
    session_id: _facade.uuid.UUID | None = None
    status: Literal["active", "completed"] = "active"
    pr_url: str = ""
    source: str = "antigravity-desktop"

    @_facade.field_validator("summary")
    @classmethod
    def nonempty_summary(cls, value):
        if not value.strip():
            raise ValueError("summary must not be empty")
        return value.strip()


class RecurringWakeControlIn(_facade.Schema):
    action: Literal["pause", "resume", "cancel"]


class RoutingIn(_facade.Schema):
    text: str


class RenameSessionIn(_facade.Schema):
    title: str

    @_facade.field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        value = "".join(c for c in value if _facade.unicodedata.category(c) not in {"Cc", "Zl", "Zp"}).strip()
        if not value or len(value) > 200:
            raise ValueError("Title must contain 1 to 200 characters")
        return value


class PermanentSessionIn(_facade.Schema):
    is_permanent: bool


class ReplyUpdatesIn(_facade.Schema):
    enabled: bool


class PinSessionIn(_facade.Schema):
    pinned: bool = True


class SetTagsIn(_facade.Schema):
    tags: list[str]


class PatchTagsIn(_facade.Schema):
    add: list[str] = []
    remove: list[str] = []
    reason: str = ""


class MessageTaggingIn(_facade.Schema):
    enabled: bool


class SetMessageTagsIn(_facade.Schema):
    tags: list[str]


class PatchMessageTagsIn(_facade.Schema):
    add: list[str] = []
    remove: list[str] = []
    reason: str = ""


class KBArticleOut(_facade.Schema):
    path: str
    title: str
    root: bool = False


class KBOut(_facade.Schema):
    id: str
    name: str
    kind: str
    location: str
    articles: list[KBArticleOut]


class KBArticleDetailOut(_facade.Schema):
    path: str
    title: str
    body: str


class AttachmentOut(_facade.Schema):
    id: str
    filename: str
    media_type: str
    kind: str
    size: int | None
    source: str
    message_sequence: int | None
    pinned: bool = False
    view: str = ""  # how the viewer shows it (django_ergo.bots.pages.view_kind); "" = download
    created_at: _facade.datetime
    updated_at: _facade.datetime
    archived_at: _facade.datetime | None = None  # archived by the bot (ergo_attachments_archive)
    link: dict | None = None  # a pull request (django_ergo.conversation.links.pull_request_out)
    thumbnail: str = ""  # a small preview's URL, for images
    # Shared with this chat by a message from another chat (it stays in that chat):
    # {"session_id", "label", "message_id", "shared_at"}.
    shared_from: dict | None = None


class PageActionIn(_facade.Schema):
    args: _facade.Any = None  # the action's arguments (an object)
    page: str = ""  # the page it was called from: a bot-folder path, or a chat file's id
    session_id: str | None = None  # the chat the page was opened from
    approval: str = ""  # the token from an earlier needs_approval answer for these arguments


class PinIn(_facade.Schema):
    pinned: bool = True
    title: str | None = None  # the pin's label ("" clears it: the file name)
    icon: str | None = None  # an emoji ("" clears it: an icon for the file type)


class PullRequestOut(_facade.Schema):
    number: int
    title: str
    url: str
    branch: str
    author: str
    created_at: str
    body: str
    additions: int = 0
    deletions: int = 0
    changed_files: int = 0


class ChangesOut(_facade.Schema):
    managed_by: str
    repo: str
    mode: str
    draft_diff: str
    pull_requests: list[PullRequestOut]
    error: str = ""


__all__ = [
    "ChatOut",
    "MessageTagDefOut",
    "MessageTagOut",
    "MessageTagsOut",
    "BotMessageTagsOut",
    "SessionMessageTagInventoryOut",
    "BotOut",
    "ToolOut",
    "SkillOut",
    "TagValueHintOut",
    "TagKeyHintOut",
    "TagHintsOut",
    "ThreadTagOut",
    "SessionTagsOut",
    "BotDetailOut",
    "SessionOut",
    "SessionSearchOut",
    "RequestOut",
    "MessageOut",
    "CallOut",
    "CallDetailOut",
    "SessionDetailOut",
    "NewThreadIn",
    "ModelIn",
    "EffortIn",
    "MessageIn",
    "ApprovalIn",
    "RevalidatePendingIn",
    "TurnOut",
    "SpokeReportIn",
    "RecurringWakeControlIn",
    "RoutingIn",
    "RenameSessionIn",
    "PermanentSessionIn",
    "ReplyUpdatesIn",
    "PinSessionIn",
    "SetTagsIn",
    "PatchTagsIn",
    "MessageTaggingIn",
    "SetMessageTagsIn",
    "PatchMessageTagsIn",
    "KBArticleOut",
    "KBOut",
    "KBArticleDetailOut",
    "AttachmentOut",
    "PageActionIn",
    "PinIn",
    "PullRequestOut",
    "ChangesOut",
]
