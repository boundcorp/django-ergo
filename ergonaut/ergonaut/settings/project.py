import os
import sys
import tempfile

# A command run next to a live ``ergonaut up`` (``ergonaut manage shell``, ``ergonaut chat``)
# uses its database, broker and storage (see ergonaut.up.attach). It has to happen here:
# importing the ergonaut package loads these settings, before the CLI gets a chance, and
# without the broker every task (a bot's whole turn) would run inside the command.
# Never under pytest, so tests can't reach a running instance.
_argv0 = os.path.basename(sys.argv[0]) if sys.argv else ""
if sys.argv[1:2] not in (["up"], ["init"], ["remote"]) and _argv0 != "ergonaut-remote" and "pytest" not in sys.modules:
    from ergonaut.up import attach

    attach()


class Environments:
    PRODUCTION = "production"
    STAGING = "staging"
    DEVELOPMENT = "development"  # local development environment


def env_variable_truthy(key, default=""):
    return os.environ.get(key, default).lower().strip() in ["1", "true", "t", "y"]


ENVIRONMENT = os.environ.get("APP_ENV", Environments.DEVELOPMENT).lower()
BACKEND_PORT = int(os.environ.get("DEVELOP_BACKEND_PORT", 8000))
INGRESS_PORT = int(os.environ.get("DEVELOP_INGRESS_PORT", 8888))
DEBUG = os.environ.get("DJANGO_DEBUG", "") == "true"
HINDSIGHT_URL = os.environ.get("HINDSIGHT_URL", "")
HINDSIGHT_API_KEY = os.environ.get("HINDSIGHT_API_KEY", "")

# Analysis remains off until separately approved runtime acceptance.
from django_ergo.analysis.config import controller_key, enabled_value, retention_days

ERGO_ANALYSIS_ENABLED = enabled_value(os.environ.get("ERGO_ANALYSIS_ENABLED", "false"))
ERGO_ANALYSIS_CONTROLLER_URL = os.environ.get("ERGO_ANALYSIS_CONTROLLER_URL", "")
ERGO_ANALYSIS_CONTROLLER_KEY = controller_key(os.environ.get("ERGO_ANALYSIS_CONTROLLER_KEY", ""))
ERGO_ANALYSIS_CONTROLLER_CA_FILE = os.environ.get("ERGO_ANALYSIS_CONTROLLER_CA_FILE", "")
ERGO_ANALYSIS_RETENTION_DAYS = retention_days(os.environ.get("ERGO_ANALYSIS_RETENTION_DAYS", "30"))

# Composer voice transcription is opt-in and uses the existing OpenAI key.
VOICE_TRANSCRIPTION_ENABLED = env_variable_truthy("VOICE_TRANSCRIPTION_ENABLED")
VOICE_TRANSCRIPTION_PROVIDER = os.environ.get("VOICE_TRANSCRIPTION_PROVIDER", "openai")
VOICE_TRANSCRIPTION_MODEL = os.environ.get("VOICE_TRANSCRIPTION_MODEL", "gpt-transcribe")
VOICE_TRANSCRIPTION_MAX_DURATION = int(os.environ.get("VOICE_TRANSCRIPTION_MAX_DURATION", "3600"))
VOICE_TRANSCRIPTION_MAX_BYTES = int(os.environ.get("VOICE_TRANSCRIPTION_MAX_BYTES", str(180 * 1024 * 1024)))
ATTACHMENT_UPLOAD_MAX_BYTES = int(os.environ.get("ATTACHMENT_UPLOAD_MAX_BYTES", str(200 * 1024 * 1024)))
VOICE_TRANSCRIPTION_TIMEOUT = float(os.environ.get("VOICE_TRANSCRIPTION_TIMEOUT", "30"))
VOICE_TRANSCRIPTION_PER_MINUTE = int(os.environ.get("VOICE_TRANSCRIPTION_PER_MINUTE", "5"))
VOICE_TRANSCRIPTION_PER_DAY = int(os.environ.get("VOICE_TRANSCRIPTION_PER_DAY", "100"))

