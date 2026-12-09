"""The one table of bridge job kinds: fixed route bindings, bot tool names and media types.

Every shape the bridge expects from the Storytime bot for a kind lives here, so a
change in the bot's tool names or argument shapes is a one-line edit. Anything the
loaded bot does not provide keeps that kind CLOSED: ``queue_adapter`` preflights the
required tools (and, for the real adapter, the status projection) before any write.

The video and speech names are the ones ergo-bots PR #452 defines
(``docs/studio-video-speech-adapter-contract.md``); they are PR-only there, not deployed.
``video_queue_register_title`` is deliberately absent: registration is approval
evidence, and the bridge never mints approval or fabricates an actor.
"""

from __future__ import annotations

from dataclasses import dataclass, field

IMAGE = "image"
VIDEO = "video"
SPEECH = "speech"
KINDS = (IMAGE, VIDEO, SPEECH)
DEFAULT_KIND = IMAGE

VIDEO_SPEEDS = ("quality", "balanced", "fast", "turbo")
VIDEO_DEFAULT_SPEED = "turbo"
VIDEO_SECONDS = 5
VIDEO_ASPECT = "9:16"
VIDEO_MAX_PROMPT_CHARS = 2000
SPEECH_MAX_TEXT_CHARS = 2000
SPEECH_MAX_INSTRUCT_CHARS = 500
SPEECH_MAX_VOICE_DESCRIPTION_CHARS = 500
# The Ryan API reports no model name for the i2v graph; the queue row's model is this descriptive
# constant (59 chars; StudioBridgeJob.route_model allows 64).
VIDEO_MODEL_LABEL = "i2v graph via Ryan API (graph=i2v; model name not reported)"
MAX_INTENTS_HARD = {IMAGE: 500, VIDEO: 4, SPEECH: 8}


@dataclass(frozen=True)
class KindSpec:
    kind: str
    route_provider: str
    route_model: str  # video: the queue's own model label (server-side constant, never client-supplied)
    enqueue_tool: str
    authorize_tool: str
    status_tool: str
    auto_tool: str | None  # None: no auto-drain tool exists, so enable_auto_drain is refused
    enqueue_fixed_args: dict[str, str] = field(default_factory=dict)  # extra enqueue args (not ``job``)
    enqueue_takes_job: bool = True  # False: the job label rides inside each item as ``job``
    content_types: tuple[str, ...] = ()
    always_required: tuple[str, ...] = ()  # tools the bot must expose before the kind opens at all
    plan_text_label: str = ""
    provider_label: str = ""  # descriptive only; never used for routing

    @property
    def tools(self) -> frozenset[str]:
        names = {self.enqueue_tool, self.authorize_tool, self.status_tool}
        if self.auto_tool:
            names.add(self.auto_tool)
        return frozenset(names)


KIND_SPECS: dict[str, KindSpec] = {
    IMAGE: KindSpec(
        kind=IMAGE,
        route_provider="ryan-h3",
        route_model="h3",
        enqueue_tool="ryan_image_queue_enqueue",
        authorize_tool="ryan_image_queue_authorize_free",
        status_tool="ryan_image_queue_status",
        auto_tool="ryan_image_queue_auto",
        content_types=("image/png", "image/jpeg", "image/webp"),
        always_required=("ryan_image_queue_enqueue",),
    ),
    VIDEO: KindSpec(  # ergo-bots #452 names
        kind=VIDEO,
        route_provider="ryan_minimax",
        route_model=VIDEO_MODEL_LABEL,  # the queue row carries this descriptive label; no real model id exists
        provider_label="MiniMax (Ryan API)",
        enqueue_tool="video_queue_enqueue",
        authorize_tool="video_queue_authorize_free",
        status_tool="video_queue_status",
        auto_tool=None,
        enqueue_fixed_args={"manifest_path": ""},
        enqueue_takes_job=False,
        content_types=("video/mp4",),
        always_required=("video_queue_enqueue", "video_queue_authorize_free", "video_queue_status"),
    ),
    SPEECH: KindSpec(  # ergo-bots #452 names
        kind=SPEECH,
        route_provider="ryan-qwen-tts",
        route_model="qwen3-tts",
        enqueue_tool="ryan_speech_queue_enqueue",
        authorize_tool="ryan_speech_queue_authorize_free",
        status_tool="ryan_speech_queue_status",
        auto_tool="ryan_speech_queue_auto",
        content_types=("audio/wav",),
        always_required=("ryan_speech_queue_enqueue", "ryan_speech_queue_authorize_free", "ryan_speech_queue_status"),
    ),
}

# Every tool the bridge may ever name. Auth-bearing tools outside this set (approve,
# register_title, paid authorization) are never allowlisted.
ALL_BOT_TOOLS: frozenset[str] = frozenset().union(*(spec.tools for spec in KIND_SPECS.values()))


def spec_for(kind: str) -> KindSpec:
    return KIND_SPECS[kind]
