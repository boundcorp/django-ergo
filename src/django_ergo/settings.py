"""
Settings for django-ergo are all namespaced in the
DJANGO_ERGO setting. For example your project's
`settings.py` file might look like this:

DJANGO_ERGO = {
    "OPENAI_MODEL": "gpt-6-luna",
}

This module provides the `api_settings` object, that is used to access
django-ergo settings, checking for user settings first,
then falling back to the defaults.
"""

from django.conf import settings
from django.test.signals import setting_changed
from django.utils.module_loading import import_string

DEFAULTS = {
    "ADMISSION_DRAIN_ENABLED": False,
    "KNOWLEDGE_REPOSITORIES": {},
    # Opt in to content-free lifecycle observations. Disabled by default.
    "LIFECYCLE_EVENTS_ENABLED": False,
    # Opt in only to private InferenceRequest cost observations.
    "INFERENCE_COST_LEDGER_ENABLED": False,
    # OpenAI Configuration
    "OPENAI_API_KEY": None,  # Can be overridden by environment variable
    "OPENAI_MODEL": "gpt-6-luna",
    # Ignored by reasoning models (GPT-5, GPT-6, o-series), which reject it.
    "OPENAI_TEMPERATURE": 0.7,
    "OPENAI_MAX_TOKENS": None,
    "OPENAI_TIMEOUT": 30,
    # Conversation Runtime Configuration
    "CONVERSATION_ENGINE_TYPE": "openai",
    "CONVERSATION_TRANSPORT_TYPE": "api",
    "CONVERSATION_ENGINE_CONFIG": {},
    # Async callable (data: bytes, media_type: str, filename: str) -> str used to
    # transcribe audio attachments, e.g.
    # "django_ergo.conversation.attachments.openai_transcriber". None = no
    # transcription; engines without native audio input see a placeholder.
    "AUDIO_TRANSCRIBER": None,
    "VOICE_OPENAI_API_KEY_ENV": "",
    # Optional OpenAI-compatible/local Whisper base URL for audio transcription
    # (config presence enables it; empty uses the default OpenAI endpoint).
    "VOICE_TRANSCRIPTION_BASE_URL": "",
    "VOICE_TRANSCRIPTION_MAX_BYTES": 25 * 1000 * 1000,
    "VOICE_TRANSCRIPTION_MAX_COST_USD": 2.50,
    "VOICE_TRANSCRIPTION_DAILY_USD": None,
    # Host-wide OpenAI credential selector: the name of the environment
    # variable every OpenAI consumer without its own selector reads (default
    # engine, embeddings, voice, transcription). When set, a missing or empty
    # key refuses and the ambient OPENAI_API_KEY is never consulted. "" keeps
    # the legacy behaviour (OPENAI_API_KEY).
    "OPENAI_API_KEY_ENV": "",
    # Host-wide Gemini credential selector: the name of the environment
    # variable GoogleAPIEngine reads when its config has no api_key_env. When
    # set, a missing or empty key fails closed (AuthenticationError) and
    # ambient GEMINI_API_KEY / GOOGLE_API_KEY are never consulted. "" keeps
    # the legacy behaviour (GEMINI_API_KEY, then GOOGLE_API_KEY).
    "GEMINI_API_KEY_ENV": "",
    "DECISIONS_API_KEY": "",
    "GEMINI_WEEKLY_BUDGET_USD": "40",
    # Smart pre-wake worker liveness gate (enabled by default whenever a Decisions
    # provider is configured; emergency kill-switch only).
    "WAKE_LIVENESS_GATE_ENABLED": True,
    "WAKE_LIVENESS_MIN_CONFIDENCE": 0.80,
    "WAKE_LIVENESS_MAX_EXTENSIONS": 12,
    "WAKE_LIVENESS_MAX_WALL_CLOCK_SECONDS": 4 * 60 * 60,
    "WAKE_LIVENESS_DEFAULT_EXTENSION_SECONDS": 5 * 60,
    "WAKE_LIVENESS_DECISIONS_MODEL": "",
    # Host-wide Anthropic credential selector: the name of the environment
    # variable ClaudeAPIEngine reads when its config has no api_key_env. When
    # set, a missing or empty key fails closed (AuthenticationError) and
    # ambient ANTHROPIC_API_KEY is never consulted. "" keeps the legacy
    # behaviour (ANTHROPIC_API_KEY).
    "ANTHROPIC_API_KEY_ENV": "",
    # Images (sent with messages or returned by tools) each model call carries:
    # the latest N; older ones become a text placeholder. Images are downscaled
    # to IMAGE_MAX_SIDE pixels on the long side when Pillow is installed.
    "IMAGES_IN_CONTEXT": 2,
    "IMAGE_MAX_SIDE": 1024,
    # Large tool results (over 500 chars) each model call carries in full: the
    # latest N, plus older ones while the kept results fit the budget:
    # TOOL_RESULTS_TOKENS, else TOOL_RESULTS_CHARS_IN_CONTEXT chars, else 20%
    # of the engine's context window. Older ones become a short stub naming
    # the tool, so a long turn doesn't re-send every earlier dump. Stored
    # history keeps them all. None = send every result in full.
    "TOOL_RESULTS_IN_CONTEXT": 6,
    "TOOL_RESULTS_TOKENS": None,
    "TOOL_RESULTS_CHARS_IN_CONTEXT": None,
    # Older turns (all but the newest N) send long messages from other chats
    # and long tool call arguments cut to OLD_MESSAGE_CHARS, with a note on
    # where the rest is; a reply repeated as a turn's final text is sent once
    # (conversation.old_turns). Stored history keeps them all. None = off.
    "OLD_TURNS_IN_FULL": 3,
    "OLD_MESSAGE_CHARS": 1500,
    # Extra bot plugins by short name: {"name": "dotted.path.PluginClass"}.
    "BOT_PLUGINS": {},
    # Optional fire-and-forget retain dispatcher (bank, item). None uses a thread.
    "HINDSIGHT_RETAIN_RUNNER": None,
    # Skills from Ergo's skill library (bots/skill_library) that every bot
    # loaded from a folder gets. A bot opts out in bot.yaml with
    # skills: {exclude: [...]} or skills: {defaults: false}; a default skill
    # whose plugin settings clash with bot.yaml is left out with a warning.
    "DEFAULT_SKILLS": ["skillbuilder"],
    # Dotted path to a callable (candidates, usage, rules, current) -> candidate
    # that replaces the built-in tier routing policy (django_ergo.bots.routing).
    "MODEL_ROUTER": None,
    # The command that prints every subscription's usage windows as JSON
    # (bots.usage_sync), run by the Routing page's Refresh and the periodic sync.
    "USAGE_COMMAND": "omp usage --redact --json",
    "USAGE_TIMEOUT": 90,
    # Google Antigravity quota (bots.usage_sync, docs/antigravity.md): the command
    # that runs the official agy CLI's own usage report, e.g.
    # "env AGY_CLI_DISABLE_AUTO_UPDATE=true agy usage --json" (agy 1.5.22+), or
    # over ssh on the host agy is signed in on. Empty = never run agy. agy reads
    # its own login; Ergo never reads its token files.
    "AGY_USAGE_COMMAND": "",
    "AGY_USAGE_TIMEOUT": 45,
    # At most one agy usage call per this many seconds, however often syncs run.
    "AGY_USAGE_MIN_SECONDS": 10 * 60,
    # Read-only chat history MCP for Orca coding workers (bots.worker_chat_access).
    # Off: no token is minted and the MCP server refuses every call. See
    # docs/worker-tools.md. Never reads an agent's credential files.
    # WORKER_CHAT_TOOLS_URL is the Ergonaut endpoint the worker's stdio proxy posts
    # to. Empty means a worker host cannot be given a working server.
    "WORKER_CHAT_TOOLS_ENABLED": False,
    "WORKER_CHAT_TOOLS_TTL_SECONDS": 2 * 60 * 60,
    "WORKER_CHAT_TOOLS_URL": "",
    # The agy delegate engine (docs/agy-delegate-engine.md): agy runs a whole
    # bot turn with its own loop and calls the bot's tools over MCP. Off by
    # default; a bot also needs ``delegate: {enabled: true}`` and must be
    # owner-only. The command is the unmodified agy binary.
    "AGY_DELEGATE_ENABLED": False,
    "AGY_DELEGATE_COMMAND": "agy",
    # Optional SSH command prefix (e.g. ``ssh ... devbox``) so Ergonaut pods can
    # run the unmodified agy binary on the host where it is signed in without
    # copying credentials or depending on a shared home mount. Empty = local.
    "AGY_DELEGATE_SSH_COMMAND": "",
    # A delegated turn is refused when the antigravity usage account is older
    # than this, in error or halted, or any window is at least this full.
    "AGY_DELEGATE_USAGE_MAX_AGE_SECONDS": 15 * 60,
    "AGY_DELEGATE_HALT_USED_PERCENT": 90,
    "AGY_DELEGATE_APPROVAL_TTL_SECONDS": 60 * 60,
    "AGY_DELEGATE_WALL_CLOCK_WARNING_RATIO": 0.8,
    # Login observations older than three hourly checks cannot admit workers.
    "LOGIN_HEALTH_MAX_AGE_SECONDS": 3 * 60 * 60,
    # Callable(message_id) that delivers a bot-to-bot thread message, e.g. by
    # queueing a Celery task. None = deliver in a background thread.
    "THREAD_MESSAGE_RUNNER": None,
    # Callable(request_pk) that runs an admitted external service request's
    # turn (bots.service_intake). None = run it in a background thread.
    "SERVICE_REQUEST_RUNNER": None,
    # Callable(ToolContext) -> tool names a service turn is offered without loading
    # their skill (only within the skills its actor may use). None = none.
    "SERVICE_TURN_TOOLS": None,
    "THREAD_REPORTS_RECORD": True,
    # Finite per-thread recurring wakes (active, paused and blocked all count).
    "RECURRING_WAKE_MIN_INTERVAL_SECONDS": 60,
    "RECURRING_WAKE_MAX_PER_THREAD": 3,
    "RECURRING_WAKE_MAX_GLOBAL": 100,
    # Deploy watches (bots.live_watch): the roles whose running processes must all
    # report a revision before a chat is told it is live. Empty = the host doesn't
    # report its processes, and the ``deploys`` skill is off.
    "LIVE_ROLES": [],
    # Settle pending LiveWatch rows immediately when RuntimeReport readiness or
    # withdrawal makes a watched revision live, rather than waiting for beat poll.
    "LIVE_WATCH_EVENT_SETTLE": False,
    # A process report older than this stops counting (the process is gone).
    "LIVE_REPORT_STALE_SECONDS": 120,
    # How long a watch waits by default, and at most, before its "not live" event.
    "LIVE_WATCH_HOURS": 6,
    "LIVE_WATCH_MAX_HOURS": 48,
    # Callable(text) -> full commit SHA for a watch's revision (short SHAs, image
    # digests); raise ValueError when it can't. None = full 40-character SHAs only.
    "REVISION_RESOLVER": None,
    # Callable(target, revision) -> True/False/None: does ``revision`` contain
    # ``target``? None = can't tell now. Unset = only an exact match is live.
    "REVISION_ANCESTRY": None,
    # Callable(bot_name, task_name, args, kwargs) -> TaskHandle that runs a
    # @bot_task, e.g. on a Celery worker. None = a thread pool in this process.
    "BOT_TASK_RUNNER": None,
    # Callable(schedule_run_id) that carries out a due schedule run, e.g. by
    # queueing a Celery task. None = run it in the beat process.
    "SCHEDULE_RUNNER": None,
    # Runs a worker step later: runner(worker_id, delay_seconds) (bots.workers). Default: a thread.
    "WORKER_RUNNER": None,
    # Callable(session, delegated=True) -> TurnControl for turns that a thread message (another
    # bot, or a finished worker) starts, so the user can still steer or stop them. None = none.
    "TURN_CONTROL": None,
    # Callable(session_id) -> bool that asks a session's running turn to stop at its next
    # step, or ends its turn waiting for approval (returns whether there was one), for
    # ergo_thread_stop. None = can't stop turns.
    "TURN_STOPPER": None,
    # Async callable (session, run) that runs a turn a chat channel (Telegram) starts:
    # it awaits ``run(control)`` while holding the session's turn lock, so the
    # channel's turns and the app's take turns. None = an in-process lock, no control.
    "CHANNEL_TURN_RUNNER": None,
    # Callable(bot) -> [{repo, number, title, draft}]: the open pull requests shown in
    # orchestrating chats' "Bots and threads" block. None = gh CLI on bot.yaml's pull_requests.
    "OPEN_PRS": None,
    # Called with a session id when its workers change, to wake live views.
    "SESSION_NOTIFIER": None,
    # Public base URL that django_ergo.bots.urls is mounted at, e.g.
    # "https://bots.example.com/hooks". Plugins build their webhook URLs from
    # it; None = no public URL, so channels such as Telegram poll instead.
    "BOT_WEBHOOK_BASE_URL": None,
    # Characters of always-loaded text (instructions plus always_load skills'
    # bodies and every skill's description) above which a bot logs a warning at
    # load. Advisory only; 0 turns the check off.
    "BOT_INSTRUCTIONS_WARN_CHARS": 12000,
    # Extra or overriding model prices, USD per million tokens (see pricing.py)
    "MODEL_PRICES": {},
    # Name prefixes of environment variables that tools (ToolContext.secret) and
    # subprocesses (bash, local shell, CLI engines, Orca) never get, on top of
    # FIREWORKS_ (conversation.inference_policy). Can add, never remove.
    "PROTECTED_ENV_PREFIXES": [],
    # Django storage alias for private native coding-agent history. Configure an
    # S3/Garage-backed alias in deployment; default_storage is local in tests.
    "AGENT_HISTORY_STORAGE": "default",
    # Telemetry Configuration
    "TELEMETRY_ENABLED": False,
    "TELEMETRY_SERVICE_NAME": "django-ergo",
    "TELEMETRY_EXPORTER": "console",
    "TELEMETRY_OTLP_ENDPOINT": "http://localhost:4317",
    # Embedding Provider Configuration
    "EMBEDDING_PROVIDER": "django_ergo.embedding_providers.OpenAIEmbeddingProvider",
    "EMBEDDING_PROVIDER_CONFIG": {
        "model": "text-embedding-3-small",
        "api_key": None,  # Falls back to OPENAI_API_KEY env var
        "timeout": 30,
    },
}