# Hosted realtime voice is independent of composer transcription and opt-in.
# REALTIME_VOICE_ENABLED is the kill switch (web and bridge read it at startup);
# REALTIME_VOICE_USERS lists the usernames (comma-separated, exact) who may use it.
# An empty list allows nobody.
REALTIME_VOICE_ENABLED = env_variable_truthy("REALTIME_VOICE_ENABLED")
REALTIME_VOICE_STANDBY_ENABLED = env_variable_truthy("REALTIME_VOICE_STANDBY_ENABLED")
REALTIME_VOICE_USERS = {name.strip() for name in os.environ.get("REALTIME_VOICE_USERS", "").split(",") if name.strip()}
REALTIME_VOICE_ROOM_PREFIX = os.environ.get("REALTIME_VOICE_ROOM_PREFIX", "voice-")
REALTIME_VOICE_AGENT_NAME = os.environ.get("REALTIME_VOICE_AGENT_NAME", "ergo-voice")
LIVEKIT_URL = os.environ.get("LIVEKIT_URL", "")
LIVEKIT_API_KEY = os.environ.get("LIVEKIT_API_KEY", "")
LIVEKIT_API_SECRET = os.environ.get("LIVEKIT_API_SECRET", "")
# Mode B TTS provider configuration (defaults to ElevenLabs Flash v2.5 using ELEVENLABS_API_KEY).
REALTIME_VOICE_TTS_PROVIDER = (
    os.environ.get("REALTIME_VOICE_TTS_PROVIDER", "elevenlabs").strip().lower() or "elevenlabs"
)
REALTIME_VOICE_TTS_MODEL = (
    os.environ.get("REALTIME_VOICE_TTS_MODEL", "eleven_flash_v2_5").strip() or "eleven_flash_v2_5"
)
REALTIME_VOICE_TTS_VOICE = (
    os.environ.get("REALTIME_VOICE_TTS_VOICE", "JBFqnCBsd6RMkjVDRZzb").strip() or "JBFqnCBsd6RMkjVDRZzb"
)
RUNPOD_ACCOUNTS_FILE = os.environ.get("RUNPOD_ACCOUNTS_FILE", "")
# Authenticated Studio-to-Ergonaut render bridge (docs/studio-render-bridge-contract.md).
# Fail-closed by default: disabled unless explicitly enabled with digest-only verifiers,
# direct-TLS listener, explicit bridge host allowlist, and server-owned account/project policy.
# Receiver stores ONLY SHA-256 verifiers (never the raw bearer token).
STORYTIME_RENDER_BRIDGE_ENABLED = env_variable_truthy("STORYTIME_RENDER_BRIDGE_ENABLED")
STORYTIME_RENDER_BRIDGE_SERVICE_ID = (
    os.environ.get("STORYTIME_RENDER_BRIDGE_SERVICE_ID", "storytime-studio").strip() or "storytime-studio"
)
STORYTIME_RENDER_BRIDGE_TOKEN_SHA256 = os.environ.get("STORYTIME_RENDER_BRIDGE_TOKEN_SHA256", "").strip()
STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT = os.environ.get("STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT", "").strip()
STORYTIME_RENDER_BRIDGE_REVOKED_SHA256 = [
    h.strip() for h in os.environ.get("STORYTIME_RENDER_BRIDGE_REVOKED_SHA256", "").split(",") if h.strip()
]
STORYTIME_RENDER_BRIDGE_TRANSPORT_MODE = (
    os.environ.get("STORYTIME_RENDER_BRIDGE_TRANSPORT_MODE", "direct_tls").strip() or "direct_tls"
)
STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS = [
    h.strip().lower() for h in os.environ.get("STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS", "").split(",") if h.strip()
]
STORYTIME_RENDER_BRIDGE_TIMESTAMP_SKEW_SECONDS = int(
    os.environ.get("STORYTIME_RENDER_BRIDGE_TIMESTAMP_SKEW_SECONDS", "60") or 60
)
STORYTIME_RENDER_BRIDGE_POLICY_FILE = os.environ.get("STORYTIME_RENDER_BRIDGE_POLICY_FILE", "").strip()
STORYTIME_RENDER_BRIDGE_POLICY_JSON = os.environ.get("STORYTIME_RENDER_BRIDGE_POLICY_JSON", "").strip()
# Strictly off in production; only tests may enable the segregated synthetic fixture adapter.
STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER = False
ROOT_URLCONF = "ergonaut.settings.urls"


from pathlib import Path
from urllib.parse import parse_qs, urlparse

# pgserver locale fix for containers
for _lc_var in ("LC_ALL", "LANG", "LC_CTYPE", "LC_MESSAGES", "LC_COLLATE"):
    os.environ.setdefault(_lc_var, "C.UTF-8")

ISOLATED_TESTS = "pytest" in sys.modules and os.environ.get("ERGO_TEST_ISOLATED") == "1"
DATA_DIR = (
    Path(tempfile.mkdtemp(prefix="ergonaut-tests-"))
    if ISOLATED_TESTS
    else Path(os.environ.get("DATA_DIR", os.path.expanduser("~/.ergonaut")))
)
DATA_DIR.mkdir(parents=True, exist_ok=True)

