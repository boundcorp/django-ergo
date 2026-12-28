"""Tests for centralized Vaultwarden item redaction and secret scrubbing."""

from __future__ import annotations

import copy
import json

from ergonaut.apps.vault.redaction import redact_item, redact_items, scrub_secrets


def _sample_item() -> dict:
    return {
        "id": "item-123",
        "name": "Example Bank",
        "folderId": "folder-1",
        "type": 1,
        "favorite": True,
        "reprompt": 0,
        "revisionDate": "2026-02-01T10:00:00.000Z",
        "creationDate": "2025-01-01T10:00:00.000Z",
        "login": {
            "username": "user@example.test",
            "password": "synthetic-super-secret-password",
            "totp": "otpauth://totp/Bank?secret=SYNTHETICTOTP",
            "fido2Credentials": [{"credentialId": "synthetic-passkey"}],
            "uris": [{"uri": "https://bank.example.test", "match": None}],
        },
        "card": {
            "cardholderName": "Test User",
            "number": "4111111111111111",
            "code": "999",
        },
        "fields": [
            {"name": "account_tier", "value": "checking", "type": 0},
            {"name": "security_pin", "value": "synthetic-hidden-field-val", "type": 1},
            {"name": "paperless", "value": "true", "type": 2},
        ],
        "passwordHistory": [
            {"password": "synthetic-old-password-1", "lastUsedDate": "2025-06-01T00:00:00Z"},
            {"password": "synthetic-old-password-2", "lastUsedDate": "2025-01-01T00:00:00Z"},
        ],
        "sshKey": {
            "publicKey": "ssh-ed25519 AAAA...",
            "privateKey": "synthetic-ssh-private-key",
        },
    }


def test_redact_item_strips_all_secrets_and_preserves_metadata():
    original = _sample_item()
    snapshot = copy.deepcopy(original)

    redacted = redact_item(original)
    assert original == snapshot  # input not mutated

    serialized = json.dumps(redacted)
    for secret in (
        "synthetic-super-secret-password",
        "SYNTHETICTOTP",
        "synthetic-passkey",
        "4111111111111111",
        "synthetic-hidden-field-val",
        "synthetic-old-password-1",
        "synthetic-old-password-2",
        "synthetic-ssh-private-key",
    ):
        assert secret not in serialized

    assert "card" not in redacted
    assert "passwordHistory" not in redacted
    assert "password" not in redacted["login"]
    assert "totp" not in redacted["login"]
    assert "fido2Credentials" not in redacted["login"]
    assert "privateKey" not in redacted["sshKey"]

    assert redacted["id"] == "item-123"
    assert redacted["name"] == "Example Bank"
    assert redacted["folderId"] == "folder-1"
    assert redacted["type"] == 1
    assert redacted["favorite"] is True
    assert redacted["reprompt"] == 0
    assert redacted["revisionDate"] == "2026-02-01T10:00:00.000Z"
    assert redacted["creationDate"] == "2025-01-01T10:00:00.000Z"
    assert redacted["login"]["username"] == "user@example.test"
    assert redacted["login"]["uris"] == [{"uri": "https://bank.example.test", "match": None}]
    assert [f["name"] for f in redacted["fields"]] == ["account_tier", "paperless"]

    assert redacted["has_password"] is True
    assert redacted["has_totp"] is True
    assert redacted["hidden_field_count"] == 1
    assert redacted["password_history_count"] == 2


def test_redact_items_handles_empty_and_no_secret_items():
    items = redact_items([{"id": "note-1", "name": "Plain note", "type": 2}])
    assert len(items) == 1
    assert items[0]["has_password"] is False
    assert items[0]["has_totp"] is False
    assert items[0]["hidden_field_count"] == 0
    assert items[0]["password_history_count"] == 0


def test_redact_item_does_not_treat_bool_true_field_type_as_hidden():
    redacted = redact_item(
        {
            "id": "item-bool",
            "name": "Bool Field Item",
            "type": 1,
            "fields": [
                {"name": "bool_flag", "value": "visible-bool-value", "type": True},
                {"name": "secret_pin", "value": "synthetic-hidden-pin", "type": 1},
            ],
        }
    )
    assert redacted["hidden_field_count"] == 1
    assert redacted["fields"] == [{"name": "bool_flag", "value": "visible-bool-value", "type": True}]
    assert "synthetic-hidden-pin" not in json.dumps(redacted)


def test_scrub_secrets_handles_nested_structures_and_overlapping_needles():
    secrets = ["sec", "sec-longer-secret", None, ""]
    data = {
        "msg": "failed with sec-longer-secret and sec",
        "raw": b"bytes: sec-longer-secret",
        "items": ["ok", ("nested", "sec")],
        "count": 3,
    }
    scrubbed = scrub_secrets(data, secrets)
    assert scrubbed["msg"] == "failed with [REDACTED] and [REDACTED]"
    assert scrubbed["raw"] == b"bytes: [REDACTED]"
    assert scrubbed["items"] == ["ok", ("nested", "[REDACTED]")]
    assert scrubbed["count"] == 3
