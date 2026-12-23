"""Compact, bounded live Thread State header and structured timeout summaries.

Injected at the top of delegated turn prompts so resumed turns and wakeups
immediately see live working state (compacted summary, workers, wakes, open
PRs, active todos, and any previous hard-timeout summary) without spending
dozens of history tool calls reconstructing state.

Lives in the core ``conversation`` layer and reads only core models.
"""

from __future__ import annotations

import logging
from collections import Counter
from typing import Any

from django.db.models import F

from django_ergo.conversation.compaction import latest_compaction
from django_ergo.conversation.links import GITHUB_PR

log = logging.getLogger(__name__)

THREAD_STATE_MAX_CHARS = 4_000
MAX_SUMMARY_CHARS = 1_200
MAX_ACTIVE_WORKERS = 6
MAX_RECENT_WORKERS = 5
MAX_WORKER_TITLE_CHARS = 120
MAX_WORKER_FIELD_CHARS = 180
MAX_PENDING_WAKES = 3
MAX_RECURRING_WAKES = 5
MAX_WAKE_NOTE_CHARS = 160
MAX_OPEN_PRS = 8
MAX_PR_TITLE_CHARS = 100
MAX_TODOS = 12
MAX_TODO_CHARS = 140
MAX_TIMEOUT_SUMMARY_CHARS = 600
MAX_TIMEOUT_TOOL_COUNTS = 8
MAX_TIMEOUT_RECENT_TOOLS = 10
_MAX_DICT_SUMMARY_KEYS = 6

_TODO_MARKS = {"pending": "[ ]", "in_progress": "[~]", "completed": "[x]"}
_TRUNCATION_MARKER = "\n... [thread state truncated]"
_OPEN_PR_STATES = ("open", "draft", "")


def _escape_xml_delimiters(text: str) -> str:
    return text.replace("<", "&lt;").replace(">", "&gt;")


def _clip(value: Any, limit: int) -> str:
    text = _escape_xml_delimiters(" ".join(str(value or "").split()))
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def _clip_multiline(value: Any, limit: int) -> str:
    lines = [
        _escape_xml_delimiters(" ".join(line.split()))
        for line in str(value or "").splitlines()
    ]
    text = "\n".join(line for line in lines if line).strip()
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    if limit == 1:
        return "…"
    return text[: limit - 1].rstrip() + "…"


def _log_section_error(session, message: str) -> None:
    from django_ergo.conversation.models import ConversationSession

    if isinstance(session, ConversationSession):
        log.warning(message, exc_info=True)
    else:
        log.debug(message, exc_info=True)


def _iso(when) -> str:
    if when is None:
        return ""
    try:
        return when.isoformat(timespec="seconds")
    except (TypeError, AttributeError):
        return str(when)[:32]


