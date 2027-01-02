# ruff: noqa: F821, SLF001

"""Structured call calls."""

from __future__ import annotations

from ._facade import facade as _facade


@_facade().budgeted
async def run_structured_call(  # noqa: C901, PLR0913
    spec: StructuredCallSpec,
    message: str | Sequence[str | MediaPart],
    *,
    user=None,
    session: ConversationSession | None = None,
    engine: Engine | None = None,
    engine_spec: EngineSpec | None = None,
    workflow=None,
    metadata: dict | None = None,
    attachments: list[Attachment] | None = None,
    media: Sequence[MediaPart] | None = None,
    parent: StructuredCall | None = None,
    context_builder: ContextBuilder | None = None,
    allow_approvals: bool = False,
    control: TurnControl | None = None,
    compaction_engine_factory: Callable[[], Engine] | None = None,
    allow_public_compaction_factory: bool = False,
) -> StructuredCallResult:
    """Make one structured call, standalone or as a turn of ``session``.

    Failures (API errors, turn limit, unparseable output) are recorded on the
    returned call rather than raised. With ``allow_approvals``, a tool that
    needs approval pauses the call (status ``awaiting_approval``) and
    ``resume_structured_call`` continues it; otherwise such tools are
    refused. ``context_builder`` (sessions only) adds its context to every
    model call of this turn. ``control`` can steer or stop the call between
    steps (see the module docstring). A spec with a ``budget`` is held to it
    (see ``conversation.budget``): no compaction, retries or approvals, only its
    allowed tools, and each limit ends the call as ``failed`` (category ``budget``).
    """
    message_text, normalized_media = _facade()._normalize_message_and_media(
        message, media
    )
    pre_seeds = await _facade().sync_to_async(
        spec.all_pre_seeds, thread_sensitive=True
    )()
    if session is not None:
        active = await _facade()._session_engine(spec, session, engine, engine_spec)
        # A summary is a model request outside the budget. Delegated turns
        # launch a fresh headless subprocess each turn and still need rolling
        # compaction (via a non-delegated ancillary engine), except when the
        # turn is already refused or carries private/forbidden envelopes.
        delegated = bool(getattr(active, "delegates_turn", False))
        skip_delegated_compaction = False
        if delegated and spec.budget is None:
            skip_delegated_compaction = await _facade().sync_to_async(
                _facade()._should_skip_delegated_compaction, thread_sensitive=True
            )(session, active, metadata)
        if spec.budget is None and not skip_delegated_compaction:
            compacted = await _facade().maybe_compact(
                session,
                active,
                engine_factory=compaction_engine_factory,
                allow_public_factory=allow_public_compaction_factory,
            )
            if compacted is not None:
                await _facade().sync_to_async(
                    _facade()._prune_compacted_skills, thread_sensitive=True
                )(
                    spec.toolkits,
                    session,
                    active,
                    compacted.upto_sequence,
                    message_text,
                )
        pre_seeds, seed, mark_seeded = await _facade()._resolve_session_pre_seeds(
            session, spec, pre_seeds
        )
        metadata = dict(metadata or {})
        metadata["subscription"] = (
            getattr(active, "transport_type", "") == "cli"
            or getattr(active, "engine_type", "") == "antigravity"
        )
        if not delegated and mark_seeded:
            metadata["seeded"] = True
        call = await _facade().StructuredCall.objects.acreate(
            kind=spec.kind,
            user_id=session.user_id,
            session=session,
            parent=parent,
            request=message_text,
            engine_type=session.engine_type,
            model_name=(getattr(active, "model", "") or "")[:100],
            first_sequence=None
            if delegated
            else await _facade().anext_sequence(session),
            metadata=metadata,
        )
        if spec.toolkits:
            await _facade().record_kb_usage(session, spec.toolkits)
        transcript = _facade()._SessionTranscript(
            active, call, await _facade()._extra_system(spec, context_builder)
        )
        session_user, workflow = await _facade()._session_people(session)
        user = session_user
    else:
        active = engine or _facade()._engine(spec, engine_spec)
        history = list(parent.transcript) if parent is not None else []
        seed = not history or any(getattr(s, "per_turn", False) for s in pre_seeds)
        mark_seeded = False
        if history:
            pre_seeds = [s for s in pre_seeds if getattr(s, "per_turn", False)]
        call = await _facade().StructuredCall.objects.acreate(
            kind=spec.kind,
            user=user,
            parent=parent,
            request=message_text,
            engine_type=getattr(active, "engine_type", ""),
            model_name=(getattr(active, "model", "") or "")[:100],
            system_prompt=spec.system_prompt,
            metadata={
                **(metadata or {}),
                "subscription": (
                    getattr(active, "transport_type", "") == "cli"
                    or getattr(active, "engine_type", "") == "antigravity"
                ),
            },
        )
        transcript = _facade()._MemoryTranscript(active, call, history)

    run = _facade()._Run(
        active, transcript, call, spec, user, workflow, allow_approvals, control
    )
    await _facade()._record_tools(call, spec)

    seeded_once = False

    async def _seed_initial_turn() -> None:
        nonlocal seeded_once
        if seeded_once:
            return
        seeded_once = True
        await _facade()._seed_initial_call(
            session=session,
            call=call,
            transcript=transcript,
            message=message_text,
            attachments=attachments,
            media=normalized_media,
            seed=seed,
            mark_seeded=mark_seeded,
            pre_seeds=pre_seeds,
            tag_catalog=getattr(context_builder, "tag_catalog", None),
        )

    if getattr(active, "delegates_turn", False):
        return await _facade()._delegated_or_fallback(
            run,
            session=session,
            initial_seed=_seed_initial_turn,
            compaction_engine_factory=compaction_engine_factory,
            allow_public_compaction_factory=allow_public_compaction_factory,
            context_builder=context_builder,
        )
    await _seed_initial_turn()
    return await _facade()._loop(run)


