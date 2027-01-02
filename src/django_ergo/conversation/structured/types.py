# ruff: noqa: F821, SLF001

"""Structured call types."""

from __future__ import annotations

from ._facade import facade as _facade


def _submit_nudge(tool_name: str, events) -> str:
    """Ask for the output tool after a plain-text answer, keeping that answer.

    Without the text, models often resubmit an earlier turn's answer. An
    empty response isn't an answer: asking for a "final answer" there makes
    the model give up on work it was in the middle of, so it is asked to
    carry on instead.
    """
    text = "".join(e.text for e in events if e.event_type == "text" and e.text)
    text = text.strip()
    if not text:
        return (
            "Your last response was empty. Carry on with the latest message: "
            f"use your tools for any work that's left, then call {tool_name} "
            "when you're done."
        )
    return (
        f"Your last message was plain text, which isn't delivered. Call the "
        f"{tool_name} tool now with that answer to the latest message (not an "
        f"earlier one). Your plain text was:\n\n{text[:4000]}"
    )


class StructuredCallError(RuntimeError):
    """Raised for misuse (bad spec, revising across engines), not model failures.

    Model and tool failures are recorded on the StructuredCall row.
    """


@_facade().dataclass
class PreSeedCall:
    """A tool call run by the server and written into history before the first model call.

    The model sees the result as if it had called the tool itself. A handler
    that raises is logged and skipped.
    """

    tool_name: str
    tool_input: dict
    handler: Callable[[dict], Any]
    per_turn: bool = False


@_facade().dataclass
class StructuredCallSpec:
    kind: str
    system_prompt: str = ""
    response_model: type[BaseModel] | None = None
    output_parser: Callable[[str], Any] | None = None
    toolkits: list[Toolkit] = _facade().field(default_factory=list)
    pre_seeds: list[PreSeedCall] = _facade().field(default_factory=list)
    # Seed every turn instead of once per session, for sessions whose model
    # calls only carry the current turn natively (window chats).
    pre_seed_each_turn: bool = False
    max_turns: int = 10
    # Spend the last allowed turn on the answer: only the output tool is
    # offered, with a note to report what was done and what's left, so a long
    # turn ends with a reply instead of TURN_LIMITED.
    wrap_up: bool = False
    max_tokens: int | None = None
    # Optional explicit thinking configuration (0 is valid for thinking_budget).
    thinking_level: str | None = None
    thinking_budget: int | None = None
    # Optional cap on output validation retries (0..MAX_VALIDATION_RETRIES).
    # None preserves legacy behavior (bounded only by max_turns).
    max_validation_retries: int | None = None
    # When True, retry non-exhausted 429 RateLimitError responses as transport retries.
    # Defaults to False on legacy StructuredCallSpec so multi-model routing fails over fast.
    retry_rate_limits: bool = False
    output_tool_name: str = _facade().DEFAULT_OUTPUT_TOOL
    # Turns a plain-text answer into the output tool's arguments. With it, a
    # response that ends in text instead of the output tool is taken as the
    # answer (stored as that tool call) rather than nudged to call the tool.
    text_output: Callable[[str], dict] | None = None
    # Runs on a valid output before it is accepted (on the tool's thread);
    # a ValueError is returned to the model, which can call the tool again.
    output_check: Callable[[BaseModel], None] | None = None
    # An opt-in hard budget (see conversation.budget). None = the call runs as it
    # always did. With one, the loop enforces turns, input and output tokens, a
    # deadline and an allowlist of tools, never retries and never pauses for approval.
    budget: TurnBudget | None = None

    def all_pre_seeds(self) -> list[PreSeedCall]:
        """The spec's own pre-seeds, then each toolkit's."""
        return [*self.pre_seeds, *(s for kit in self.toolkits for s in kit.pre_seeds())]

    def __post_init__(self):
        if self.response_model is not None and self.output_parser is not None:
            msg = "Pass response_model or output_parser, not both"
            raise _facade().StructuredCallError(msg)
        if self.max_validation_retries is not None:
            if (
                isinstance(self.max_validation_retries, bool)
                or not isinstance(self.max_validation_retries, int)
                or self.max_validation_retries < 0
                or self.max_validation_retries > _facade().MAX_VALIDATION_RETRIES
            ):
                msg = (
                    "max_validation_retries must be an integer between 0 and "
                    f"{_facade().MAX_VALIDATION_RETRIES}"
                )
                raise _facade().StructuredCallError(msg)
        if self.thinking_budget is not None:
            self.thinking_budget = _facade().validate_thinking_budget(
                self.thinking_budget
            )
        if self.thinking_level is not None:
            self.thinking_level = _facade().validate_thinking_level(self.thinking_level)

    def parse_text(self, text: str) -> Any:
        parser = self.output_parser or _facade().json.loads
        return parser(text)


