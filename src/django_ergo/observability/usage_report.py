"""Bounded, content-free usage observations. No bot runtime or provider is loaded.

All database work uses the default connection in one read-only transaction.
Sections describe stored telemetry, never unrecorded activity or inferred health.
"""

from __future__ import annotations

import json
import math
import os
import platform
from contextlib import contextmanager
from datetime import UTC
from datetime import timedelta
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING

import django
from django.apps import apps
from django.conf import settings
from django.db import connection
from django.db import transaction
from django.db.models import Count
from django.db.models import Q
from django.db.models import Sum
from django.db.models import TextField
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.utils import timezone

from django_ergo.bots.self_health import classify_definition

if TYPE_CHECKING:
    from collections.abc import Mapping
    from collections.abc import Sequence

    from django_ergo.bots.definition import BotDefinition

DEFAULT_MAX_BYTES = 98304
TOP_N = 25
SAMPLE_CAP = 2000
TOOL_SIZE_SAMPLE_CAP = 500
MODULES = (
    "conversation",
    "bots",
    "assistants",
    "decisions",
    "costs",
    "attention",
    "knowledge",
)


def serialize_usage_report(report: dict) -> str:
    """The canonical encoding used for byte bounds (ASCII, compact, deterministic)."""
    return json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@contextmanager
def read_only_transaction():
    """Enforce PostgreSQL read-only mode before any data access.

    Call outside an existing write transaction on PostgreSQL: PostgreSQL rejects
    changing mode after reads/writes, rather than silently weakening protection.
    Other engines execute the same SELECT-only implementation in an atomic block.
    """
    with transaction.atomic(using="default"):
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute("SET LOCAL statement_timeout = '15000ms'")
        yield


def _bot_paths(bots_dirs):
    configured = bots_dirs
    if configured is None:
        configured = getattr(settings, "ERGO_BOTS_DIRS", None)
    if configured is None:
        configured = os.environ.get("ERGONAUT_BOTS", "")
    if isinstance(configured, str | Path):
        configured = str(configured).split(":")
    return [Path(value).expanduser() for value in configured or [] if value]


def _discover(bots_dirs):
    # Definition and registry modules require the legacy app's optional deps.
    # A knowledge-only installation never needs to import them.
    if not apps.is_installed("django_ergo"):
        return {}, 0
    paths = _bot_paths(bots_dirs)
    if not any(path.is_dir() for path in paths):
        return {}, 0
    try:
        import yaml

        from django_ergo.bots.definition import BotDefinition
        from django_ergo.bots.registry import find_bot_folders
    except ImportError:
        return {}, 1
    definitions = {}
    failures = 0
    folders = set()
    for path in paths:
        try:
            manifest = path / "ergonaut.yaml"
            if manifest.is_file() and not (path / "bot.yaml").is_file():
                data = yaml.safe_load(manifest.read_text()) or {}
                for listed in data.get("bots", []):
                    folders.update(find_bot_folders(path / listed))
            else:
                folders.update(find_bot_folders(path))
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
            failures += 1
    for folder in sorted(folders):
        try:
            data = yaml.safe_load((folder / "bot.yaml").read_text())
            definition = BotDefinition.from_dict(data, root_dir=folder)
            if definition.name in definitions:
                # Ambiguous declarations cannot grant visibility.
                definitions[definition.name] = None
                failures += 1
            else:
                definitions[definition.name] = definition
        except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
            failures += 1
    return {k: v for k, v in definitions.items() if v is not None}, failures


def _model(name, tables):
    # Do not import models: embedded hosts may not have their dependencies/apps.
    for config in apps.get_app_configs():
        if config.name == "django_ergo" or config.name.startswith("django_ergo."):
            model = config.models.get(name.lower())
            if model is not None and model._meta.db_table in tables:  # noqa: SLF001 - Django model metadata
                return model
    return None


def _rank(query, fields, notes, label):
    rows = list(
        query.order_by()
        .values(*fields)
        .annotate(calls=Count("pk"))
        .order_by("-calls", *fields)[: TOP_N + 1]
    )
    if len(rows) > TOP_N:
        notes.append(f"{label}: top {TOP_N} groups only")
    return rows[:TOP_N]