# List of settings that may be in string import notation.
IMPORT_STRINGS = [
    "EMBEDDING_PROVIDER",  # Import embedding provider class
    "AUDIO_TRANSCRIBER",
    "THREAD_MESSAGE_RUNNER",
    "SERVICE_REQUEST_RUNNER",
    "SERVICE_TURN_TOOLS",
    "BOT_TASK_RUNNER",
    "SCHEDULE_RUNNER",
    "WORKER_RUNNER",
    "TURN_CONTROL",
    "TURN_STOPPER",
    "CHANNEL_TURN_RUNNER",
    "OPEN_PRS",
    "SESSION_NOTIFIER",
    "REVISION_RESOLVER",
    "REVISION_ANCESTRY",
]


# List of settings that have been removed
REMOVED_SETTINGS = [
    "REMOVED_SETTING",  # example only
]

SETTINGS_DOC = "TODO"  # TODO: Add link to documentation


def perform_import(val, setting_name):
    """
    If the given setting is a string import notation,
    then perform the necessary import or imports.
    """
    if val is None:
        return None
    if isinstance(val, str):
        return import_from_string(val, setting_name)
    if isinstance(val, (list, tuple)):  # noqa: UP038
        return [import_from_string(item, setting_name) for item in val]
    return val


def import_from_string(val, setting_name):
    """
    Attempt to import a class from a string representation.
    """
    try:
        return import_string(val)
    except ImportError as e:
        msg = f"Could not import '{val}' for API setting '{setting_name}'. {e.__class__.__name__}: {e}."
        raise ImportError(msg) from e


