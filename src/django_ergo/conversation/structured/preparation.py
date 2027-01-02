# ruff: noqa: F821, SLF001

"""Structured call preparation."""

from __future__ import annotations

from ._facade import facade as _facade


def _policy_refusal(exc: BaseException | None) -> bool:
    """A private-inference PolicyError, itself or wrapped (an SDK turns
    transport errors into APIConnectionError)."""
    seen = set()
    while exc is not None and id(exc) not in seen:
        if any(cls.__name__ == "PolicyError" for cls in type(exc).__mro__):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


def _error_category(exc: BaseException) -> str:
    if _facade()._policy_refusal(exc):
        return "policy"
    if _facade().is_uncertain_transport_error(exc):
        return "uncertain_transport"
    for cls in type(exc).__mro__:
        if cls.__name__ in _facade()._ERROR_CATEGORIES:
            return _facade()._ERROR_CATEGORIES[cls.__name__]
    return "other"


def _is_transient(exc: BaseException) -> bool:
    if _facade()._policy_refusal(exc) or _facade().is_uncertain_transport_error(exc):
        return False
    return any(cls.__name__ in _facade()._TRANSIENT_ERRORS for cls in type(exc).__mro__)


def _is_retryable_rate_limit(exc: BaseException) -> bool:
    """True for transient 429 rate limits (never daily/billing quota exhaustion)."""
    if _facade()._policy_refusal(exc) or _facade().is_uncertain_transport_error(exc):
        return False
    if getattr(exc, "exhausted", False):
        return False
    if any(cls.__name__ == "RateLimitError" for cls in type(exc).__mro__):
        return True
    return _facade().extract_status_code(exc) == 429  # noqa: PLR2004


async def _record_tools(call: StructuredCall, spec: StructuredCallSpec) -> None:
    """Keep the names of the tools this call could use, for inspection later."""
    adapter = _facade().ClaudeToolAdapter()

    def names():
        # The output tool is how the call returns its result, not a tool the
        # model chooses to use, so it isn't listed.
        return [
            schema["name"]
            for toolkit in spec.toolkits
            for schema in toolkit.get_tools_schema(adapter)
        ]

    tools = await _facade().sync_to_async(names)()
    if tools or "tools" in (call.metadata or {}):
        call.metadata = {**(call.metadata or {}), "tools": tools}
        await call.asave(update_fields=["metadata"])


async def _run_pre_seeds(pre_seeds: list[PreSeedCall]) -> list[SeededToolCall]:
    calls = []
    # Unique per run: seeds repeat in every turn that pre-seeds, and a chat's tool ids should not.
    batch = _facade().uuid.uuid4().hex[:8]
    for index, seed in enumerate(pre_seeds):
        try:
            result = await _facade().sync_to_async(seed.handler, thread_sensitive=True)(
                seed.tool_input
            )
        except Exception:  # noqa: BLE001
            _facade().log.warning(
                "pre-seed %r raised; skipping", seed.tool_name, exc_info=True
            )
            continue
        calls.append(
            _facade().SeededToolCall(
                tool_use_id=f"preseed_{batch}_{index}",
                name=seed.tool_name,
                input=seed.tool_input,
                result=result,
            )
        )
    return calls


async def _with_retry(
    make_call,
    *,
    initial_kind: AttemptKind = "initial",
    retry_rate_limits: bool = False,
    on_attempt: Callable[..., None] | None = None,
):
    """Await ``make_call()``, retrying transient failures.

    Neither transcript writes anything until the call succeeds, so a retry
    never duplicates history. ``UncertainTransportError`` (and uncertain
    post-dispatch transport errors) NEVER retry.
    """
    attempt = 0
    while True:
        kind: AttemptKind = initial_kind if attempt == 0 else "transport_retry"
        try:
            result = await make_call()
        except BaseException as e:
            if on_attempt is not None:
                on_attempt(kind=kind, succeeded=False, err=e)
            if _facade().is_uncertain_transport_error(e) or not isinstance(
                e, Exception
            ):
                raise
            if not _facade().automatic_request_retries.get():
                raise
            retryable = _facade()._is_transient(e) or (
                retry_rate_limits and _facade()._is_retryable_rate_limit(e)
            )
            if not retryable or attempt >= len(_facade().RETRY_DELAYS):
                raise
            delay = _facade().RETRY_DELAYS[attempt]
            attempt += 1
            _facade().log.warning(
                "structured call attempt %d failed, retrying in %ss: %s",
                attempt,
                delay,
                e,
            )
            await _facade().asyncio.sleep(delay)
        else:
            if on_attempt is not None:
                on_attempt(kind=kind, succeeded=True, err=None)
            return result


def _normalize_message_and_media(
    message: str | Sequence[str | MediaPart],
    media: Sequence[MediaPart] | None = None,
) -> tuple[str, list[MediaPart]]:
    """Normalize ``message`` (str or sequence of str/MediaPart) plus explicit ``media``."""
    extracted_media: list[MediaPart] = []
    if isinstance(message, str):
        text = message
    elif isinstance(message, bytes | bytearray):
        msg = "message must be a str or sequence of str/MediaPart, not bytes"
        raise TypeError(msg)
    else:
        text_parts: list[str] = []
        for item in message:
            if isinstance(item, str):
                text_parts.append(item)
            elif isinstance(item, _facade().MediaPart):
                extracted_media.append(item)
            else:
                msg = (
                    "sequence message items must be str or MediaPart, "
                    f"got {type(item).__name__}"
                )
                raise TypeError(msg)
        text = "\n".join(part for part in text_parts if part)
    for part in media or ():
        if not isinstance(part, _facade().MediaPart):
            msg = f"media items must be MediaPart, got {type(part).__name__}"
            raise TypeError(msg)
        extracted_media.append(part)
    return text, extracted_media


def _media_to_attachments(media: Sequence[MediaPart]) -> list[Attachment]:
    from django_ergo.conversation.attachments import Attachment

    return [
        Attachment(
            media_type=part.mime_type,
            data=part.data,
            url=part.uri or "",
            filename=part.filename,
            metadata={
                "media_part": {
                    "mime_type": part.mime_type,
                    **({"uri": part.uri} if part.uri is not None else {}),
                    **({"filename": part.filename} if part.filename else {}),
                }
            },
        )
        for part in media
    ]