_database_url = None if ISOLATED_TESTS else os.environ.get("DATABASE_URL")
if _database_url:
    _parsed = urlparse(_database_url)
    _qs = parse_qs(_parsed.query)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": _parsed.path.lstrip("/") or "postgres",
            "USER": _parsed.username or "postgres",
            "PASSWORD": _parsed.password or "",
            # ?host=/socket/dir is how `ergonaut up` passes embedded Postgres on
            "HOST": _qs.get("host", [""])[0] or _parsed.hostname or "",
            "PORT": str(_parsed.port or 5432),
        }
    }
else:
    import pgserver

    _pg = pgserver.get_server(str(DATA_DIR / "pgdata"), cleanup_mode="delete" if ISOLATED_TESTS else None)
    _parsed = urlparse(_pg.get_uri())
    _qs = parse_qs(_parsed.query)
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": _parsed.path.lstrip("/") or "postgres",
            "USER": _parsed.username or "postgres",
            "PASSWORD": _parsed.password or "",
            "HOST": _qs.get("host", [""])[0] or (_parsed.hostname or ""),
        }
    }

MANAGERS = ADMINS = [
    ("Leeward Bound", "leeward@boundcorp.net"),
]

APP_HOSTNAME = os.environ.get("APP_HOSTNAME", "ergonaut.boundcorp.net")

SERVER_EMAIL = os.environ.get("SERVER_EMAIL", "noreply@" + APP_HOSTNAME)
DEFAULT_FROM_EMAIL = SERVER_EMAIL

AUTH_USER_MODEL = "users.User"
AUTHENTICATION_BACKENDS = ["django.contrib.auth.backends.ModelBackend"]
TELEMETRY_NAMESPACE = os.environ.get("TELEMETRY_NAMESPACE", "ergonaut").replace("-", "_")
TELEMETRY_METRICS_ENABLED = env_variable_truthy("TELEMETRY_METRICS_ENABLED", "true")
TELEMETRY_METRICS_PATH = os.environ.get("TELEMETRY_METRICS_PATH", "metrics").strip("/") or "metrics"
# Outside DEBUG, metrics need this bearer token (or an admin's session).
TELEMETRY_METRICS_TOKEN = os.environ.get("TELEMETRY_METRICS_TOKEN", "")
# A separate metrics port per pod (0: off), scraped in-cluster by a PodMonitor and
# never routed by the Service or Ingress. See ergonaut/observability/exporter.py.
TELEMETRY_EXPORTER_PORT = int(os.environ.get("TELEMETRY_EXPORTER_PORT", "0") or 0)
# DB-derived gauges (workers, wakes, queues, agent tokens): "auto" serves them from web only.
TELEMETRY_STATE_COLLECTOR = os.environ.get("TELEMETRY_STATE_COLLECTOR", "auto").strip().lower()
TELEMETRY_STATE_TTL_SECONDS = float(os.environ.get("TELEMETRY_STATE_TTL_SECONDS", "30"))
TELEMETRY_CELERY_QUEUES = [
    queue.strip()
    for queue in os.environ.get("TELEMETRY_CELERY_QUEUES", "turns,celery,bot_tasks,runpod_maintenance").split(",")
    if queue.strip()
]
# Multi-process metrics (Celery prefork children): the client needs the directory to exist.
if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
    os.makedirs(os.environ["PROMETHEUS_MULTIPROC_DIR"], exist_ok=True)

INSTALLED_APPS = [
    "django.contrib.auth",
    "corsheaders",
    "django.contrib.admin",
    "django.contrib.contenttypes",
    "django.contrib.humanize",
    "django.contrib.sessions",
    "django.contrib.sites",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "storages",
    "django_filters",
    "django_extensions",
    "ninja_jwt",
    "django.contrib.postgres",
    "django_ergo",
    "django_ergo.analysis",
    "django_ergo.telegram",
    "django_ergo.decisions",
    "django_ergo.costs",
    "django_ergo.attention",
    "django_ergo.knowledge",
    "django_ergo.plugins.runpod.apps.RunpodConfig",
    "ergonaut.apps.users",
    "ergonaut.apps.bots",
    "ergonaut.apps.relogin",
    "ergonaut.apps.google_oauth",
    "ergonaut.apps.vault",
]


# The built web app (npm run build in frontend/), served for unknown paths.
def frontend_dist():
    override = os.environ.get("FRONTEND_DIST")
    if override:
        return override
    editable = Path(__file__).resolve().parents[2] / "frontend" / "dist"
    return str(
        editable if (editable / "index.html").is_file() else Path(__file__).resolve().parents[1] / "frontend_dist"
    )


FRONTEND_DIST = frontend_dist()

