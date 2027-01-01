"""The retired call endpoints must not expose the preserved dictation API."""

import pytest


@pytest.mark.parametrize("path", ["/api/realtime-voice/config", "/api/realtime-voice/sessions"])
def test_realtime_voice_routes_are_not_exposed(test_user, path):
    _, client = test_user
    assert client.get(path).status_code == 404
    assert client.post(path, data={}).status_code == 404