def _first_str(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def build_timeout_summary(  # noqa: PLR0913
    *,
    elapsed_seconds: float,
    timeout_seconds: float,
    total_calls: int,
    segment_calls: int,
    steps: list[dict],
    wall_clock_warning_sent: bool = False,
    budget_warning_sent: bool = False,
) -> dict:
    """Build a bounded, secret-safe structured summary for a hard-timed-out turn.

    Contains only elapsed/timeout metrics, tool names, counts, and outcomes —
    never tool arguments, raw tool outputs, or prompt text.
    """
    elapsed = round(max(0.0, float(elapsed_seconds)), 1)
    timeout = round(max(0.0, float(timeout_seconds)), 1)
    counts: Counter[str] = Counter()
    recent: list[dict] = []
    error_calls = 0

    for step in steps or []:
        if not isinstance(step, dict):
            continue
        tool = _clip(step.get("tool") or "unknown", 80)
        outcome = _clip(step.get("outcome") or "unknown", 40)
        is_error = bool(step.get("is_error"))
        if is_error:
            error_calls += 1
        counts[tool] += 1
        recent.append({"tool": tool, "outcome": outcome, "is_error": is_error})

    top_tools = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[
        :MAX_TIMEOUT_TOOL_COUNTS
    ]
    if timeout > 0:
        timeout_part = f" ({elapsed:.0f}s / {timeout:.0f}s)"
    elif elapsed > 0:
        timeout_part = f" ({elapsed:.0f}s)"
    else:
        timeout_part = ""
    note = (
        f"Previous delegated turn hit the hard wall-clock timeout"
        f"{timeout_part} after {int(total_calls)} tool calls "
        "before sending a final reply. Avoid repeating exploratory reads; "
        "check active workers/state above and proceed directly."
    )
    return {
        "reason": "wall_clock_timeout",
        "elapsed_seconds": elapsed,
        "timeout_seconds": timeout,
        "tool_calls_total": int(total_calls),
        "tool_calls_this_segment": int(segment_calls),
        "error_tool_calls": error_calls,
        "tool_counts": dict(top_tools),
        "recent_tools": recent[-MAX_TIMEOUT_RECENT_TOOLS:],
        "wall_clock_warning_sent": bool(wall_clock_warning_sent),
        "budget_warning_sent": bool(budget_warning_sent),
        "note": note,
    }


def _timeout_metrics_line(summary: dict) -> str:
    elapsed = summary.get("elapsed_seconds")
    timeout = summary.get("timeout_seconds")
    total_calls = summary.get("tool_calls_total")
    error_calls = summary.get("error_tool_calls", 0)
    metrics = []
    if elapsed is not None and timeout is not None and float(timeout) > 0:
        metrics.append(f"elapsed={elapsed}s/{timeout}s")
    elif elapsed is not None:
        metrics.append(f"elapsed={elapsed}s")
    if total_calls is not None:
        err_part = f" ({error_calls} errors)" if error_calls else ""
        metrics.append(f"tool_calls={total_calls}{err_part}")
    if summary.get("wall_clock_warning_sent"):
        metrics.append("80%_wall_clock_warning_sent=true")
    return f"- {', '.join(metrics)}" if metrics else ""


def _timeout_recent_line(recent: Any) -> str:
    if not isinstance(recent, list) or not recent:
        return ""
    names = []
    for entry in recent[-MAX_TIMEOUT_RECENT_TOOLS:]:
        if isinstance(entry, dict) and entry.get("tool"):
            tag = (
                "err"
                if entry.get("is_error")
                else _clip(entry.get("outcome") or "ok", 40)
            )
            names.append(f"{_clip(entry['tool'], 50)}({tag})")
        elif isinstance(entry, str) and entry.strip():
            names.append(_clip(entry, 50))
    return f"- Recent tools: {', '.join(names)}" if names else ""


def format_timeout_summary(
    summary: dict | None, *, max_chars: int = MAX_TIMEOUT_SUMMARY_CHARS
) -> str:
    """Format a structured timeout summary into compact bullet lines."""
    if not isinstance(summary, dict) or not summary:
        return ""
    lines: list[str] = []
    if metrics_line := _timeout_metrics_line(summary):
        lines.append(metrics_line)

    tool_counts = summary.get("tool_counts")
    if isinstance(tool_counts, dict) and tool_counts:
        pairs = [
            f"{_clip(name, 60)}x{int(count)}"
            for name, count in list(tool_counts.items())[:MAX_TIMEOUT_TOOL_COUNTS]
            if isinstance(count, int | float)
        ]
        if pairs:
            lines.append(f"- Top tools: {', '.join(pairs)}")

    if recent_line := _timeout_recent_line(summary.get("recent_tools")):
        lines.append(recent_line)
    if note := _clip(summary.get("note"), 260):
        lines.append(f"- Note: {note}")

    return _clip_multiline("\n".join(lines), max_chars)


def _format_dict_result(result: dict) -> str:
    parts = []
    if disp := _first_str(result.get("work_disposition"), result.get("outcome")):
        parts.append(f"disposition={_clip(disp, 40)}")
    if body := _first_str(
        result.get("summary"),
        result.get("body"),
        result.get("message"),
        result.get("status_summary"),
    ):
        parts.append(_clip(body, MAX_WORKER_FIELD_CHARS))
    if pr := _first_str(result.get("pr_url"), result.get("url")):
        parts.append(_clip(pr, 100))
    if commit := _first_str(result.get("commit"), result.get("commit_sha")):
        parts.append(f"commit={_clip(commit, 16)}")
    if parts:
        return _clip("; ".join(parts), MAX_WORKER_FIELD_CHARS)
    keys = sorted(_clip(k, 32) for k in result if k is not None)
    if not keys:
        return ""
    shown = ", ".join(keys[:_MAX_DICT_SUMMARY_KEYS])
    suffix = (
        f", +{len(keys) - _MAX_DICT_SUMMARY_KEYS} more"
        if len(keys) > _MAX_DICT_SUMMARY_KEYS
        else ""
    )
    return _clip(f"keys: {shown}{suffix}", MAX_WORKER_FIELD_CHARS)


def _worker_result_summary(worker) -> str:
    if getattr(worker, "error", ""):
        return f"error: {_clip(worker.error, MAX_WORKER_FIELD_CHARS)}"
    result = getattr(worker, "result", None)
    if not result:
        return ""
    if isinstance(result, str):
        return _clip(result, MAX_WORKER_FIELD_CHARS)
    if isinstance(result, dict):
        return _format_dict_result(result)
    if isinstance(result, list | tuple):
        return f"({len(result)} items)"
    return f"{type(result).__name__} result"


def _worker_launch_dicts(worker) -> tuple[dict, dict]:
    try:
        launch = worker.launch
    except Exception:  # noqa: BLE001 — optional OneToOne relation
        return {}, {}
    if launch is None:
        return {}, {}
    handle = launch.handle if isinstance(getattr(launch, "handle", None), dict) else {}
    request = (
        launch.request if isinstance(getattr(launch, "request", None), dict) else {}
    )
    return handle, request


def _worker_line(worker, *, active: bool) -> str:
    args = worker.args if isinstance(getattr(worker, "args", None), dict) else {}
    handle = args.get("handle") if isinstance(args.get("handle"), dict) else {}
    state = worker.state if isinstance(getattr(worker, "state", None), dict) else {}
    result = worker.result if isinstance(getattr(worker, "result", None), dict) else {}
    launch_handle, launch_request = _worker_launch_dicts(worker)

    worktree_path = _first_str(
        handle.get("path"),
        launch_handle.get("path"),
        state.get("worktree_path"),
        result.get("worktree_path"),
        handle.get("worktree"),
        launch_handle.get("worktree"),
        args.get("worktree"),
        launch_request.get("workspace"),
    )
    branch = _first_str(
        handle.get("branch"),
        launch_handle.get("branch"),
        handle.get("headRefName"),
        launch_handle.get("headRefName"),
        state.get("branch"),
        result.get("branch"),
        result.get("git_branch"),
        args.get("branch"),
        launch_request.get("branch"),
    )
    status = _clip(getattr(worker, "status", ""), 32)
    parts = [f"- `{worker.pk}` [{status}]"]
    if title := _clip(getattr(worker, "title", ""), MAX_WORKER_TITLE_CHARS):
        parts.append(title)
    meta = [
        bit
        for bit in (
            f"worktree={_clip(worktree_path, 120)}" if worktree_path else "",
            f"branch={_clip(branch, 80)}" if branch else "",
        )
        if bit
    ]
    if meta:
        parts.append(f"({', '.join(meta)})")
    detail = (
        _clip(getattr(worker, "progress", ""), MAX_WORKER_FIELD_CHARS)
        if active
        else _worker_result_summary(worker)
    )
    if detail:
        parts.append(f"— {detail}")
    return " ".join(parts)


def _workers_sections(session) -> tuple[str, str]:
    from django_ergo.conversation.models import Worker
    from django_ergo.conversation.models import WorkerStatus

    active_lines: list[str] = []
    try:
        active_qs = (
            Worker.objects.filter(
                session=session, status__in=[WorkerStatus.QUEUED, WorkerStatus.RUNNING]
            )
            .select_related("launch")
            .order_by("-created_at")
        )
        active_rows = list(active_qs[: MAX_ACTIVE_WORKERS + 1])
        active_more = len(active_rows) > MAX_ACTIVE_WORKERS
        active_lines = [
            _worker_line(w, active=True) for w in active_rows[:MAX_ACTIVE_WORKERS]
        ]
        if active_more:
            active_lines.append("- ... (more active workers; use ergo_worker_list)")
    except Exception:  # noqa: BLE001 — degrade gracefully when optional/mocked
        _log_section_error(session, "Could not load active workers for thread state")
        active_lines = []

    recent_lines: list[str] = []
    try:
        recent_qs = (
            Worker.objects.filter(
                session=session,
                status__in=[
                    WorkerStatus.COMPLETED,
                    WorkerStatus.FAILED,
                    WorkerStatus.CANCELLED,
                ],
            )
            .select_related("launch")
            .order_by(F("completed_at").desc(nulls_last=True), "-updated_at")
        )
        recent_rows = list(recent_qs[: MAX_RECENT_WORKERS + 1])
        recent_more = len(recent_rows) > MAX_RECENT_WORKERS
        recent_lines = [
            _worker_line(w, active=False) for w in recent_rows[:MAX_RECENT_WORKERS]
        ]
        if recent_more:
            recent_lines.append("- ... (older workers omitted; use ergo_worker_list)")
    except Exception:  # noqa: BLE001 — degrade gracefully when optional/mocked
        _log_section_error(session, "Could not load recent workers for thread state")
        recent_lines = []

    return "\n".join(active_lines), "\n".join(recent_lines)


def _wakes_section(session) -> str:
    from django_ergo.conversation.models import RecurringWake
    from django_ergo.conversation.models import RecurringWakeStatus
    from django_ergo.conversation.models import Wake
    from django_ergo.conversation.models import WakeStatus

    lines: list[str] = []
    try:
        for wake in Wake.objects.filter(
            session=session, status=WakeStatus.PENDING
        ).order_by("due_at")[:MAX_PENDING_WAKES]:
            note = _clip(wake.note, MAX_WAKE_NOTE_CHARS)
            lines.append(
                f"- one-shot `{wake.id}` due {_iso(wake.due_at)} "
                f"(chain {wake.chain}): {note}"
            )
    except Exception:  # noqa: BLE001
        _log_section_error(session, "Could not load one-shot wakes for thread state")

    try:
        live = [
            RecurringWakeStatus.ACTIVE,
            RecurringWakeStatus.PAUSED,
            RecurringWakeStatus.BLOCKED,
        ]
        for sched in RecurringWake.objects.filter(
            session=session, status__in=live
        ).order_by(F("next_run_at").asc(nulls_last=True))[:MAX_RECURRING_WAKES]:
            note = _clip(sched.note, MAX_WAKE_NOTE_CHARS)
            cap = (
                f"{sched.occurrences}/{sched.max_occurrences}"
                if sched.max_occurrences is not None
                else f"{sched.occurrences}"
            )
            blocked = (
                f" [blocked: {_clip(sched.blocked_reason, 80)}]"
                if sched.status == RecurringWakeStatus.BLOCKED and sched.blocked_reason
                else ""
            )
            lines.append(
                f"- recurring `{sched.id}` [{sched.status}] every "
                f"{sched.interval_seconds}s, next {_iso(sched.next_run_at)}, "
                f"runs {cap}{blocked}: {note}"
            )
    except Exception:  # noqa: BLE001
        _log_section_error(session, "Could not load recurring wakes for thread state")

    return "\n".join(lines)


def _open_prs_section(session) -> str:
    from django_ergo.conversation.models import ConversationAttachment

    lines: list[str] = []
    seen: set[str] = set()
    try:
        rows = ConversationAttachment.objects.filter(
            session=session,
            archived_at__isnull=True,
            metadata__link=GITHUB_PR,
            metadata__state__in=list(_OPEN_PR_STATES),
        ).order_by("-created_at")[: MAX_OPEN_PRS * 2]
        for row in rows:
            raw_url = str(row.url or "")
            if not raw_url or raw_url in seen:
                continue
            seen.add(raw_url)
            url = _clip(raw_url, 200)
            meta = row.metadata or {}
            repo = _clip(meta.get("repo") or "", 80)
            raw_number = meta.get("number")
            number = _clip(raw_number, 20) if raw_number is not None else ""
            ref = (
                f"{repo}#{number}"
                if repo and number
                else _clip(row.filename or raw_url, 80)
            )
            state = _clip(meta.get("state") or "open", 20)
            checks = _clip(meta.get("checks") or "", 20)
            status_bits = [state] + ([f"checks={checks}"] if checks else [])
            title = _clip(meta.get("title") or "", MAX_PR_TITLE_CHARS)
            title_part = f" {title}" if title else ""
            lines.append(f"- {ref} [{', '.join(status_bits)}]{title_part} ({url})")
            if len(lines) >= MAX_OPEN_PRS:
                break
    except Exception:  # noqa: BLE001
        _log_section_error(session, "Could not load open PRs for thread state")
    return "\n".join(lines)


def _session_todos_raw(session) -> list | None:
    from django_ergo.conversation.models import ConversationSession

    metadata = getattr(session, "metadata", None) or {}
    if (
        isinstance(session, ConversationSession)
        and getattr(session, "pk", None) is not None
    ):
        try:
            fresh = (
                ConversationSession.objects.filter(pk=session.pk)
                .values_list("metadata", flat=True)
                .first()
            )
            if isinstance(fresh, dict):
                metadata = fresh
        except Exception:  # noqa: BLE001
            _log_section_error(session, "Could not refresh todos for thread state")
    raw = metadata.get("todos")
    return raw if isinstance(raw, list) and raw else None


def _todos_section(session) -> str:
    raw = _session_todos_raw(session)
    if not raw:
        return ""
    active: list[tuple[int, dict]] = []
    completed = 0
    for idx, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "pending")
        if status == "completed":
            completed += 1
        else:
            active.append((idx, item))
    if not active:
        return ""
    lines = [
        f"- {num}. {_TODO_MARKS.get(str(item.get('status') or 'pending'), '[ ]')} "
        f"{_clip(item.get('content'), MAX_TODO_CHARS)}"
        for num, item in active[:MAX_TODOS]
    ]
    if len(active) > MAX_TODOS:
        lines.append(f"- ... (+{len(active) - MAX_TODOS} more active todos)")
    if completed:
        lines.append(f"- ({completed} completed)")
    return "\n".join(lines)