# Ergo. Bots' webhooks are served at /hooks/; ERGONAUT_PUBLIC_URL is this
# server's public address, e.g. https://ergonaut.example.com.
ERGONAUT_PUBLIC_URL = os.environ.get("ERGONAUT_PUBLIC_URL", "").rstrip("/")
ERGONAUT_DEBUG_USERS = {name.strip() for name in os.environ.get("ERGONAUT_DEBUG_USERS", "").split(",") if name.strip()}
# Host-wide OpenAI credential selector: the name of the env var holding the key
# (e.g. BOUNDCORP_ORG_OPENAI_KEY). Unset keeps the legacy OPENAI_API_KEY behaviour.
OPENAI_API_KEY_ENV = os.environ.get("ERGONAUT_OPENAI_API_KEY_ENV", "").strip()

DJANGO_ERGO = {
    # Bounded admission drain lease for safe fenced rollouts (docs/admission-drain.md).
    "ADMISSION_DRAIN_ENABLED": (
        os.environ.get("ERGONAUT_ADMISSION_DRAIN", "").strip().lower() in {"1", "true", "yes", "on"}
    ),
    # Opt in only after migration 0045 has been applied.
    "LIFECYCLE_EVENTS_ENABLED": (
        os.environ.get("ERGONAUT_LIFECYCLE_EVENTS", "").strip().lower() in {"1", "true", "yes", "on"}
    ),
    "BOT_WEBHOOK_BASE_URL": f"{ERGONAUT_PUBLIC_URL}/hooks" if ERGONAUT_PUBLIC_URL else None,
    # Bot-to-bot thread messages are delivered by a Celery worker.
    "THREAD_MESSAGE_RUNNER": "ergonaut.apps.bots.tasks.queue_thread_message",
    # A bot tool's ctx.tasks.start(...) runs @bot_task functions on a worker.
    "BOT_TASK_RUNNER": "ergonaut.apps.bots.tasks.celery_bot_task",
    "HINDSIGHT_RETAIN_RUNNER": "ergonaut.apps.bots.tasks.queue_hindsight_retain",
    # Each due schedule run is a task of its own.
    "SCHEDULE_RUNNER": "ergonaut.apps.bots.tasks.queue_schedule_run",
    "WORKER_RUNNER": "ergonaut.apps.bots.tasks.queue_worker",
    # External service intake (PR #457): each admitted request's restricted turn is a task.
    "SERVICE_REQUEST_RUNNER": "ergonaut.apps.bots.tasks.queue_service_request",
    # A service turn is offered its sealed plan's queue tools without loading a skill.
    "SERVICE_TURN_TOOLS": "ergonaut.studio_bridge.intake.service_turn_tools",
    # Turns another bot or a finished worker starts can be steered and stopped like the user's own.
    "TURN_CONTROL": "ergonaut.apps.bots.tasks.InboxControl",
    "TURN_STOPPER": "ergonaut.apps.bots.tasks.request_stop",
    # Telegram's turns hold the session's turn lock too, and the app's messages steer them.
    "CHANNEL_TURN_RUNNER": "ergonaut.apps.bots.tasks.run_channel_turn",
    "SESSION_NOTIFIER": "ergonaut.apps.bots.tasks.notify",
    # Deploy watches: a revision is live when every one of these roles' running
    # processes reports it (ergonaut.runtime_report). Empty turns watches off.
    "LIVE_ROLES": [
        r.strip()
        for r in (
            os.environ.get("ERGONAUT_LIVE_ROLES")
            or ("web,celery,bot-tasks,beat,bots" if os.environ.get("CELERY_BROKER_URL") else "web,bots")
        ).split(",")
        if r.strip()
    ],
    # Event-driven deploy watch settlement on RuntimeReport readiness/withdrawal.
    # Default-off; activate with ERGONAUT_LIVE_WATCH_EVENT_SETTLE=1 and roll back
    # with 0/unset (beat check_live_watches continues 30s polling).
    "LIVE_WATCH_EVENT_SETTLE": (
        os.environ.get("ERGONAUT_LIVE_WATCH_EVENT_SETTLE", "").strip().lower() in {"1", "true", "yes", "on"}
    ),
    "REVISION_RESOLVER": "ergonaut.upgrades.revisions.resolve",
    "REVISION_ANCESTRY": "ergonaut.upgrades.revisions.contains",
    # The orchestrator block's open PRs come from the PRs bots and workers reported
    # (django_ergo.conversation.links), not a gh call per repo.
    "OPEN_PRS": "django_ergo.conversation.links.open_pull_requests",
    # Voice notes and other audio are transcribed with OpenAI when there's a key
    # or a dedicated Whisper-compatible transcription base URL is configured.
    "VOICE_OPENAI_API_KEY_ENV": os.environ.get("VOICE_OPENAI_API_KEY_ENV", ""),
    "VOICE_TRANSCRIPTION_BASE_URL": os.environ.get("VOICE_TRANSCRIPTION_BASE_URL", "").strip(),
    "OPENAI_API_KEY_ENV": OPENAI_API_KEY_ENV,
    # Empty keeps agy usage off. Ergonaut's configmap sets this to run on devbox;
    # the library never reads agy's credential files.
    "AGY_USAGE_COMMAND": os.environ.get("ERGONAUT_AGY_USAGE_COMMAND", "").strip(),
    # The agy delegate engine (django-ergo docs/agy-delegate-engine.md). Off unless
    # ERGONAUT_AGY_DELEGATE is 1/true/yes/on; a bot also needs delegate.enabled and
    # must pass the owner-only guard. The command is the unmodified agy binary.
    "AGY_DELEGATE_ENABLED": (os.environ.get("ERGONAUT_AGY_DELEGATE", "").strip().lower() in {"1", "true", "yes", "on"}),
    "AGY_DELEGATE_COMMAND": os.environ.get("ERGONAUT_AGY_DELEGATE_COMMAND", "").strip() or "agy",
    "AGY_DELEGATE_SSH_COMMAND": os.environ.get("ERGONAUT_AGY_DELEGATE_SSH_COMMAND", "").strip(),
    # On unless ERGONAUT_WORKER_CHAT_TOOLS is 0/false/off. The URL is this
    # server; workers reach it with a per-worker token, not a database secret.
    "WORKER_CHAT_TOOLS_ENABLED": (
        os.environ.get("ERGONAUT_WORKER_CHAT_TOOLS", "on").strip().lower() in {"1", "true", "yes", "on"}
    ),
    "WORKER_CHAT_TOOLS_URL": (f"{ERGONAUT_PUBLIC_URL}/api/worker-chat-tools" if ERGONAUT_PUBLIC_URL else ""),
    "AUDIO_TRANSCRIBER": (
        "django_ergo.conversation.attachments.openai_transcriber"
        if (
            os.environ.get(os.environ.get("VOICE_OPENAI_API_KEY_ENV") or OPENAI_API_KEY_ENV or "OPENAI_API_KEY")
            or os.environ.get("VOICE_TRANSCRIPTION_BASE_URL", "").strip()
        )
        else None
    ),
}
if OPENAI_API_KEY_ENV:
    # Explicit selection for the library consumers that read settings: the
    # default engine and embeddings (voice/transcription use the same name
    # through DJANGO_ERGO["OPENAI_API_KEY_ENV"]). Missing keys refuse; the
    # ambient OPENAI_API_KEY is never consulted.
    DJANGO_ERGO["CONVERSATION_ENGINE_CONFIG"] = {"api_key_env": OPENAI_API_KEY_ENV}
    DJANGO_ERGO["EMBEDDING_PROVIDER_CONFIG"] = {
        "model": "text-embedding-3-small",
        "api_key_env": OPENAI_API_KEY_ENV,
        "timeout": 30,
    }

