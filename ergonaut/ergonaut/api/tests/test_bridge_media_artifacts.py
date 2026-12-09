import hashlib
import io
import struct
import wave

import pytest

from ergonaut.studio_bridge import artifacts
from ergonaut.studio_bridge.artifacts import verify_artifact_file
from ergonaut.studio_bridge.config import BridgeError

MP4 = b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00" + b"\x00" * 64


def _wav(frames: int = 100, rate: int = 24000, channels: int = 1, width: int = 2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setparams((channels, width, rate, 0, "NONE", "not compressed"))
        w.writeframes(b"\0" * (frames * channels * width))
    return buf.getvalue()


def _check(tmp_path, name, data, content_type, **kw):
    (tmp_path / name).write_bytes(data)
    return verify_artifact_file(
        tmp_path, name, expected_sha256=hashlib.sha256(data).hexdigest(), content_type=content_type, **kw
    )


def test_mp4_and_wav_stream_verified_without_materializing(tmp_path):
    for name, data, ct in (("a.mp4", MP4, "video/mp4"), ("a.wav", _wav(2400), "audio/wav")):
        v = _check(tmp_path, name, data, ct, expected_size=len(data))
        assert v.raw is None and v.is_streaming
        assert v.size_bytes == len(data) and v.content_type == ct
        assert b"".join(v.iter_chunks()) == data
    assert _check(tmp_path, "d.wav", _wav(2400), "audio/wav").duration_ms == 100


def test_chunked_streaming_uses_incremental_digest(tmp_path, monkeypatch):
    monkeypatch.setattr(artifacts, "STREAM_CHUNK", 7)
    v = _check(tmp_path, "a.mp4", MP4, "video/mp4")
    chunks = list(v.iter_chunks())
    assert len(chunks) > 1 and max(map(len, chunks)) <= 7 and b"".join(chunks) == MP4


def test_hash_size_checked_and_post_verification_change_not_served(tmp_path):
    (tmp_path / "a.mp4").write_bytes(MP4)
    with pytest.raises(BridgeError):
        verify_artifact_file(tmp_path, "a.mp4", expected_sha256="0" * 64, content_type="video/mp4")
    with pytest.raises(BridgeError):
        _check(tmp_path, "a.mp4", MP4, "video/mp4", expected_size=len(MP4) + 1)
    v = _check(tmp_path, "a.mp4", MP4, "video/mp4")
    (tmp_path / "a.mp4").write_bytes(MP4[:-1] + b"\x01")
    # The served bytes are the verified snapshot, not the changed source.
    assert b"".join(v.iter_chunks()) == MP4


@pytest.mark.parametrize(
    ("name", "data", "ct"),
    [
        ("x.mp4", b"not a valid format", "video/mp4"),
        ("x.mp4", b"\x00\x00\x00\xff" + b"ftypisom" + b"\0" * 8, "video/mp4"),  # box larger than file
        ("x.mp4", b"", "video/mp4"),
        ("x.wav", b"not a valid format", "audio/wav"),
        ("x.wav", _wav(100, rate=16000), "audio/wav"),
        ("x.wav", _wav(100, channels=2), "audio/wav"),
        ("x.wav", _wav(100, width=1), "audio/wav"),
        ("x.wav", _wav(0), "audio/wav"),
        ("x.wav", _wav(100)[:-10], "audio/wav"),  # truncated data chunk
    ],
)
def test_corrupt_media_rejected(tmp_path, name, data, ct):
    with pytest.raises(BridgeError):
        _check(tmp_path, name, data, ct)


def test_wav_non_pcm_tag_rejected(tmp_path):
    data = bytearray(_wav(100))
    data[20:22] = struct.pack("<H", 3)  # IEEE float
    with pytest.raises(BridgeError):
        _check(tmp_path, "f.wav", bytes(data), "audio/wav")


def test_media_size_limits(tmp_path, monkeypatch):
    monkeypatch.setitem(artifacts.MEDIA_LIMITS, "video/mp4", 32)
    with pytest.raises(BridgeError):
        _check(tmp_path, "big.mp4", MP4, "video/mp4")
    assert artifacts.MEDIA_LIMITS["audio/wav"] == 20 * 1024 * 1024


def test_symlink_escape_rejected(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "a.mp4").write_bytes(MP4)
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.mp4").symlink_to(outside / "a.mp4")
    with pytest.raises(BridgeError):
        verify_artifact_file(root, "a.mp4", expected_sha256=hashlib.sha256(MP4).hexdigest(), content_type="video/mp4")