def _summary_section(session) -> str:
    try:
        compaction = latest_compaction(session)
        if compaction is None or not (compaction.summary or "").strip():
            return ""
        count = session.compactions.count()
        header = f"Compactions: {count} (through message #{compaction.upto_sequence})"
        body = _clip_multiline(compaction.summary, MAX_SUMMARY_CHARS)
        return f"{header}\n{body}"
    except Exception:  # noqa: BLE001
        _log_section_error(session, "Could not load latest compaction for thread state")
        return ""


def _timeout_section(session, *, exclude_call_id=None) -> str:
    from django_ergo.conversation.models import StructuredCall
    from django_ergo.conversation.models import StructuredCallStatus

    try:
        qs = StructuredCall.objects.filter(session=session).exclude(
            status=StructuredCallStatus.IN_PROGRESS
        )
        if exclude_call_id is not None:
            qs = qs.exclude(pk=exclude_call_id)
        last_call = qs.order_by("-created_at", "-id").first()
        if (
            last_call is None
            or last_call.status != StructuredCallStatus.FAILED
            or last_call.error_category != "timeout"
        ):
            return ""
        meta = last_call.metadata or {}
        summary = meta.get("delegate_timeout_summary")
        if not isinstance(summary, dict) and isinstance(meta.get("delegate"), dict):
            summary = meta["delegate"].get("timeout_summary")
        if isinstance(summary, dict) and summary:
            return format_timeout_summary(summary)
        fallback = build_timeout_summary(
            elapsed_seconds=float(((meta.get("delegate") or {}).get("seconds")) or 0.0),
            timeout_seconds=0.0,
            total_calls=int(meta.get("delegate_tool_call_count") or 0),
            segment_calls=int(meta.get("delegate_tool_call_count") or 0),
            steps=list((meta.get("delegate") or {}).get("tool_calls") or []),
            wall_clock_warning_sent=bool(
                meta.get("delegate_wall_clock_warning_sent", False)
            ),
            budget_warning_sent=bool(meta.get("delegate_budget_warning_sent", False)),
        )
        return format_timeout_summary(fallback)
    except Exception:  # noqa: BLE001
        _log_section_error(session, "Could not load previous timeout summary")
    return ""