SITE_ROOT = PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
BACKEND_FOLDER = SITE_ROOT + "/ergonaut"


def root(*x):
    return os.path.join(os.path.abspath(PROJECT_ROOT), *x)


PROJECT_MODULE = SITE_ROOT.split("/")[-1]

SERVE_MEDIA = True
USE_TZ = True

# BELOW IS CONFUSING!
# MEDIA_{ROOT,URL} -> User generated content
MEDIA_ROOT = os.environ.get("MEDIA_ROOT") or root("static", "uploads")
MEDIA_URL = "/dj-static/uploads/"

# STATIC_{ROOT,URL} -> Python-collected static content
STATIC_ROOT = root("static", "assets")
STATIC_URL = "/dj-static/assets/"

# Where to collect ^above^ from:
STATICFILES_DIRS: list[tuple[str, str]] = []

# Where the admin stuff lives
ADMIN_MEDIA_PREFIX = "/dj-static/assets/admin/"

# django-mediagenerator search directories
# files are defined in assets.py
GLOBAL_MEDIA_DIRS: list[str] = []

TIME_ZONE = "UTC"
LANGUAGE_CODE = "en-us"

INTERNAL_IPS = ["127.0.0.1", "10.0.2.2"]

IS_TEST = False

SITE_ID = 1

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {"format": ("%(levelname)s %(asctime)s |%(pathname)s:%(lineno)d (in %(funcName)s) | %(message)s ")},
        "simple": {"format": "%(levelname)s %(message)s"},
    },
    "filters": {
        "require_debug_false": {
            "()": "django.utils.log.RequireDebugFalse",
        }
    },
    "handlers": {
        "mail_admins": {
            "level": "ERROR",
            "class": "django.utils.log.AdminEmailHandler",
            "filters": ["require_debug_false"],
        },
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "verbose",
        },
        "null": {
            "class": "logging.NullHandler",
        },
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": "WARNING",
        },
        "django.request": {
            "handlers": ["console"],
            "level": "ERROR",
            "propagate": True,
        },
        "django.security.DisallowedHost": {
            "handlers": ["null"],
            "propagate": False,
        },
        "ergonaut": {
            "handlers": ["console"],
            "level": "INFO",
        },
    },
}

