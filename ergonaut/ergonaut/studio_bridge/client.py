"""Concrete client-facing protocol for Storytime Studio consumer integration.

Enforces end-to-end TLS security on the client side:
- Refuses non-``https://`` URLs (never transmits bearer token over plaintext HTTP).
- Requires an explicit CA bundle file (``verify=False`` is structurally forbidden).
- Disables HTTP redirects (any 3xx fails closed so credentials can never be redirected).
- Attaches protocol version, UTC timestamp, cryptographic nonce, and Idempotency-Key.
- Re-verifies downloaded artifact bytes against ``X-Artifact-SHA256`` and caller
  expected digest before returning bytes.
- Never echoes or logs the raw bearer token in exceptions or ``repr()``.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests

from ergonaut.studio_bridge.config import PROTOCOL_VERSION, is_valid_sha256


class BridgeClientError(RuntimeError):
    """Sanitized client error that never includes bearer credentials."""

    def __init__(self, code: str, message: str, *, status_code: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class DownloadedBridgeArtifact:
    content: bytes
    content_type: str
    sha256: str
    artifact_kind: str
    is_fixture: bool
    job_id: str
    intent_id: str
    project_id: str
    script_sha256: str


class StudioRenderBridgeClient:
    """Hardened HTTPS client for Storytime Studio -> Ergonaut render bridge."""

    def __init__(
        self,
        *,
        base_url: str,
        bearer_token: str,
        ca_bundle_path: str | Path,
        client_cert: tuple[str | Path, str | Path] | None = None,
        timeout_seconds: float = 30.0,
    ):
        parsed = urlsplit(str(base_url or "").strip())
        if parsed.scheme != "https" or not parsed.netloc:
            raise BridgeClientError(
                "insecure_transport_forbidden",
                "Studio render bridge base_url must use https:// with an explicit host",
            )
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise BridgeClientError(
                "invalid_base_url",
                "Studio render bridge base_url must not contain userinfo, query, or fragment",
            )
        if not isinstance(bearer_token, str) or len(bearer_token) < 16 or any(c.isspace() for c in bearer_token):
            raise BridgeClientError("invalid_token", "Bridge bearer token must be a non-empty high-entropy string")

        ca_path = Path(ca_bundle_path) if ca_bundle_path else None
        if ca_path is None or not ca_path.is_file():
            raise BridgeClientError(
                "ca_bundle_required",
                "An explicit existing CA bundle file path is required; TLS verification cannot be disabled",
            )
        cert_tuple: tuple[str, str] | None = None
        if client_cert is not None:
            cert_file, key_file = Path(client_cert[0]), Path(client_cert[1])
            if not cert_file.is_file() or not key_file.is_file():
                raise BridgeClientError("client_cert_missing", "mTLS client cert/key files must exist")
            cert_tuple = (str(cert_file), str(key_file))

        self._base_url = str(base_url).rstrip("/")
        self._bearer_token = bearer_token
        self._ca_bundle = str(ca_path)
        self._client_cert = cert_tuple
        self._timeout = float(timeout_seconds)

    def __repr__(self) -> str:
        return f"StudioRenderBridgeClient(base_url={self._base_url!r}, token=<redacted>)"

    def _redact(self, text: str) -> str:
        if self._bearer_token and self._bearer_token in text:
            return text.replace(self._bearer_token, "<redacted>")
        return text

    def _headers(
        self,
        *,
        studio_account_id: str,
        idempotency_key: str | None = None,
        timestamp: int | None = None,
        nonce: str | None = None,
    ) -> dict[str, str]:
        ts = int(time.time()) if timestamp is None else int(timestamp)
        hdrs = {
            "Authorization": f"Bearer {self._bearer_token}",
            "X-Bridge-Protocol": PROTOCOL_VERSION,
            "X-Bridge-Timestamp": str(ts),
            "X-Bridge-Nonce": nonce if nonce is not None else secrets.token_urlsafe(24),
            "X-Studio-Account-Id": studio_account_id,
            "Accept": "application/json",
        }
        if idempotency_key is not None:
            hdrs["Idempotency-Key"] = idempotency_key
        return hdrs

    def _request(
        self,
        method: str,
        path: str,
        *,
        studio_account_id: str,
        json_body: dict[str, Any] | None = None,
        params: dict[str, str] | None = None,
        idempotency_key: str | None = None,
        timestamp: int | None = None,
        nonce: str | None = None,
    ) -> requests.Response:
        url = f"{self._base_url}{path}"
        headers = self._headers(
            studio_account_id=studio_account_id,
            idempotency_key=idempotency_key,
            timestamp=timestamp,
            nonce=nonce,
        )
        try:
            resp = requests.request(
                method,
                url,
                headers=headers,
                json=json_body,
                params=params,
                timeout=self._timeout,
                verify=self._ca_bundle,
                cert=self._client_cert,
                allow_redirects=False,
            )
        except requests.exceptions.SSLError as exc:
            raise BridgeClientError("tls_verification_failed", self._redact(f"TLS handshake failed: {exc}")) from None
        except requests.exceptions.RequestException as exc:
            raise BridgeClientError("transport_error", self._redact(f"Bridge transport error: {exc}")) from None

        if 300 <= resp.status_code < 400:
            raise BridgeClientError(
                "redirect_forbidden",
                f"Bridge endpoint returned HTTP {resp.status_code} redirect; redirects are forbidden",
                status_code=resp.status_code,
            )
        return resp

    def _raise_for_error(self, resp: requests.Response) -> None:
        if resp.status_code < 400:
            return
        code = f"http_{resp.status_code}"
        message = f"Bridge returned HTTP {resp.status_code}"
        try:
            data = resp.json()
            if isinstance(data, dict) and isinstance(data.get("error"), dict):
                code = str(data["error"].get("code") or code)
                message = str(data["error"].get("message") or message)
        except ValueError:
            pass
        raise BridgeClientError(code, self._redact(message), status_code=resp.status_code)

    def submit(
        self,
        *,
        studio_account_id: str,
        idempotency_key: str,
        payload: dict[str, Any],
        timestamp: int | None = None,
        nonce: str | None = None,
    ) -> dict[str, Any]:
        resp = self._request(
            "POST",
            "/api/studio-render-bridge/v1/submit",
            studio_account_id=studio_account_id,
            idempotency_key=idempotency_key,
            json_body=payload,
            timestamp=timestamp,
            nonce=nonce,
        )
        self._raise_for_error(resp)
        return resp.json()

    def get_job(
        self,
        *,
        studio_account_id: str,
        job_id: str,
        studio_project_id: str | None = None,
        timestamp: int | None = None,
        nonce: str | None = None,
    ) -> dict[str, Any]:
        params = {"studio_project_id": studio_project_id} if studio_project_id else None
        resp = self._request(
            "GET",
            f"/api/studio-render-bridge/v1/jobs/{quote(str(job_id), safe='')}",
            studio_account_id=studio_account_id,
            params=params,
            timestamp=timestamp,
            nonce=nonce,
        )
        self._raise_for_error(resp)
        return resp.json()

    def get_job_by_idempotency(
        self,
        *,
        studio_account_id: str,
        idempotency_key: str,
        studio_project_id: str | None = None,
        timestamp: int | None = None,
        nonce: str | None = None,
    ) -> dict[str, Any]:
        params = {"studio_project_id": studio_project_id} if studio_project_id else None
        resp = self._request(
            "GET",
            f"/api/studio-render-bridge/v1/jobs/by-idempotency/{quote(str(idempotency_key), safe='')}",
            studio_account_id=studio_account_id,
            params=params,
            timestamp=timestamp,
            nonce=nonce,
        )
        self._raise_for_error(resp)
        return resp.json()

    def read_artifact(
        self,
        *,
        studio_account_id: str,
        job_id: str,
        artifact_id: str,
        expected_sha256: str | None = None,
        studio_project_id: str | None = None,
        timestamp: int | None = None,
        nonce: str | None = None,
    ) -> DownloadedBridgeArtifact:
        params = {"studio_project_id": studio_project_id} if studio_project_id else None
        resp = self._request(
            "GET",
            f"/api/studio-render-bridge/v1/jobs/{quote(str(job_id), safe='')}/artifacts/{quote(str(artifact_id), safe='')}",
            studio_account_id=studio_account_id,
            params=params,
            timestamp=timestamp,
            nonce=nonce,
        )
        self._raise_for_error(resp)
        header_sha = str(resp.headers.get("X-Artifact-SHA256") or "").strip()
        if not is_valid_sha256(header_sha):
            raise BridgeClientError("artifact_verification_failed", "Missing or invalid X-Artifact-SHA256 header")
        actual_sha = hashlib.sha256(resp.content).hexdigest()
        if not hmac.compare_digest(actual_sha, header_sha):
            raise BridgeClientError("artifact_verification_failed", "Downloaded artifact SHA-256 mismatch")
        if expected_sha256 is not None and not hmac.compare_digest(actual_sha, expected_sha256):
            raise BridgeClientError(
                "artifact_verification_failed", "Downloaded artifact SHA-256 does not match expected digest"
            )
        artifact_kind = str(resp.headers.get("X-Artifact-Kind") or "").strip()
        is_fixture = str(resp.headers.get("X-Bridge-Synthetic-Fixture") or "").strip().lower() == "true"
        if is_fixture and artifact_kind != "synthetic_fixture":
            raise BridgeClientError("artifact_verification_failed", "Contradictory synthetic fixture headers")
        return DownloadedBridgeArtifact(
            content=resp.content,
            content_type=str(resp.headers.get("Content-Type") or "").split(";", 1)[0].strip(),
            sha256=actual_sha,
            artifact_kind=artifact_kind,
            is_fixture=is_fixture,
            job_id=str(resp.headers.get("X-Bridge-Job-Id") or ""),
            intent_id=str(resp.headers.get("X-Bridge-Intent-Id") or ""),
            project_id=str(resp.headers.get("X-Bridge-Project-Id") or ""),
            script_sha256=str(resp.headers.get("X-Bridge-Script-SHA256") or ""),
        )