def _tool_metrics(ranked, sessions, block_model, window, notes):
    """Aggregate matched results and sample lengths without fetching payloads."""
    if not ranked:
        return
    q = connection.ops.quote_name
    start, end = window
    block = q(block_model._meta.db_table)  # noqa: SLF001
    message_model = block_model._meta.get_field("message").related_model  # noqa: SLF001
    message = q(message_model._meta.db_table)  # noqa: SLF001
    bc = lambda name: q(block_model._meta.get_field(name).column)  # noqa: E731, SLF001
    mc = lambda name: q(message_model._meta.get_field(name).column)  # noqa: E731, SLF001
    session_sql, session_params = (
        sessions.order_by().values("pk").query.sql_with_params()
    )
    names = [row["tool_name"] for row in ranked]
    placeholders = ", ".join(["%s"] * len(names))
    # Select only narrow keys until after the window-function sample is capped.
    common = f"""
        WITH scoped AS (
            SELECT b.{bc("id")} AS id, b.{bc("created_at")} AS created_at,
                   b.{bc("block_type")} AS block_type, b.{bc("tool_name")} AS tool_name,
                   b.{bc("tool_use_id")} AS tool_use_id,
                   b.{bc("tool_result_for")} AS tool_result_for,
                   b.{bc("is_error")} AS is_error, m.{mc("session")} AS session_id
            FROM {block} b JOIN {message} m ON b.{bc("message")} = m.{mc("id")}
            WHERE m.{mc("session")} IN ({session_sql})
              AND b.{bc("created_at")} >= %s AND b.{bc("created_at")} < %s
              AND b.{bc("block_type")} IN (%s, %s)
        ), uses AS (
            SELECT DISTINCT tool_name, tool_use_id, session_id FROM scoped
            WHERE block_type = %s AND tool_name IN ({placeholders})
              AND tool_use_id IS NOT NULL AND tool_use_id <> %s
        ), matched AS (
            SELECT u.tool_name, r.id, r.created_at, r.is_error
            FROM scoped r JOIN uses u ON r.tool_result_for = u.tool_use_id
                AND r.session_id = u.session_id
            WHERE r.block_type = %s
        )
    """  # noqa: S608
    params = [
        *session_params,
        start,
        end,
        "tool_use",
        "tool_result",
        "tool_use",
        *names,
        "",
        "tool_result",
    ]
    metrics = {row["tool_name"]: row for row in ranked}
    with connection.cursor() as cursor:
        cursor.execute(
            common  # noqa: S608
            + "SELECT tool_name, COUNT(*), SUM(CASE WHEN is_error THEN 1 ELSE 0 END) FROM matched GROUP BY tool_name",
            params,
        )
        counts = {
            name: (count, failures) for name, count, failures in cursor.fetchall()
        }
        for row in ranked:
            row["result_blocks"], row["failures"] = counts.get(row["tool_name"], (0, 0))
            row["failure_rate"] = (
                row["failures"] / row["result_blocks"] if row["result_blocks"] else None
            )
            row["error_classes"] = {
                "available": False,
                "reason": "no dedicated structured error code/class field",
            }
        for key, source, field in (
            (
                "payload_bytes",
                f"SELECT tool_name, id, created_at FROM scoped WHERE block_type = %s AND tool_name IN ({placeholders})",  # noqa: S608
                "tool_input",
            ),
            (
                "result_payload_bytes",
                "SELECT tool_name, id, created_at FROM matched",
                "tool_result_content",
            ),
        ):
            extra = ["tool_use", *names] if key == "payload_bytes" else []
            length = (
                f"OCTET_LENGTH(CAST(b.{bc(field)} AS TEXT))"
                if connection.vendor == "postgresql"
                else f"LENGTH(CAST(b.{bc(field)} AS BLOB))"
            )
            cursor.execute(
                common  # noqa: S608
                + f""", sampled AS (
                SELECT tool_name, id, COUNT(*) OVER (PARTITION BY tool_name) AS total, ROW_NUMBER() OVER
                    (PARTITION BY tool_name ORDER BY created_at DESC, id DESC) AS rn
                FROM ({source}) candidates
            ) SELECT s.tool_name, s.total, {length} FROM sampled s
              JOIN {block} b ON b.{bc("id")} = s.id WHERE s.rn <= %s""",  # noqa: S608
                [*params, *extra, TOOL_SIZE_SAMPLE_CAP],
            )
            sizes = {name: [] for name in names}
            capped = set()
            for name, total, size in cursor.fetchall():
                if total > TOOL_SIZE_SAMPLE_CAP:
                    capped.add(name)
                if size is not None:
                    sizes[name].append(size)
            for name, row in metrics.items():
                values = sizes[name]
                if name in capped:
                    notes.append(
                        f"tool {key}: most recent {TOOL_SIZE_SAMPLE_CAP} rows only"
                    )
                row[key] = {
                    "avg": sum(values) / len(values) if values else None,
                    **_percentiles(values),
                    "basis": "stored JSON encoding bytes; never payload values",
                }