TEST_EXCLUDE = ("django",)
FIXTURE_DIRS = [
    root(PROJECT_ROOT, "fixtures"),
]

BASE_DIR = root(PROJECT_ROOT)

MESSAGE_STORAGE = "django.contrib.messages.storage.session.SessionStorage"

EMAIL_DEBUG = DEBUG

ACCOUNT_OPEN_SIGNUP = False

CORS_ORIGIN_ALLOW_ALL = DEBUG

CORS_ORIGIN_WHITELIST = ("http://localhost:8833",)
CORS_ALLOW_CREDENTIALS = True
from corsheaders.defaults import default_headers

CORS_ALLOW_HEADERS = list(default_headers) + [
    "sentry-trace",
]

SECRET_KEY = os.environ.get("SECRET_KEY", "secret")
if SECRET_KEY == "secret" and not DEBUG and os.environ.get("ERGONAUT_ALLOW_DEFAULT_SECRET") != "1":
    import warnings

    warnings.warn(
        "SECRET_KEY is the default; set SECRET_KEY (`ergonaut up` generates one under DATA_DIR)",
        stacklevel=1,
    )

WHITENOISE_MANIFEST_STRICT = False

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "ergonaut.observability.middleware.PrometheusMetricsMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "ergonaut.api.auth.LocalAutoLoginMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

