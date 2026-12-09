"""In-repo fake of the exact Storytime video and speech table shapes (ergo-bots PR #452).

Field names, states, origin/evidence layout and absolute output paths mirror
``storytime/tables.py`` and the video/speech queue tools there. ``TableBackedAdapter`` is a
test-only adapter: the bot tool stand-ins write these tables (like the real tools), and the
bridge reads them back through the REAL ``StorytimeBotQueueAdapter`` projection.
"""

from __future__ import annotations

import hashlib
import io
import json
import wave
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from ergonaut.studio_bridge import kinds
from ergonaut.studio_bridge.queue_adapter import (
    FREE_COST_BASIS,
    FixtureRenderQueueAdapter,
    StorytimeBotQueueAdapter,
)

MP4_BYTES = b"\x00\x00\x00\x18ftypisom\x00\x00\x02\x00isomiso2" + b"\x00" * 256


def wav_bytes(frames: int = 2400, rate: int = 24000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        w.writeframes(b"\0\0" * frames)
    return buf.getvalue()


class Row(SimpleNamespace):
    def save(self, **_kw: Any) -> None:  # the bridge must never write: any save is a test failure
        raise AssertionError("bridge wrote to a bot table")


class QS:
    def __init__(self, rows: list[Row]):
        self.rows = rows

    def filter(self, **kw: Any) -> QS:
        def ok(row: Row) -> bool:
            for key, want in kw.items():
                name, _, op = key.partition("__")
                got = getattr(row, name)
                if op == "in" and got not in want:
                    return False
                if op == "startswith" and not str(got).startswith(want):
                    return False
                if op == "" and got != want:
                    return False
            return True

        return QS([r for r in self.rows if ok(r)])

    def order_by(self, *names: str) -> QS:
        rows = list(self.rows)
        for name in reversed(names):
            rows.sort(key=lambda r, n=name.lstrip("-"): getattr(r, n), reverse=name.startswith("-"))
        return QS(rows)

    def first(self) -> Row | None:
        return self.rows[0] if self.rows else None

    def exists(self) -> bool:
        return bool(self.rows)

    def __iter__(self):
        return iter(self.rows)


class Table:
    def __init__(self) -> None:
        self.rows: list[Row] = []
        self._pk = count(1)
        self.objects = SimpleNamespace(
            filter=lambda **kw: QS(self.rows).filter(**kw),
        )

    def add(self, **fields: Any) -> Row:
        row = Row(pk=next(self._pk), **fields)
        self.rows.append(row)
        return row


def video_row(**over: Any) -> dict[str, Any]:
    base = dict(
        intent_id="",
        lane="ryan_minimax",
        route="ryan_minimax",
        project="",
        episode="",
        revision=1,
        attempt=1,
        approval="",
        prompt_sha256="p" * 64,
        first_frame_sha256="f" * 64,
        state="queued",
        remote_job_id=None,
        output="",
        sha256="",
        size_bytes=None,
        probe={},
        derivative="",
        derivative_sha256="",
    )
    base.update(over)
    return base


def speech_row(**over: Any) -> dict[str, Any]:
    base = dict(
        intent_id="",
        project="",
        episode="",
        fingerprint="",
        origin={},
        authorization={},
        state="queued",
        provider_ref="",
        output="",
        sha256="",
        bytes=None,
        duration_s=None,
        sample_rate=None,
        channels=None,
    )
    base.update(over)
    return base


class FakeBot:
    """Forwards to the real test bot, but with bot tables and a ``local_shell`` root."""

    def __init__(self, real: Any, tables: dict[str, Table], root: Path):
        self._real, self._tables, self._root = real, tables, root
        self.name = real.name

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    def table(self, name: str) -> Table:
        if name not in self._tables:
            raise LookupError(name)
        return self._tables[name]

    def plugin(self, name: str) -> Any:
        return SimpleNamespace(root=str(self._root)) if name == "local_shell" else self._real.plugin(name)


class TableBackedAdapter(FixtureRenderQueueAdapter):
    """Image via the fixture queue; video/speech: tool writes land in the fake bot tables and
    status/preflight come from the real ``StorytimeBotQueueAdapter`` projection."""

    def __init__(self, root: Path, real_bot: Any):
        super().__init__(root)
        self.real = StorytimeBotQueueAdapter()
        self.tables = {
            n: Table() for n in ("VideoJob", "VideoJobEvent", "VideoQueueControl", "SpeechJob", "SpeechQueueControl")
        }
        self.tables["VideoQueueControl"].add(lane="ryan_minimax", paused=False, pause_reason="")
        self.bot = FakeBot(real_bot, self.tables, self.root)
        self.real_reads = 0

    # -- the bot tools' writes ---------------------------------------------------------------

    def enqueue(self, ctx: Any, *, items_json: str, job: str, kind: str = kinds.IMAGE) -> dict[str, Any]:
        if kind == kinds.IMAGE:
            return super().enqueue(ctx, items_json=items_json, job=job, kind=kind)
        self.enqueue_calls += 1
        self.enqueue_calls_by_kind.append(kind)
        created = []
        for item in json.loads(items_json):
            actor = {"actor_id": "service:storytime-studio", "session_id": "sess-1"}
            if kind == kinds.VIDEO:
                row = self.tables["VideoJob"].add(
                    **video_row(
                        intent_id=item["intent_id"],
                        project=item["project"],
                        episode=item["episode"],
                        revision=item["revision"],
                        attempt=item["attempt"],
                        first_frame_sha256=item["first_frame_sha256"],
                    )
                )
                self.tables["VideoJobEvent"].add(
                    job=row, note="enqueued", evidence={"source": {**actor, "job": item["job"]}}
                )
            else:
                fingerprint = hashlib.sha256(json.dumps(item, sort_keys=True).encode()).hexdigest()
                self.tables["SpeechJob"].add(
                    **speech_row(
                        intent_id=item["intent_id"],
                        project=item["project"],
                        episode=item["episode"],
                        fingerprint=fingerprint,
                        origin={**actor, "job": job},
                    )
                )
            created.append(item["intent_id"])
        return {"created": created, "existing": [], "job": job}

    def authorize_free(
        self, ctx: Any, *, project: str, episode: str, intent_ids_json: str, job: str, kind: str = kinds.IMAGE
    ) -> dict[str, Any]:
        if kind == kinds.IMAGE:
            return super().authorize_free(
                ctx, project=project, episode=episode, intent_ids_json=intent_ids_json, job=job, kind=kind
            )
        self.authorize_calls += 1
        self.authorize_calls_by_kind.append(kind)
        ids = json.loads(intent_ids_json)
        members = {i: {"intent_id": i} for i in ids}
        for i in ids:
            if kind == kinds.VIDEO:
                row = self.row(kind, i)
                row.approval = "exact free video authorization"
                self.tables["VideoJobEvent"].add(
                    job=row,
                    note="approved: exact free video authorization",
                    evidence={"free_authorization": {"members": members, "job": job, "cost_basis": "ryan_hosted_free"}},
                )
            else:
                self.row(kind, i).authorization = {
                    "members": members,
                    "evidence": {},
                    "revoked": False,
                    "cost_basis": FREE_COST_BASIS,
                }
        return {"authorized": sorted(ids), "dispatched": False}

    def set_auto(
        self, ctx: Any, *, project: str, episode: str, enabled: bool, reason: str, kind: str = kinds.IMAGE
    ) -> dict[str, Any]:
        if kind == kinds.IMAGE:
            return super().set_auto(ctx, project=project, episode=episode, enabled=enabled, reason=reason)
        self.auto_calls += 1
        self.tables["SpeechQueueControl"].rows[:] = [
            r for r in self.tables["SpeechQueueControl"].rows if (r.project, r.episode) != (project, episode)
        ]
        self.tables["SpeechQueueControl"].add(project=project, episode=episode, enabled=enabled, reason=reason)
        return {"project": project, "episode": episode, "enabled": enabled}

    # -- the bot's side effects (what its drain would record) --------------------------------

    def row(self, kind: str, intent_id: str) -> Row:
        from ergonaut.studio_bridge.queue_ids import queue_intent_id

        table = self.tables["VideoJob" if kind == kinds.VIDEO else "SpeechJob"]
        for r in table.rows:
            if r.intent_id in (intent_id, queue_intent_id(intent_id)):
                return r
        raise KeyError(intent_id)

    def write(self, rel: str, data: bytes) -> str:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)  # the bot stores absolute paths

    def complete_video(
        self, intent_id: str, *, audio: Any = (), raw: bytes = MP4_BYTES, derivative: bytes | None = None
    ) -> Row:
        row = self.row(kinds.VIDEO, intent_id)
        row.state, row.remote_job_id = "done", "vj_0001"
        row.output = self.write(f"video-queue/{row.project}/{row.episode}/{row.intent_id}.mp4", raw)
        row.sha256, row.size_bytes = hashlib.sha256(raw).hexdigest(), len(raw)
        row.probe = {} if audio is None else {"codec": "h264", "audio": list(audio)}
        if derivative is not None:
            row.derivative = self.write(f"video-queue/{row.project}/{row.episode}/{row.intent_id}.trim.mp4", derivative)
            row.derivative_sha256 = hashlib.sha256(derivative).hexdigest()
        return row

    def complete_speech(self, intent_id: str, *, data: bytes | None = None, rate: int = 24000) -> Row:
        data = data if data is not None else wav_bytes()
        row = self.row(kinds.SPEECH, intent_id)
        digest = hashlib.sha256(data).hexdigest()
        row.state, row.provider_ref = "done", "sj_0001"
        row.output = self.write(f"speech-queue/{row.project}/{row.episode}/{row.intent_id}-{digest}.wav", data)
        row.sha256, row.bytes, row.duration_s = digest, len(data), 0.1
        row.sample_rate, row.channels = rate, 1
        return row

    # -- bridge reads go through the REAL adapter against the fake tables --------------------

    def preflight(self, bot: Any, *, required_tools: tuple[str, ...] = (), kind: str = kinds.IMAGE) -> None:
        if kind == kinds.IMAGE:
            return super().preflight(bot, required_tools=required_tools, kind=kind)
        self.real.preflight(self.bot, required_tools=required_tools, kind=kind)

    def read_status(
        self, bot: Any, *, project: str, episode: str, intent_ids: list[str], job: str, kind: str = kinds.IMAGE
    ) -> dict[str, Any]:
        if kind == kinds.IMAGE:
            return super().read_status(bot, project=project, episode=episode, intent_ids=intent_ids, job=job, kind=kind)
        self.real_reads += 1
        return self.real.read_status(
            self.bot, project=project, episode=episode, intent_ids=intent_ids, job=job, kind=kind
        )

    def artifact_root(self, bot: Any) -> Path:
        return self.real.artifact_root(self.bot)