def _percentiles(values):
    values = sorted(v for v in values if v is not None)
    if not values:
        return {"p50": None, "p95": None}
    return {
        "p50": values[math.ceil(len(values) * 0.5) - 1],
        "p95": values[math.ceil(len(values) * 0.95) - 1],
    }


def _usage(query, fields, groups, notes, label, *, latency=False):
    counts = query.aggregate(
        calls=Count("pk"),
        **{f"{key}_sum": Sum(field) for key, field in fields.items()},
        **{f"{key}_known": Count(field) for key, field in fields.items()},
    )
    calls = counts["calls"]
    result = {"calls": calls}
    for key in fields:
        value = counts[f"{key}_sum"]
        result[key] = str(value) if key == "usd" and value is not None else value
    token_fields = [field for key, field in fields.items() if key != "usd"]
    missing = Q()
    for field in token_fields:
        missing |= Q(**{f"{field}__isnull": True})
    result["missing_token_count_rows"] = query.filter(missing).count()
    result["missing_cost_rows"] = calls - counts["usd_known"]
    result["totals_basis"] = (
        "sums of known fields only; missing rows excluded, never evidence of zero"
    )
    result["groups"] = _rank(query, groups, notes, label)
    # Group totals use the same known-only semantics and explicit missing counts.
    for group in result["groups"]:
        selected = query.filter(**{field: group[field] for field in groups})
        group.update(
            selected.aggregate(**{key: Sum(field) for key, field in fields.items()})
        )
        if group["usd"] is not None:
            group["usd"] = str(group["usd"])
        group["missing_token_count_rows"] = selected.filter(missing).count()
        group["missing_cost_rows"] = selected.filter(
            **{f"{fields['usd']}__isnull": True}
        ).count()
    if latency:
        samples = list(
            query.filter(finished_at__isnull=False)
            .order_by("-created_at", "-pk")
            .values_list("created_at", "finished_at")[: SAMPLE_CAP + 1]
        )
        if len(samples) > SAMPLE_CAP:
            notes.append(
                f"{label}: latency sampled from most recent {SAMPLE_CAP} completed rows"
            )
        result["latency_ms"] = _percentiles(
            [
                (end - start).total_seconds() * 1000
                for start, end in samples[:SAMPLE_CAP]
            ]
        )
        result["latency_ms"]["missing_rows"] = query.filter(
            finished_at__isnull=True
        ).count()
        errors = query.filter(outcome="error").count()
        denials = query.filter(outcome="not_sent").count()
        result.update(
            error_rows=errors,
            denial_rows=denials,
            error_rate=errors / calls if calls else None,
            denial_rate=denials / calls if calls else None,
        )
    else:
        result.update(
            latency_ms={
                "available": False,
                "reason": "native event latency not recorded",
            },
            error_rate=None,
            denial_rate=None,
            outcome_coverage="native events contain billing status, not request errors/denials",
        )
    return result


def _configured_models(definitions, bots_dirs):
    # Explicit model-only allowlist; never dump engine configs/provider settings.
    from django_ergo.settings import DEFAULTS

    configured = {**DEFAULTS, **getattr(settings, "DJANGO_ERGO", {})}
    values = {
        key: value
        for key, value in configured.items()
        if key.endswith("_MODEL") and isinstance(value, str) and value
    }
    engine = configured.get("CONVERSATION_ENGINE_CONFIG", {})
    if isinstance(engine, dict) and isinstance(engine.get("model"), str):
        values["CONVERSATION_ENGINE_CONFIG.model"] = engine["model"]
    for name, definition in definitions.items():
        if classify_definition(definition)[0]:
            model = definition.engine_config.get("model")
            if isinstance(model, str):
                values[f"bot:{name}"] = model
    # Providers are read as YAML mappings, never instantiated or resolved.
    if apps.is_installed("django_ergo"):
        try:
            import yaml
        except ImportError:
            return values
        for index, path in enumerate(_bot_paths(bots_dirs)):
            try:
                data = yaml.safe_load((path / "providers.yaml").read_text()) or {}
                for key in ("default", "compaction"):
                    value = data.get(key)
                    if isinstance(value, str) and value:
                        values[f"providers:{index}:{key}"] = value
            except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
                continue
    return values


