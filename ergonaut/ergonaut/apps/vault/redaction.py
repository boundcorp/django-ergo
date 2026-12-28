"""Centralized redaction and secret-scrubbing helpers for Vaultwarden data."""

from __future__ import annotations

import copy
from collections.abc import Iterable
from typing import Any

REDACTED_PLACEHOLDER = "[REDACTED]"


def scrub_secrets(text_or_obj: Any, secrets: Iterable[str | None]) -> Any:
    """Recursively replace any occurrence of ``secrets`` with ``[REDACTED]``."""
    needles = tuple(
        sorted(
            {s for s in secrets if isinstance(s, str) and s},
            key=len,
            reverse=True,
        )
    )
    if not needles:
        return text_or_obj
    return _scrub_value(text_or_obj, needles)


def _scrub_str(value: str, needles: tuple[str, ...]) -> str:
    result = value
    for secret in needles:
        if secret in result:
            result = result.replace(secret, REDACTED_PLACEHOLDER)
    return result


def _scrub_value(value: Any, needles: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _scrub_str(value, needles)
    if isinstance(value, bytes):
        return _scrub_str(value.decode("utf-8", errors="replace"), needles).encode("utf-8")
    if isinstance(value, dict):
        return {_scrub_value(k, needles): _scrub_value(v, needles) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_value(item, needles) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_value(item, needles) for item in value)
    return value


def redact_item(item: dict[str, Any]) -> dict[str, Any]:
    """Return a deep-copied Bitwarden item stripped of all secret material.

    Strips ``login.password``, ``login.totp``, ``login.fido2Credentials``, ``card``,
    hidden custom fields (``fields`` with ``type == 1``), ``passwordHistory``, and
    ``sshKey.privateKey``, while adding presence indicators (``has_password``,
    ``has_totp``, ``hidden_field_count``, ``password_history_count``).
    """
    if not isinstance(item, dict):
        raise TypeError("Vault item must be a dict.")

    login = item.get("login") if isinstance(item.get("login"), dict) else None
    has_password = bool(login and login.get("password"))
    has_totp = bool(login and login.get("totp"))

    raw_fields = item.get("fields") if isinstance(item.get("fields"), list) else None
    hidden_field_count = 0
    visible_fields: list[dict[str, Any]] = []
    if raw_fields is not None:
        for field in raw_fields:
            if not isinstance(field, dict):
                continue
            field_type = field.get("type")
            if field_type == 1 and not isinstance(field_type, bool):
                hidden_field_count += 1
            else:
                visible_fields.append(copy.deepcopy(field))

    password_history = item.get("passwordHistory") if isinstance(item.get("passwordHistory"), list) else []
    password_history_count = len(password_history)

    redacted: dict[str, Any] = {}
    for key, val in item.items():
        if key in ("card", "passwordHistory"):
            continue
        if key == "login" and isinstance(val, dict):
            clean_login = {
                lk: copy.deepcopy(lv) for lk, lv in val.items() if lk not in ("password", "totp", "fido2Credentials")
            }
            redacted["login"] = clean_login
        elif key == "fields" and raw_fields is not None:
            redacted["fields"] = visible_fields
        elif key == "sshKey" and isinstance(val, dict):
            clean_ssh = {sk: copy.deepcopy(sv) for sk, sv in val.items() if sk != "privateKey"}
            redacted["sshKey"] = clean_ssh
        else:
            redacted[key] = copy.deepcopy(val)

    redacted["has_password"] = has_password
    redacted["has_totp"] = has_totp
    redacted["hidden_field_count"] = hidden_field_count
    redacted["password_history_count"] = password_history_count
    return redacted


def redact_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Redact a list of Bitwarden items."""
    return [redact_item(item) for item in items]
