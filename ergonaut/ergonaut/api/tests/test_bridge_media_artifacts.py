import hashlib
import io
import wave

import pytest

from ergonaut.studio_bridge.artifacts import read_and_verify_artifact_file
from ergonaut.studio_bridge.config import BridgeError


def test_video_and_speech_artifact_verification(tmp_path):
    audio = io.BytesIO()
    with wave.open(audio, "wb") as wav:
        wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\0\0" * 100)
    for name, data, content_type in (
        ("test.mp4", b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00", "video/mp4"),
        ("test.wav", audio.getvalue(), "audio/wav"),
    ):
        (tmp_path / name).write_bytes(data)
        verified = read_and_verify_artifact_file(
            tmp_path, name, expected_sha256=hashlib.sha256(data).hexdigest(), content_type=content_type
        )
        assert verified.raw == data
        assert verified.size_bytes == len(data)
        with pytest.raises(BridgeError):
            read_and_verify_artifact_file(tmp_path, name, expected_sha256="0" * 64, content_type=content_type)
        (tmp_path / name).write_bytes(b"not a valid format")
        with pytest.raises(BridgeError):
            read_and_verify_artifact_file(
                tmp_path,
                name,
                expected_sha256=hashlib.sha256(b"not a valid format").hexdigest(),
                content_type=content_type,
            )