TEMPLATES = [
    {
        # See:
        # https://docs.djangoproject.com/en/dev/ref/settings/#std:setting-TEMPLATES-BACKEND
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        # See:
        # https://docs.djangoproject.com/en/dev/ref/settings/#template-dirs
        "DIRS": [
            str(SITE_ROOT + "/templates"),
            str(BACKEND_FOLDER + "/templates"),
        ],
        "APP_DIRS": True,
        "OPTIONS": {
            # See:
            # https://docs.djangoproject.com/en/dev/ref/settings/#template-debug
            "debug": DEBUG,
            # See: https://docs.djangoproject.com/en/dev/ref/settings/#template-loaders
            # https://docs.djangoproject.com/en/dev/ref/templates/api/#loader-types
            # 'loaders': [
            #     'django.template.loaders.filesystem.Loader',
            #     'django.template.loaders.app_directories.Loader',
            # ],
            # See: https://docs.djangoproject.com/en/dev/ref/settings/#template-context-processors
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.template.context_processors.i18n",
                "django.template.context_processors.media",
                "django.template.context_processors.static",
                "django.template.context_processors.tz",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]


from ergonaut.apps.bots.local_runner import local_auto_login_enabled as _auto_login_hosts_enabled  # noqa: E402

ALLOWED_HOSTS = ["127.0.0.1", "localhost", "::1"] if _auto_login_hosts_enabled() else ["127.0.0.1", "localhost", "*"]
if os.environ.get("ERGONAUT_ALLOWED_HOSTS"):
    # Comma-separated; localhost stays so probes and `ergonaut` commands still reach it.
    ALLOWED_HOSTS = ["127.0.0.1", "localhost"] + [
        h.strip() for h in os.environ["ERGONAUT_ALLOWED_HOSTS"].split(",") if h.strip()
    ]

# Behind a proxy that ends TLS (a Kubernetes ingress): trust its X-Forwarded-Proto so
# Django sees https (CSRF's origin check needs it) and only send cookies over https.
if env_variable_truthy("ERGONAUT_BEHIND_TLS_PROXY"):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# Object storage: S3-compatible (Garage/MinIO/AWS) or local filesystem
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}
_s3_endpoint = os.environ.get("S3_ENDPOINT_URL")
if _s3_endpoint:
    STORAGES["default"] = {"BACKEND": "storages.backends.s3boto3.S3Boto3Storage"}
    AWS_S3_ENDPOINT_URL = _s3_endpoint
    AWS_ACCESS_KEY_ID = os.environ.get("AWS_ACCESS_KEY_ID", "dev")
    AWS_SECRET_ACCESS_KEY = os.environ.get("AWS_SECRET_ACCESS_KEY", "dev12345678")
    AWS_STORAGE_BUCKET_NAME = os.environ.get("AWS_STORAGE_BUCKET_NAME", "ergonaut-media")
    AWS_S3_USE_SSL = env_variable_truthy("AWS_S3_USE_SSL")
    AWS_S3_REGION_NAME = os.environ.get("AWS_S3_REGION_NAME") or None
    AWS_QUERYSTRING_AUTH = True  # presigned URLs
    AWS_S3_FILE_OVERWRITE = False
    AWS_DEFAULT_ACL = None

    credentials_file = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    if os.path.exists(credentials_file):
        from google.oauth2 import service_account

        STORAGES["default"] = {"BACKEND": "storages.backends.gcloud.GoogleCloudStorage"}
        GS_BUCKET_NAME = os.environ.get("GS_BUCKET_NAME", "")
        GS_PROJECT_ID = os.environ.get("GS_PROJECT_ID", "")
        GS_CREDENTIALS = service_account.Credentials.from_service_account_file(credentials_file)
# else: Django default FileSystemStorage (no config needed)

if not DEBUG:
    # STAGING AND PROD
    PROTOCOL = "https"
    FRONTEND_PORT = 80
    BASE_URL = os.environ.get("BASE_URL", f"{PROTOCOL}://{APP_HOSTNAME}")
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = os.environ.get("SMTP_HOST", "")
    EMAIL_PORT = os.environ.get("SMTP_PORT", "")
    EMAIL_HOST_USER = os.environ.get("SMTP_USERNAME", "")
    EMAIL_HOST_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
    EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "") == "true"
    BACKEND_URL = os.environ.get("BACKEND_URL", BASE_URL)
    # The web app's own origin, plus any others (comma-separated) allowed to POST.
    CSRF_TRUSTED_ORIGINS = [BASE_URL.rstrip("/")] + [
        o.strip() for o in os.environ.get("ERGONAUT_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()
    ]

else:
    # DEV SETTINGS
    PROTOCOL = "http"
    FRONTEND_PORT = INGRESS_PORT
    APP_HOSTNAME = "localhost"
    BASE_URL = f"{PROTOCOL}://localhost:{FRONTEND_PORT}"
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
    BACKEND_URL = os.environ.get("BACKEND_URL", f"{PROTOCOL}://localhost:{BACKEND_PORT}")

APPEND_SLASH = True

DEFAULT_AUTO_FIELD = "django.db.models.AutoField"

# Celery
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL")
# Turns (a user's message, an approval answer, a bot-to-bot delivery) go to their own
# queue, so a message never waits behind maintenance or another queue's backlog. The
# default keeps them on "celery" until a worker consumes the turn queue: set
# ERGONAUT_TURN_QUEUE=turns on every workload together with a `-Q turns` worker.
ERGONAUT_TURN_QUEUE = os.environ.get("ERGONAUT_TURN_QUEUE", "").strip() or "celery"
CELERY_TASK_ROUTES = {
    name: {"queue": ERGONAUT_TURN_QUEUE}
    for name in ("ergonaut.run_turn", "ergonaut.revalidate_pending", "ergonaut.deliver_thread_message")
}
# A worker reserves one task per free slot, not four: a task behind a long turn in one
# slot's buffer would wait for that turn even with other slots free.
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
try:
    from celery.schedules import crontab
except ModuleNotFoundError as exc:
    if (
        exc.name != "celery"
        or os.environ.get("CELERY_BROKER_URL", "").strip()
        or os.environ.get("APP_ENV", "").strip().lower() == "production"
        or os.environ.get("ERGONAUT_RUNTIME", "").strip().lower() not in {"", "local"}
    ):
        raise

    from ergonaut.task_adapter import local_crontab as crontab


CELERY_BEAT_SCHEDULE = {
    # Bot threads idle past their bot's sessions.archive_after_days.
    "archive-idle-threads": {"task": "ergonaut.archive_idle_threads", "schedule": 60 * 60},
    # Thread messages that waited for a busy recipient and were missed.
    "redispatch-thread-messages": {"task": "ergonaut.redispatch_thread_messages", "schedule": 60},
    # Inbox messages whose turn task was lost (a killed worker child, a restart).
    "redispatch-inboxes": {"task": "ergonaut.redispatch_inboxes", "schedule": 60},
    # Turns whose worker or shell died mid-turn: their chats stop showing busy.
    "recover-dead-turns": {"task": "ergonaut.recover_dead_turns", "schedule": 60},
    # Workers whose next step got lost (a restart) start again.
    "resume-workers": {"task": "ergonaut.resume_workers", "schedule": 60},
    # Telegram runtime notices (upload uncertainty, refusals) not yet posted, or whose
    # post died: retried with backoff and recovered even when no update arrives.
    "sweep-telegram-notices": {"task": "ergonaut.sweep_telegram_notices", "schedule": 60},
    # Service requests whose task was lost or whose turn ended without settling, and
    # the Studio render bridge jobs that follow them (never re-runs a started turn).
    "sweep-service-requests": {"task": "ergonaut.sweep_service_requests", "schedule": 60},
    # Resource maintenance is independent of bot loading and worker cancellation.
    "reconcile-runpod": {"task": "ergonaut.reconcile_runpod", "schedule": 60},
    # Due one-shot and recurring thread wakes; occurrence failures are never retried automatically.
    "fire-wakes": {"task": "ergonaut.fire_wakes", "schedule": 30},
    # Deploy watches whose revision every role now runs, or whose time is up.
    "check-live-watches": {"task": "ergonaut.check_live_watches", "schedule": 30},
    # Each bot's schedules (bot.yaml); the task checks which are due this minute.
    "run-bot-schedules": {"task": "ergonaut.run_schedules", "schedule": crontab()},
    # Pull requests bots and workers reported: their state for thread cards and chips.
    "refresh-pull-requests": {"task": "ergonaut.refresh_pull_requests", "schedule": 60},
    # Pull request outcomes into Hindsight memory, for bots with pr_events set.
    "hindsight-pr-sync": {"task": "ergonaut.hindsight_sync_pull_requests", "schedule": 30 * 60},
}
if ERGO_ANALYSIS_ENABLED:
    CELERY_BEAT_SCHEDULE["cleanup-analysis"] = {
        "task": "ergonaut.cleanup_analysis",
        "schedule": crontab(hour=3, minute=0),
    }

# Subscription usage windows (omp usage): the Routing page and the router read
# them. 0 turns the periodic sync off (the Routing page's Refresh still works).
USAGE_SYNC_SECONDS = float(os.environ.get("ERGONAUT_USAGE_SYNC_SECONDS") or 300)
if USAGE_SYNC_SECONDS > 0:
    CELERY_BEAT_SCHEDULE["sync-provider-usage"] = {
        "task": "ergonaut.sync_provider_usage",
        "schedule": USAGE_SYNC_SECONDS,
    }
if float(os.environ.get("ERGONAUT_BOTS_PULL_SECONDS") or 0) > 0:
    # Merged changes to the bot repo go live without a restart.
    CELERY_BEAT_SCHEDULE["pull-bot-repos"] = {
        "task": "ergonaut.pull_bot_repos",
        "schedule": float(os.environ["ERGONAUT_BOTS_PULL_SECONDS"]),
    }
if float(os.environ.get("ERGONAUT_AUTO_UPGRADE_SECONDS") or 0) > 0:
    # A newer GitHub release is installed by ERGONAUT_UPGRADER once nothing is running.
    CELERY_BEAT_SCHEDULE["auto-upgrade"] = {
        "task": "ergonaut.auto_upgrade",
        "schedule": float(os.environ["ERGONAUT_AUTO_UPGRADE_SECONDS"]),
    }
from ergonaut.apps.bots.local_runner import is_local_runtime as _is_local_runtime  # noqa: E402
from ergonaut.apps.bots.local_runner import local_auto_login_enabled as _local_auto_login_enabled
from ergonaut.apps.bots.local_runner import validate_local_auto_login as _validate_local_auto_login

ERGONAUT_LOCAL_AUTO_LOGIN = _local_auto_login_enabled()
if ERGONAUT_LOCAL_AUTO_LOGIN:
    try:
        _validate_local_auto_login(allowed_hosts=ALLOWED_HOSTS, proxy_settings=sys.modules[__name__])
    except ValueError as exc:
        from django.core.exceptions import ImproperlyConfigured

        raise ImproperlyConfigured(str(exc)) from exc

if CELERY_BROKER_URL and os.environ.get("ERGONAUT_RUNTIME", "").strip().lower() != "local":
    CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", CELERY_BROKER_URL)
elif _is_local_runtime():
    CELERY_TASK_ALWAYS_EAGER = False
else:
    CELERY_TASK_ALWAYS_EAGER = True
    CELERY_TASK_EAGER_PROPAGATES = True

if "SENTRY_BACKEND_URL" in os.environ:
    import sentry_sdk
    from sentry_sdk.integrations.django import DjangoIntegration

    sentry_sdk.init(
        dsn=os.environ["SENTRY_BACKEND_URL"],
        integrations=[DjangoIntegration()],
        # Set traces_sample_rate to 1.0 to capture 100%
        # of transactions for performance monitoring.
        # We recommend adjusting this value in production.
        traces_sample_rate=0.1,
        # If you wish to associate users to errors (assuming you are using
        # django.contrib.auth) you may enable sending PII data.
        send_default_pii=True,
    )