def _bound_block(sections: list[tuple[str, str]], max_chars: int) -> str:
    if not sections or max_chars <= 0:
        return ""
    open_tag = "<thread-state>\n## Thread State"
    close_tag = "\n</thread-state>"
    overhead = len(open_tag) + len(close_tag)
    if max_chars <= overhead:
        return ""

    body_budget = max_chars - overhead
    assembled = ""
    truncated = False

    for heading, content in sections:
        chunk = f"\n\n### {heading}\n{content}"
        if len(assembled) + len(chunk) <= body_budget:
            assembled += chunk
            continue
        # Try to fit a clipped prefix of this section plus the truncation marker.
        remaining = body_budget - len(assembled) - len(_TRUNCATION_MARKER)
        prefix = f"\n\n### {heading}\n"
        if remaining > len(prefix) + 20:
            assembled += prefix + _clip_multiline(content, remaining - len(prefix))
        truncated = True
        break

    if truncated:
        if len(assembled) + len(_TRUNCATION_MARKER) <= body_budget:
            assembled += _TRUNCATION_MARKER
        else:
            keep = max(0, body_budget - len(_TRUNCATION_MARKER))
            assembled = assembled[:keep].rstrip() + _TRUNCATION_MARKER
            assembled = assembled[:body_budget]

    rendered = f"{open_tag}{assembled}{close_tag}"
    return rendered[:max_chars]


def render_thread_state(
    session,
    *,
    exclude_call_id=None,
    max_chars: int = THREAD_STATE_MAX_CHARS,
) -> str:
    """Render a compact, bounded ``<thread-state>`` block for ``session``.

    Returns ``""`` when no live thread state is present. Never raises on
    missing/unsaved sessions or unavailable optional relations.
    """
    if session is None or getattr(session, "pk", None) is None:
        return ""

    timeout_text = _timeout_section(session, exclude_call_id=exclude_call_id)
    active_workers, recent_workers = _workers_sections(session)
    wakes_text = _wakes_section(session)
    todos_text = _todos_section(session)
    prs_text = _open_prs_section(session)
    summary_text = _summary_section(session)

    sections = [
        (title, body)
        for title, body in (
            ("Previous Turn Timeout", timeout_text),
            ("Active Workers", active_workers),
            ("Pending Wakes", wakes_text),
            ("Active Todos", todos_text),
            ("Recent Workers", recent_workers),
            ("Open Pull Requests", prs_text),
            ("Latest Thread Summary", summary_text),
        )
        if body
    ]
    return _bound_block(sections, max_chars)