def _legacy_models(query, notes, label):
    legacy = Q(pk__in=[])
    for marker in ("gemini-2.5-flash", "claude-3-5-", "claude-3-", "gpt-4o-"):
        legacy |= Q(model__contains=marker)
    return {
        row["model"]
        for row in _rank(
            query.filter(legacy), ["model"], notes, f"{label} deprecated models"
        )
    }


def _bound(report, max_bytes):
    limit = max(4096, min(524288, int(max_bytes)))

    # Trim the tail of the longest ranked list first; ties follow sorted paths.
    def lists(value, path=()):
        found = []
        if isinstance(value, dict):
            for key in sorted(value):
                if key != "truncation_notes":
                    found.extend(lists(value[key], (*path, key)))
        elif isinstance(value, list) and value:
            found.append((path, value))
        return found

    while len(serialize_usage_report(report).encode()) + 1 > limit:
        report["truncated"] = True
        report["coverage"] = "partial"
        if "byte budget: detail removed" not in report["truncation_notes"]:
            report["truncation_notes"].append("byte budget: detail removed")
        candidates = lists(report)
        if candidates:
            _, selected = max(
                candidates,
                key=lambda item: (len(serialize_usage_report(item[1])), item[0]),
            )
            selected.pop()
            continue
        # Very long setting values / requested names are also untrusted input.
        for key in (
            "runtime",
            "llm_usage",
            "bots_efficiency",
            "attention_and_reliability",
        ):
            report[key] = {"available": False, "reason": "byte budget"}
        report["scope"]["requested_bot"] = None
        report["truncation_notes"] = ["byte budget: detail removed"]
    return report