class APISettings:
    """
    A settings object that allows django-ergo settings to be
    accessed as properties. For example:

        from django_ergo.settings import api_settings
        print(api_settings.MY_MODEL)

    Any setting with string import paths will be automatically resolved
    and return the class, rather than the string literal.

    Note:
    This is an internal class that is only compatible with settings namespaced
    under the DJANGO_ERGO name. It is not intended to be used by
    3rd-party apps, and test helpers like `override_settings` may not work as
    expected.
    """

    def __init__(self, user_settings=None, defaults=None, import_strings=None):
        if user_settings:
            self._user_settings = self.__check_user_settings(user_settings)
        self.defaults = defaults or DEFAULTS
        self.import_strings = import_strings or IMPORT_STRINGS
        self._cached_attrs = set()

    @property
    def user_settings(self):
        if not hasattr(self, "_user_settings"):
            self._user_settings = getattr(settings, "DJANGO_ERGO", {})
        return self._user_settings

    def __getattr__(self, attr):
        if attr not in self.defaults:
            raise AttributeError("Invalid API setting: '%s'" % attr)  # noqa: UP031

        try:
            # Check if present in user settings
            val = self.user_settings[attr]
        except KeyError:
            # Fall back to defaults
            val = self.defaults[attr]

        # Coerce import strings into classes
        if attr in self.import_strings:
            val = perform_import(val, attr)

        # Cache the result
        self._cached_attrs.add(attr)
        setattr(self, attr, val)
        return val

    def __check_user_settings(self, user_settings):
        for setting in REMOVED_SETTINGS:
            if setting in user_settings:
                msg = f"The '{setting}' setting has been removed. Please refer to '{SETTINGS_DOC}' for available settings."
                raise RuntimeError(msg)
        return user_settings

    def reload(self):
        for attr in self._cached_attrs:
            delattr(self, attr)
        self._cached_attrs.clear()
        if hasattr(self, "_user_settings"):
            delattr(self, "_user_settings")


api_settings = APISettings(None, DEFAULTS, IMPORT_STRINGS)


def reload_api_settings(*args, **kwargs):
    setting = kwargs["setting"]
    if setting == "DJANGO_ERGO":
        api_settings.reload()


setting_changed.connect(reload_api_settings)
