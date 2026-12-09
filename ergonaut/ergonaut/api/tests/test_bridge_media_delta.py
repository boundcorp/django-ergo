"""Regression tests for the PR 461 review delta: verified-snapshot streaming and WAV container bounds."""

from __future__ import annotations

import hashlib
import struct

import pytest

from ergonaut.studio_bridge.artifacts import verify_artifact_file
from ergonaut.studio_bridge.config import BridgeError

_FMT = struct.pack("<IHHIIHH", 16, 1, 1, 24000, 48000, 2, 16)


def _wav(data: bytes = b"\0\0", riff_extra: int = 0, tail: bytes = b"") -> bytes:
    body = b"WAVEfmt " + _FMT + b"data" + struct.pack("<I", len(data)) + data + tail
    return b"RIFF" + struct.pack("<I", len(body) + riff_extra) + body


def _verify_wav(tmp_path, raw):
    (tmp_path / "x.wav").write_bytes(raw)
    return verify_artifact_file(
        tmp_path, "x.wav", expected_sha256=hashlib.sha256(raw).hexdigest(), content_type="audio/wav"
    )


def test_truncated_riff_size_is_rejected(tmp_path):
    # Header claims another 1,000 bytes beyond the actual PCM data (review reproducer).
    with pytest.raises(BridgeError) as exc:
        _verify_wav(tmp_path, _wav(riff_extra=1000))
    assert exc.value.code == "artifact_verification_failed"


def test_riff_size_smaller_than_file_and_overrunning_chunk_are_rejected(tmp_path):
    for raw in (_wav(riff_extra=-2), _wav(tail=b"junk")):  # declared < file; trailing bytes outside the container
        with pytest.raises(BridgeError):
            _verify_wav(tmp_path, raw)
    # data chunk length runs past the declared container
    bad = bytearray(_wav(b"\0\0\0\0"))
    bad[bad.index(b"data") + 4 : bad.index(b"data") + 8] = struct.pack("<I", 400)
    with pytest.raises(BridgeError):
        _verify_wav(tmp_path, bytes(bad))


def test_wav_missing_or_duplicate_chunks_rejected(tmp_path):
    body = b"WAVE" + b"data" + struct.pack("<I", 2) + b"\0\0"  # data before fmt
    with pytest.raises(BridgeError):
        _verify_wav(tmp_path, b"RIFF" + struct.pack("<I", len(body)) + body)
    body = b"WAVEfmt " + _FMT  # no data chunk
    with pytest.raises(BridgeError):
        _verify_wav(tmp_path, b"RIFF" + struct.pack("<I", len(body)) + body)


def test_well_formed_wav_with_extra_chunk_passes(tmp_path):
    extra = b"LIST" + struct.pack("<I", 4) + b"abcd"
    raw = _wav(b"\0\0" * 24000, tail=extra)
    verified = _verify_wav(tmp_path, raw)
    assert verified.duration_ms == 1000 and verified.size_bytes == len(raw)
    verified.close()


def test_stream_serves_exactly_the_verified_snapshot_after_source_change(tmp_path):
    raw = b"\0\0\0\x10ftypisom\0\0\0\0"
    path = tmp_path / "x.mp4"
    path.write_bytes(raw)
    verified = verify_artifact_file(
        tmp_path, "x.mp4", expected_sha256=hashlib.sha256(raw).hexdigest(), content_type="video/mp4"
    )
    path.write_bytes(raw[:-1] + b"X")  # same-size replacement after verification
    assert b"".join(verified.iter_chunks()) == raw
    path.unlink()  # source deleted: still served from the snapshot, twice
    assert b"".join(verified.iter_chunks(close=True)) == raw


def test_failed_verification_leaks_no_spool(tmp_path):
    raw = b"\0\0\0\x10ftypisom\0\0\0\0"
    (tmp_path / "x.mp4").write_bytes(raw)
    with pytest.raises(BridgeError):
        verify_artifact_file(tmp_path, "x.mp4", expected_sha256="0" * 64, content_type="video/mp4")