def build_usage_report(
    *,
    days: int = 30,
    bot: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    bot_definitions: Mapping[str, BotDefinition] | None = None,
    bots_dirs: Sequence[Path] | None = None,
) -> dict:
    """Build a JSON-compatible report without writes, plugins, network or APIs.

    Unclassified bots are excluded even if they declare individual allowed
    sessions. Non-bot inference rows (blank bot_name AND no session) remain visible.
    Attention includes only explicitly attributed conversation_session subjects.
    Other polymorphic subject types are excluded.
    """
    days = max(1, min(3660, int(days)))
    end = timezone.now().astimezone(UTC)
    start = end - timedelta(days=days)
    definitions, failures = (
        _discover(bots_dirs) if bot_definitions is None else (dict(bot_definitions), 0)
    )
    included = {
        name: definition
        for name, definition in definitions.items()
        if classify_definition(definition)[0] and (bot is None or name == bot)
    }
    excluded = [
        {"bot": name, "reason": classify_definition(definition)[1]}
        for name, definition in sorted(definitions.items())
        if not classify_definition(definition)[0] and (bot is None or name == bot)
    ]
    installed = sorted(
        config.name
        for config in apps.get_app_configs()
        if config.name == "django_ergo" or config.name.startswith("django_ergo.")
    )
    notes = []
    configured_models = _configured_models(definitions, bots_dirs)
    try:
        package_version = version("django-ergo")
    except PackageNotFoundError:
        package_version = "unknown"
    report = {
        "schema_version": 1,
        "generated_at_utc": end.isoformat(),
        "window_days": days,
        "window_start_utc": start.isoformat(),
        "window_end_utc": end.isoformat(),
        "scope": {
            "bots_included": sorted(included),
            "excluded_bots": excluded,
            "installed_modules": installed,
            "unavailable_modules": [],
            "requested_bot": bot,
            "requested_bot_excluded": bool(bot and bot not in included),
            "definition_load_failures": failures,
        },
        "coverage": "empty",
        "truncated": False,
        "truncation_notes": notes,
        "runtime": {
            "django_ergo_version": package_version,
            "git_sha": os.environ.get("GIT_SHA") or os.environ.get("SOURCE_COMMIT"),
            "django_version": django.get_version(),
            "python_version": platform.python_version(),
            "db_vendor": connection.vendor,
            "enabled_modules": installed,
            "configured_models": configured_models,
            "deprecated_model_flags": [],
        },
        "llm_usage": {},
        "bots_efficiency": {},
        "attention_and_reliability": {},
    }
    window = {"created_at__gte": start, "created_at__lt": end}
    observed_legacy_models = set()
    with read_only_transaction():
        tables = set(connection.introspection.table_names())
        models = {
            name: _model(name, tables)
            for name in (
                "ConversationSession",
                "SessionMessage",
                "MessageBlock",
                "InferenceRequest",
                "AgentUsageEvent",
                "AgentUsage",
                "ConversationCompaction",
                "StructuredCall",
                "RouteDecision",
                "RoutingDenial",
                "Worker",
                "Wake",
                "RecurringWakeOccurrence",
                "AttentionItem",
                "DecisionCall",
            )
        }
        # A present telemetry table can still depend on an absent joined table.
        for name, dependencies in {
            "MessageBlock": ("SessionMessage", "ConversationSession"),
            "AgentUsageEvent": ("AgentRunSession", "Worker", "ConversationSession"),
            "ConversationCompaction": ("StructuredCall", "ConversationSession"),
            "RecurringWakeOccurrence": ("RecurringWake", "ConversationSession"),
        }.items():
            if any(_model(dependency, tables) is None for dependency in dependencies):
                models[name] = None
        available = {name: model for name, model in models.items() if model is not None}
        report["scope"]["unavailable_modules"] = [
            name for name, model in models.items() if model is None
        ]
        # Modules such as bots/assistants have no independent Django AppConfig.
        report["scope"]["module_inventory"] = {
            name: {
                "installed_app": apps.is_installed(f"django_ergo.{name}"),
                "legacy_models_available": apps.is_installed("django_ergo"),
            }
            for name in MODULES
        }
        session_model = models["ConversationSession"]
        allowed = Q(pk__in=[])
        for name, definition in included.items():
            allowed |= Q(bot_name=name) & ~Q(
                pk__in=definition.self_health.exclude_sessions
            )
        sessions = (
            session_model.objects.using("default").filter(allowed, created_at__lt=end)
            if session_model is not None
            else None
        )
        if session_model is not None:
            observed = _rank(
                session_model.objects.using("default")
                .filter(created_at__lt=end)
                .exclude(bot_name="")
                .exclude(bot_name__in=definitions),
                ["bot_name"],
                notes,
                "undeclared bots",
            )
            excluded.extend(
                {"bot": row["bot_name"], "reason": "unclassified"}
                for row in observed
                if bot is None or bot == row["bot_name"]
            )
        if (
            bot
            and bot not in definitions
            and not any(row["bot"] == bot for row in excluded)
        ):
            excluded.append({"bot": bot, "reason": "unclassified"})
        report["scope"]["excluded_reason_counts"] = {
            reason: sum(row["reason"] == reason for row in excluded)
            for reason in ("private_bot", "personal_bot", "unclassified")
        }
        report["scope"]["denied_sessions"] = (
            session_model.objects.using("default")
            .filter(bot_name__in=included)
            .exclude(pk__in=sessions.values("pk"))
            .count()
            if sessions is not None
            else 0
        )

        def scoped(name, session_field="session"):
            if name not in available or sessions is None:
                return None
            return (
                available[name]
                .objects.using("default")
                .filter(**{f"{session_field}__in": sessions}, **window)
            )

        inference = models["InferenceRequest"]
        if inference is not None:
            query = inference.objects.using("default").filter(**window)
            unknown = _rank(
                query.exclude(bot_name="").exclude(bot_name__in=definitions),
                ["bot_name"],
                notes,
                "undeclared inference bots",
            )
            known_excluded = {row["bot"] for row in excluded}
            excluded.extend(
                {"bot": row["bot_name"], "reason": "unclassified"}
                for row in unknown
                if row["bot_name"] not in known_excluded
                and (bot is None or bot == row["bot_name"])
            )
            permitted = (
                Q(session__in=sessions) & Q(bot_name__in=included)
                if sessions is not None
                else Q(pk__in=[])
            )
            # Session-less bot usage still obeys declaration scope.
            permitted |= Q(session__isnull=True, bot_name__in=included)
            if bot is None:
                permitted |= Q(bot_name="", session__isnull=True)
            query = query.filter(permitted)
            observed_legacy_models.update(_legacy_models(query, notes, "inference"))
            report["llm_usage"]["inference_requests"] = _usage(
                query,
                {
                    "input_tokens": "prompt_tokens",
                    "cached_tokens": "cached_tokens",
                    "output_tokens": "output_tokens",
                    "usd": "cost_usd",
                },
                ["bot_name", "purpose", "provider", "model", "outcome"],
                notes,
                "inference",
                latency=True,
            )
        event = models["AgentUsageEvent"]
        if event is not None and sessions is not None:
            query = event.objects.using("default").filter(
                run_session__worker__session__in=sessions,
                run_session__worker__bot_name__in=included,
                occurred_at__gte=start,
                occurred_at__lt=end,
            )
            observed_legacy_models.update(_legacy_models(query, notes, "agent events"))
            report["llm_usage"]["agent_usage_events"] = _usage(
                query,
                {
                    "input_tokens": "input_tokens",
                    "cached_tokens": "cache_read_tokens",
                    "cache_write_tokens": "cache_write_tokens",
                    "output_tokens": "output_tokens",
                    "usd": "reported_usd",
                },
                [
                    "run_session__worker__session__bot_name",
                    "provider",
                    "model",
                    "cost_status",
                ],
                notes,
                "agent events",
            )
            native_usage = report["llm_usage"]["agent_usage_events"]
            native_usage["event_rows"] = native_usage["calls"]
            missing_requests = query.filter(requests__isnull=True).count()
            native_usage["missing_request_count_rows"] = missing_requests
            native_usage["calls"] = (
                (query.aggregate(total=Sum("requests"))["total"] or 0)
                if not missing_requests
                else None
            )
            for group in native_usage["groups"]:
                selected = query.filter(
                    **{
                        field: group[field]
                        for field in (
                            "run_session__worker__session__bot_name",
                            "provider",
                            "model",
                            "cost_status",
                        )
                    }
                )
                group["event_rows"] = group["calls"]
                group["missing_request_count_rows"] = selected.filter(
                    requests__isnull=True
                ).count()
                group["calls"] = (
                    selected.aggregate(total=Sum("requests"))["total"]
                    if not group["missing_request_count_rows"]
                    else None
                )
            report["llm_usage"]["agent_usage_events"]["coverage"] = (
                "partial: linked timestamped native events; cross-session duplicate requests cannot be ruled out; sums are ledger contributions"
            )
        report["llm_usage"]["agent_usage_snapshots"] = {
            "available": models["AgentUsage"] is not None,
            "included_in_totals": False,
            "reason": "cumulative snapshots overlap event ledger; not window deltas",
        }
        if sessions is not None:
            per_bot = _rank(sessions, ["bot_name"], notes, "bots")
            messages = scoped("SessionMessage")
            turns = (
                {
                    item["session__bot_name"]: item["turns"]
                    for item in messages.filter(role="assistant")
                    .order_by()
                    .values("session__bot_name")
                    .annotate(turns=Count("pk"))
                }
                if messages is not None
                else None
            )
            for row in per_bot:
                row["sessions"] = row.pop("calls")
                row["turns"] = (
                    turns.get(row["bot_name"], 0) if turns is not None else None
                )
            report["bots_efficiency"]["bots"] = per_bot
            tools = scoped("MessageBlock", "message__session")
            if tools is not None:
                tools = tools.filter(block_type__in=["tool_use", "tool_result"])
                ranked = _rank(
                    tools.filter(block_type="tool_use"), ["tool_name"], notes, "tools"
                )
                _tool_metrics(
                    ranked, sessions, available["MessageBlock"], (start, end), notes
                )
                report["bots_efficiency"]["tools"] = ranked
                report["bots_efficiency"]["skill_load_calls"] = tools.filter(
                    block_type="tool_use", tool_name="ergo_skill_load"
                ).count()
            for key, model_name, session_field, fields in (
                (
                    "compactions",
                    "ConversationCompaction",
                    "session",
                    ["structured_call__engine_type", "structured_call__status", "mode"],
                ),
                ("router", "RouteDecision", "session", ["outcome", "code"]),
            ):
                query = scoped(model_name, session_field)
                if query is not None:
                    report["bots_efficiency"][key] = _rank(query, fields, notes, key)
            compaction_attempts = scoped("StructuredCall")
            if compaction_attempts is not None:
                report["bots_efficiency"]["compaction_attempts"] = _rank(
                    compaction_attempts.filter(kind="compaction"),
                    ["engine_type", "status", "error_category"],
                    notes,
                    "compaction attempts",
                )
            report["bots_efficiency"]["compaction_coverage"] = (
                "stored summaries plus structured compaction attempts; mode/error_category are structured reasons; free-form reasons suppressed"
            )
            report["bots_efficiency"]["context_size"] = {
                "available": False,
                "reason": "no dedicated persisted context-size telemetry",
            }
            decisions = models["DecisionCall"]
            if decisions is not None:
                session_ids = sessions.annotate(
                    public_id=Cast("pk", TextField())
                ).values("public_id")
                query = (
                    decisions.objects.using("default")
                    .annotate(
                        report_session=KeyTextTransform("session_id", "metadata"),
                        report_bot=KeyTextTransform("bot", "metadata"),
                    )
                    .filter(
                        report_session__in=session_ids,
                        report_bot__in=included,
                        kind__in=[
                            "preturn_decision_router",
                            "preturn_skill_selector",
                            "preturn_rag_reranker",
                            "preturn_rag_gate",
                        ],
                        **window,
                    )
                )
                report["bots_efficiency"]["preturn_decision_router"] = {
                    "available": True,
                    "groups": _rank(
                        query,
                        ["kind", "model", "ok", "error_code"],
                        notes,
                        "preturn router",
                    ),
                    "coverage": "persisted DecisionCall records with matching bot/session_id metadata only; unattributed calls excluded",
                }
            else:
                report["bots_efficiency"]["preturn_decision_router"] = {
                    "available": False,
                    "reason": "DecisionCall table unavailable",
                }
            for key, model_name, session_field, fields in (
                ("workers", "Worker", "session", ["status"]),
                ("wakes", "Wake", "session", ["status"]),
                (
                    "recurring_wakes",
                    "RecurringWakeOccurrence",
                    "schedule__session",
                    ["status"],
                ),
                ("routing_denials", "RoutingDenial", "source_session", ["kind"]),
                ("turns", "StructuredCall", "session", ["status", "error_category"]),
            ):
                query = scoped(model_name, session_field)
                if query is not None:
                    report["attention_and_reliability"][key] = _rank(
                        query, fields, notes, key
                    )
        attention = models["AttentionItem"]
        if attention is not None and sessions is not None:
            session_ids = sessions.annotate(public_id=Cast("pk", TextField())).values(
                "public_id"
            )
            query = attention.objects.using("default").filter(
                subject_type="conversation_session",
                subject_id__in=session_ids,
                scope__in=[f"bot:{name}" for name in included],
                **window,
            )
            report["attention_and_reliability"]["attention_items"] = {
                "available": True,
                "by_status": _rank(query, ["status"], notes, "attention"),
                "open": query.filter(status="open")
                .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=end))
                .count(),
                "expired": query.filter(
                    Q(status="expired") | Q(status="open", expires_at__lte=end)
                ).count(),
                "resolved": query.filter(status="resolved").count(),
                "coverage": "conversation_session subjects matching declared bot scope only; other subjects excluded; current state of items created in window",
            }
        else:
            report["attention_and_reliability"]["attention_items"] = {
                "available": False,
                "reason": "attention/session tables unavailable",
            }
        report["attention_and_reliability"]["retry_escalation_wake_caps"] = {
            "available": False,
            "reason": "no dedicated structured counters; free-form worker/wake errors suppressed",
        }
        observed_models = set()
        for section in report["llm_usage"].values():
            for row in section.get("groups", []):
                observed_models.add(row["model"])
        all_models = (
            set(configured_models.values()) | observed_models | observed_legacy_models
        )
        report["runtime"]["deprecated_model_flags"] = sorted(
            model
            for model in all_models
            if model == "gpt-4o"
            or model.endswith("/gpt-4o")
            or any(
                marker in model
                for marker in (
                    "gemini-2.5-flash",
                    "claude-3-5-",
                    "claude-3-",
                    "gpt-4o-",
                )
            )
        )
        report["coverage"] = "partial" if available else "empty"
        report["scope"]["excluded_reason_counts"] = {
            reason: sum(row["reason"] == reason for row in excluded)
            for reason in ("private_bot", "personal_bot", "unclassified")
        }
        report["scope"]["coverage_basis"] = (
            "stored, privacy-filtered telemetry only; absent sections/counters are unknown; session inventory includes pre-window sessions"
        )
    if failures:
        notes.append("bot declarations unreadable or ambiguous; excluded fail-closed")
    report["truncated"] = bool(notes)
    return _bound(report, max_bytes)