@_facade().dataclass
class SteeringMessage:
    """A message from the user that arrived while the call was running."""

    text: str
    attachments: list[Attachment] | None = None
    author: dict | None = None


@_facade().dataclass
class TurnSignal:
    """What a TurnControl wants at a step boundary.

    With ``stop``, any ``messages`` are still added to the history, then the call stops.
    """

    stop: bool = False
    messages: list[SteeringMessage] = _facade().field(default_factory=list)


class TurnControl(_facade().Protocol):
    """Checked before each model call; see the module docstring.

    A control may also have a synchronous ``pending() -> bool``: whether a
    stop or message is waiting, without taking it. An automatically approved
    tool call checks it on the tool's thread right before it starts; with a
    control that lacks it, nothing is approved automatically.
    """

    async def check(self) -> TurnSignal: ...


@_facade().dataclass
class StructuredCallResult:
    call: StructuredCall
    parsed: Any = None
    approvals: list[PendingApproval] = _facade().field(default_factory=list)
    attempts: tuple[AttemptTelemetry, ...] = ()

    @property
    def session(self) -> ConversationSession | None:
        return self.call.session

    @property
    def status(self) -> str:
        return self.call.status

    @property
    def ok(self) -> bool:
        return self.call.status == _facade().StructuredCallStatus.COMPLETED

    @property
    def error(self) -> str:
        return self.call.error


def _wants_container(annotation: Any) -> bool:
    """True when a field takes a list, dict or model and never a plain str."""
    args = _facade().get_args(annotation)
    if (
        args
        and str not in args
        and _facade().get_origin(annotation) not in (list, dict)
    ):
        # Optional[...] and other unions: look through to the members.
        return any(_facade()._wants_container(a) for a in args if a is not type(None))
    origin = _facade().get_origin(annotation) or annotation
    return origin in (list, dict) or (
        isinstance(origin, type) and issubclass(origin, _facade().BaseModel)
    )


def _decode_json_fields(response_model: type[BaseModel], arguments: dict) -> dict:
    """Unwrap list, dict and model fields the model sent as JSON strings.

    Models sometimes pass ``"[\\"a\\", \\"b\\"]"`` where the schema asks for a
    list. Decoding it here saves a validation round trip that would resend
    the whole output.
    """
    if not isinstance(arguments, dict):
        return arguments
    fixed = dict(arguments)
    for name, info in response_model.model_fields.items():
        key = info.alias or name
        value = fixed.get(key)
        if not isinstance(value, str) or not _facade()._wants_container(
            info.annotation
        ):
            continue
        try:
            decoded = _facade().json.loads(value)
        except ValueError:
            continue
        if isinstance(decoded, list | dict):
            fixed[key] = decoded
    return fixed


class StructuredOutputToolkit(_facade().Toolkit):
    """Exposes one tool whose input schema is a Pydantic model.

    A valid call is kept in ``accepted``; an invalid one raises ValueError so
    the runner returns the validation error to the model.
    """

    def __init__(
        self,
        response_model: type[BaseModel],
        tool_name: str,
        check: Callable[[BaseModel], None] | None = None,
    ):
        self.response_model = response_model
        self.tool_name = tool_name
        self.check = check
        self.accepted: BaseModel | None = None
        self.validation_failures: int = 0

    def has_tool(self, tool_name: str) -> bool:
        return tool_name == self.tool_name

    def get_tools_schema(self, adapter: ToolAdapter) -> list[dict]:
        schema = self.response_model.model_json_schema()
        description = (
            f"Submit your final answer as a {self.response_model.__name__}. "
            "Call this exactly once, when you are done."
        )
        if isinstance(adapter, _facade().OpenAIToolAdapter):
            return [
                {
                    "type": "function",
                    "function": {
                        "name": self.tool_name,
                        "description": description,
                        "parameters": schema,
                    },
                }
            ]
        return [
            {
                "name": self.tool_name,
                "description": description,
                "input_schema": schema,
            }
        ]

    def execute_tool(self, tool_name: str, arguments: dict) -> str:
        arguments = _facade()._decode_json_fields(self.response_model, arguments)
        try:
            parsed = self.response_model.model_validate(arguments)
        except _facade().ValidationError as e:
            self.validation_failures += 1
            msg = (
                f"Output failed validation: {e}. "
                f"Fix the errors and call {self.tool_name} again."
            )
            raise ValueError(msg) from e
        if self.check is not None:
            # The spec's own rule (a ValueError goes back to the model).
            try:
                self.check(parsed)
            except ValueError:
                self.validation_failures += 1
                raise
        self.accepted = parsed
        return _facade().OUTPUT_ACCEPTED

    def render_overview(self) -> str:
        return ""
