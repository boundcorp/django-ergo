# Realtime Voice (Mode B)

> Historical documentation: realtime voice calls have been retired. Composer dictation remains available; see [Voice input](ergonaut.md#voice-input).

Realtime voice in Ergonaut is an **opt-in, Mode B-only** pipeline, separate from composer dictation. Wake-word detection and a general Stage are out of scope. Django holds session state, finalized text, and task references; LiveKit carries real-time WebRTC audio, not durable memory. No audio recordings are stored by this code.

## Mode B-only architecture

Voice v2 runs exclusively on the Mode B speech pipeline (`ergonaut/realtime_voice_text.py`, `ergonaut/realtime_voice_text_bridge.py`, `ergonaut/realtime_voice_formatter.py`, `ergonaut/realtime_voice_tts.py`):

1. **VAD + session-scoped batch STT (`OriginatingThreadSTT`)**:
   - Silero VAD buffers and finalizes each spoken utterance from the initiating owner's microphone track only (`RoomOptions(participant_identity=owner, text_input=False)`). Room/assistant output tracks never feed STT, and SDK AEC warmup input suppression is disabled (`aec_warmup_duration=None`) so early barge-in reaches STT.
   - Before calling STT, `begin_utterance()` atomically reserves a durable identity `(claim_id, utterance_id)` in `RealtimeVoiceLedgerEntry` (namespace `text_turn`). No audio is persisted.
   - `stt_prompt_for_session()` builds a bounded (`<= 600` chars) STT context hint strictly from the originating chat session (bot name, thread title, and up to 4 recent text message snippets). It never includes system prompts, bot instructions, or other threads.
   - `openai_transcription()` transcribes the WAV batch (chunked if longer than `CHUNK_SECONDS`) using `VOICE_TRANSCRIPTION_MODEL` and either `DJANGO_ERGO["VOICE_TRANSCRIPTION_BASE_URL"]` or OpenAI's endpoint, enforcing existing transcription rate limits, size/duration caps, and `assert_public_endpoint` (which rejects Fireworks private inference pools).
2. **Normal originating-thread execution (`finish_utterance`)**:
   - Finalized transcript text is submitted once via `messaging.send(None, session.chat, text, ...)` with `voice_execution_mode="normal_thread"`, `tool_execution_policy="at_most_once"`, `model_retry_policy="never"`, and the authenticated owner's `message_author` identity.
   - Each utterance enters the originating chat's normal engine/context/tools/ACL/approval queue. Action approvals remain in the originating thread's normal approval UI/API; speech never approves an action.
   - At most **4 requests** (`MAX_INFLIGHT = 4`) may be in flight per active voice session (queued, delivered, or waiting for approval); there is no cumulative lifetime request cap or fixed call-duration deadline.
   - Same-identity replay returns the original message; conflicting text fails closed. Late STT results, stale bridge claims, revoked access, or provider errors call `fail_utterance()` and cannot submit new work. Accepted work survives audio interruption, disconnect, standby, and explicit End.
   - Speech onset (`user_state_changed` -> `"speaking"`) interrupts active/queued TTS playback only (`session.interrupt(force=True)`), never accepted thread work.
   - Background `Worker` tasks launched from voice-originated turns retain `Worker.originating_message` so causal updates and completions map back to the originating voice root, while unrelated launch-thread worker reports are labeled as observations (`observation=True`).
3. **Deterministic speech formatting (`format_for_speech`)**:
   - Before TTS playback, `realtime_voice_formatter.format_for_speech()` converts rich markdown replies into concise spoken prose (default `max_chars=1200`, ending truncated replies with `"The full details are in the chat."`), while preserving the full markdown reply in the originating chat thread.
   - Code blocks (including indented, list-nested, multi-backtick, tilde, and unclosed fences) are replaced with `"I shared a code block in the chat."` / `"I shared code blocks in the chat."`, tables are summarized or replaced, URLs become `"a link to <host>"`, UUIDs become `"that ID"`, and commit SHAs become `"that commit"`.
4. **Pluggable TTS (`realtime_voice_tts.py`)**:
   - TTS is dispatched through the `TTSProvider` registry (`register_tts_provider`, `get_tts_provider`, `configured_tts_settings`).
   - Default provider is `elevenlabs` (`ElevenLabsTTSProvider`, `is_cloud=True`), defaulting to model `eleven_flash_v2_5` and voice `JBFqnCBsd6RMkjVDRZzb` (`george`, with premade name mapping or direct voice ID pass-through), authenticated via `ELEVENLABS_API_KEY`.
   - `record_synthesis()` logs usage-only `StructuredCall(kind="voice_synthesis")` records with character counts and list-price estimates when priced (`eleven_flash_v2_5`, `eleven_flash_v2`, `eleven_turbo_v2_5`, `eleven_turbo_v2` at $40/1M chars); unknown models remain `unpriced=True`.

## Owner-scoped authorization and private-bot privacy boundary

Voice v2 uses **owner-scoped authorization** configured in `ergonaut.settings.project` (shared identically by web and bridge). Per-UUID JSON allowlists (`REALTIME_VOICE_THREAD_EXECUTION_AUTHORIZATIONS`, `REALTIME_VOICE_TEXT_AGENT_MEDIA_AUTHORIZATIONS`) are retired and ignored.

- `REALTIME_VOICE_ENABLED` (default `false`): global kill switch checked by both web and bridge.
- `REALTIME_VOICE_USERS` (comma-separated exact usernames, default empty): allowlist of owners permitted to use realtime voice. Everyone else receives `enabled: false` from `/api/realtime-voice/config` and `404` from voice endpoints.
- Thread ownership: only the chat owner (`chat.user_id == user.pk`) with bot access (`get_bot(chat.bot_name, user)`) may start or join a voice session on any of their non-completed chats or threads.
- **Private-bot boundary**: `is_private_bot(bot, chat)` checks `bot.definition.private`, `bot.private_pool`, private engine types, private model namespaces (`names_private_model`), and `pools.bot_policy_names` / `pools.privacy_for`. For private bots, `voice_authorization()` refuses both session creation (`409`), room token issuance (`409`), and bridge admission if **either** STT or TTS is cloud-hosted, returning:
  - `"Voice requires local/private STT and TTS for private bots."` (`PRIVATE_BOT_REFUSAL`).
- **STT cloud detection (`stt_is_cloud()`)**: always inspects the effective STT endpoint URL (`DJANGO_ERGO["VOICE_TRANSCRIPTION_BASE_URL"] or effective_openai_base_url()`). An endpoint is local only when `_is_local_url(url)` is true (`localhost`, `127.0.0.1`, `::1`, `.local`, `.internal`, `.svc`, `.svc.cluster.local`, or RFC1918/loopback IP). Setting `VOICE_TRANSCRIPTION_PROVIDER="local"` without a local base URL still targets OpenAI cloud and is treated as cloud.
- **STT model validation**: when `stt_is_cloud()` is true, `VOICE_TRANSCRIPTION_MODEL` must be in `TRANSCRIPTION_PRICES` (`gpt-transcribe`, `gpt-4o-mini-transcribe`, `whisper-1`). When `not stt_is_cloud()` (a local STT endpoint is configured), any non-empty `VOICE_TRANSCRIPTION_MODEL` (such as `whisper-large-v3`) is accepted. `assert_public_endpoint()` still blocks Fireworks private inference pools (`*.fireworks.ai`).

## Configuration and settings (`ergonaut.settings.project`)

Web, workers, and `voice-bridge` all run with `DJANGO_SETTINGS_MODULE=ergonaut.settings.project` (replacing the retired `ergonaut.settings.voice_live_test`). Web and bridge must share matching voice configuration.

| Setting / Env Var | Default | Purpose |
| --- | --- | --- |
| `DJANGO_SETTINGS_MODULE` | `ergonaut.settings.project` | Single settings module for web, workers, and bridge |
| `REALTIME_VOICE_ENABLED` | `false` | Global kill switch for web and bridge |
| `REALTIME_VOICE_STANDBY_ENABLED` | `false` | Enables explicit standby and manual resume |
| `REALTIME_VOICE_USERS` | empty | Comma-separated allowlist of exact usernames |
| `REALTIME_VOICE_ROOM_PREFIX` | `voice-` | LiveKit room name prefix (`<prefix><session_id>`) |
| `REALTIME_VOICE_AGENT_NAME` | `ergo-voice` | LiveKit agent dispatch name |
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | empty | LiveKit server URL and token signing credentials |
| `REALTIME_VOICE_TTS_PROVIDER` | `elevenlabs` | Registered TTS provider name |
| `REALTIME_VOICE_TTS_MODEL` | `eleven_flash_v2_5` | TTS model passed to the provider |
| `REALTIME_VOICE_TTS_VOICE` | `JBFqnCBsd6RMkjVDRZzb` | TTS voice name or provider voice ID |
| `ELEVENLABS_API_KEY` | empty | Required when using the default `elevenlabs` TTS provider |
| `VOICE_TRANSCRIPTION_MODEL` | `gpt-transcribe` | STT model (`TRANSCRIPTION_PRICES` for cloud, non-empty for local STT) |
| `VOICE_TRANSCRIPTION_BASE_URL` | empty | Optional OpenAI-compatible/local Whisper STT base URL (`DJANGO_ERGO["VOICE_TRANSCRIPTION_BASE_URL"]`) |
| `VOICE_OPENAI_API_KEY_ENV` | empty | Explicit env var name for OpenAI STT key (`OPENAI_API_KEY` fallback when unset) |
| `VOICE_TRANSCRIPTION_MAX_DURATION` | `3600` | Max seconds per utterance/recording |
| `VOICE_TRANSCRIPTION_MAX_BYTES` | `188743680` (180 MiB) | Max WAV bytes per utterance |
| `VOICE_TRANSCRIPTION_TIMEOUT` | `30` | STT request timeout in seconds |
| `VOICE_TRANSCRIPTION_PER_MINUTE` / `VOICE_TRANSCRIPTION_PER_DAY` | `5` / `100` | Existing per-user transcription rate limits |

## Adapter, bridge, and hosted deployment (Octo)

The isolated bridge environment (`ergonaut/realtime-voice-requirements.txt`) pins:
- `livekit-agents==1.8.11`
- `livekit-plugins-elevenlabs==1.8.11`
- `livekit-plugins-silero==1.8.11`
- `httpx==0.29.0`
- `redis==8.1.0`
- `openai==3.49.0` (isolated from Ergo's `<3` constraint via `/app/.voice-venv` in `ergonaut/Dockerfile`)

Example isolated local bridge venv setup from repository root:

```sh
uv venv --python 3.12 .voice-venv
uv pip install --python .voice-venv/bin/python -r ergonaut/realtime-voice-requirements.txt \
  -e . -e ./ergonaut
```

On Octo (namespace `ergonaut`, manifests in `boundcorp/infra-octo`, `kubernetes/apps/ergonaut/app/`):
- Deployment `voice-bridge` runs one replica (`Recreate`, pinned to the same release image as web/workers) executing `/app/.voice-venv/bin/python -m ergonaut.realtime_voice_bridge start` with `DJANGO_SETTINGS_MODULE=ergonaut.settings.project`.
- Readiness probe `:8081/` returns 200 while registered with LiveKit; `:8081/worker` reports agent name and active jobs.
- Room tokens expire in 5 minutes, permit microphone publishing only (`can_publish_sources=["microphone"]`, `can_publish_data=False`), and dispatch `REALTIME_VOICE_AGENT_NAME`.
- A bridge renews its 120-second liveness lease (`BRIDGE_LEASE_SECONDS`) every 5 seconds; abandoned workers are reaped under row lock when the lease expires.

**Kill switch.** Set `REALTIME_VOICE_ENABLED: "false"` in `ergonaut-config` and restart web and `voice-bridge` (`kubectl --context octo -n ergonaut rollout restart deploy/web deploy/voice-bridge`); no image deploy is needed. For an immediate stop before config commits land, `kubectl --context octo -n ergonaut scale deploy/voice-bridge --replicas=0` stops bridge joins (Flux restores the replica on its next reconcile, so commit the flag too). Persisted Django history and already queued bot work remain intact.

## Dedicated voice page, playback, and diagnostics

Voice belongs to `/s/<launch-chat-id>/voice`, entered from the thread's top-bar options. Opening the page does not activate the microphone; **Start call** and manual **Resume** are explicit.

- **Playback and output routing**: remote assistant audio stays on HTML audio elements (`webAudioMix=false`), with `setSinkId` applied only when supported (`unsupported` browsers show OS/phone routing guidance). **Enable sound** triggers `room.startAudio()` inside the user tap when browser autoplay policy blocks playback.
- **Browser reports**: the page posts bounded playback transitions (`track_subscribed`, `playback_started`, `playback_blocked`, `playback_failed`, `sound_enabled`, `audio_arriving`, `turn_unplayed`) to `POST /api/realtime-voice/sessions/{id}/client-audio` (up to 40 per active session) and transport facts (`browser_disconnected`, `browser_visibility`, `browser_pagehide`) to `POST /api/realtime-voice/sessions/{id}/client-lifecycle`.
- **Close-cause diagnostics**: `RealtimeVoiceLifecycle` records allowlisted close reasons, WebSocket/RTC close codes, SDK exception classes, bridge exit markers, and lease expiry with server `observed_at` timestamps and `bridge_claim_id` correlation without retaining transcripts, audio, or credentials.
- **Microphone recovery**: **Recover microphone** appears only on a classified capture error and restarts or reacquires the track on explicit user click. **Check existing microphone locally** samples at most 1 second of the existing track locally in an isolated analyser without sending audio.
- **Explicit standby (`REALTIME_VOICE_STANDBY_ENABLED`)**: when enabled consistently on web and bridge, **Standby while waiting** waits until Silero VAD is idle and no STT recognition or TTS playback is active (`not assistant.user_speaking and not recognizer.pending and not assistant.outputs`), closes the LiveKit bridge cleanly, and preserves the logical session indefinitely until manual **Resume**. Unexpected disconnects, errors, or explicit **End call** remain terminal for the voice session (while keeping already-accepted thread work running).

### Composer Stop and Send

Ordinary composer dictation (`ergonaut/api/voice.py`) is independent of realtime voice calls:
- **Stop** ends capture, awaits final transcription, and inserts text into the editable draft without sending.
- **Send** stops any recording, awaits finalization, and invokes the normal send handler once.

## Retired Mode A and historical baselines (not active)

The following components from earlier prototypes are **retired and removed** in Voice v2 Mode B-only. Do not configure or prescribe them for current deployments:

- **Retired Mode A (`gpt-live-1`, `realtime_voice_interpreter.py`, A/B picker)**: the native OpenAI `GPTLiveModel` duplex interpreter, `ergo_voice_intent` function-calling envelope ledger, `voice_mode == "native"` sessions, and UI A/B mode selection have been removed. Existing `native` session tokens return `409 Legacy native voice mode is retired; start a new voice session.`
- **Retired OpenAI TTS voice pipeline flags (`REALTIME_VOICE_TEXT_AGENT_ENABLED`, `REALTIME_VOICE_TEXT_AGENT_TTS_MODEL`, `REALTIME_VOICE_TEXT_AGENT_TTS_VOICE`, `REALTIME_VOICE_TEXT_AGENT_MEDIA_AUTHORIZATIONS`)**: replaced by unconditional Mode B with `REALTIME_VOICE_TTS_PROVIDER/_MODEL/_VOICE` (defaulting to ElevenLabs `eleven_flash_v2_5`). `tts-1`, `tts-1-hd`, and `gpt-4o-mini-tts` are no longer configured through those retired flags.
- **Retired per-UUID JSON allowlists (`REALTIME_VOICE_THREAD_EXECUTION_AUTHORIZATIONS`)**: replaced by owner-scoped `REALTIME_VOICE_ENABLED` + `REALTIME_VOICE_USERS` and private-bot cloud refusal (`PRIVATE_BOT_REFUSAL`).
- **Retired settings module (`ergonaut.settings.voice_live_test`) and `REALTIME_VOICE_DELEGATION_BUDGET`**: `voice_live_test.py` and the read-only 40k/1.5k-token `gpt-6-luna` lookup budget are deleted; web, workers, and bridge all use `ergonaut.settings.project`.
- **Historical November 2026 notes**: earlier audit logs and incident notes (2026-11-11 through 2026-11-17) are preserved in [realtime-voice-progress.md](realtime-voice-progress.md), [realtime-voice-causal-review.md](realtime-voice-causal-review.md), and [realtime-voice-audit-20261113.md](realtime-voice-audit-20261113.md) for historical context only.