async def _seed_initial_call(  # noqa: PLR0913
    *,
    session: ConversationSession | None,
    call: StructuredCall,
    transcript,
    message: str,
    attachments: list[Attachment] | None,
    media: list[MediaPart] | None = None,
    seed: bool,
    mark_seeded: bool = False,
    pre_seeds: list,
    tag_catalog=None,
) -> None:
    if session is not None:
        if (
            call.first_sequence is not None
            and await session.messages.filter(
                sequence__gte=call.first_sequence, role="user"
            ).aexists()
        ):
            return
        if call.first_sequence is None:
            call.first_sequence = await _facade().anext_sequence(session)
            update_fields = ["first_sequence"]
            if mark_seeded:
                call.metadata = {**(call.metadata or {}), "seeded": True}
                update_fields.append("metadata")
            await call.asave(update_fields=update_fields)
        await transcript.append_initial_user(message, attachments, media=media)
        active_tag_scope = (call.metadata or {}).get("active_tag_scope") or ()
        if active_tag_scope:
            from django_ergo.conversation.message_tags import set_message_tags

            user_msg = (
                await session.messages.filter(
                    sequence__gte=call.first_sequence, role="user"
                )
                .order_by("sequence")
                .afirst()
            )
            if user_msg is not None:
                await _facade().sync_to_async(set_message_tags, thread_sensitive=True)(
                    user_msg,
                    add=list(active_tag_scope),
                    source="lens",
                    catalog=tag_catalog,
                    ignore_unknown=tag_catalog is None,
                )
        if (call.metadata or {}).get("thread_message"):
            await _facade().sync_to_async(
                _facade()._lifecycle_thread_turn, thread_sensitive=True
            )(call, "started")
    else:
        await transcript.append_user(message, attachments, media=media)
    if seed and pre_seeds:
        await transcript.append_tool_exchange(await _facade()._run_pre_seeds(pre_seeds))
