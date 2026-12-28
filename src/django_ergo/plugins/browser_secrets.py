"""Secret-safe origin verification and payload scrubbing for ``BrowserPlugin``."""

from __future__ import annotations

import ipaddress
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import quote
from urllib.parse import quote_plus
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from collections.abc import Iterable

REDACTED = "[REDACTED]"

_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_BRACKETED_IPV6 = re.compile(r"^\[([^\]]+)\](?::(\d+))?(?:[/?#].*)?$")
_HOST_PORT = re.compile(r"^([^:/?#]+):(\d+)(?:[/?#].*)?$")
_SCHEME_PREFIX = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_DNS_HOST_LEN = 253
_MIN_DOMAIN_LABELS = 2
_MULTI_PART_MIN_LABELS = 3
_MAX_PORT = 65535

# Common multi-part public suffixes (plus major multi-tenant app suffixes) so
# eTLD+1 matching never equates unrelated tenants such as evil.co.uk and
# victim.co.uk without adding a third-party dependency.
_MULTI_PART_PUBLIC_SUFFIXES = frozenset(
    {
        # .uk
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "me.uk",
        "net.uk",
        "ltd.uk",
        "plc.uk",
        "sch.uk",
        # .au
        "com.au",
        "net.au",
        "org.au",
        "edu.au",
        "gov.au",
        "id.au",
        # .nz
        "co.nz",
        "org.nz",
        "net.nz",
        "govt.nz",
        "ac.nz",
        # .jp
        "co.jp",
        "ne.jp",
        "or.jp",
        "ac.jp",
        "go.jp",
        "ed.jp",
        # .br
        "com.br",
        "org.br",
        "net.br",
        "gov.br",
        "edu.br",
        # .mx
        "com.mx",
        "org.mx",
        "gob.mx",
        "net.mx",
        "edu.mx",
        # .in
        "co.in",
        "org.in",
        "net.in",
        "gov.in",
        "ac.in",
        # .sg
        "com.sg",
        "org.sg",
        "net.sg",
        "gov.sg",
        "edu.sg",
        # .hk
        "com.hk",
        "org.hk",
        "net.hk",
        "gov.hk",
        "edu.hk",
        # .za
        "co.za",
        "org.za",
        "net.za",
        "gov.za",
        "ac.za",
        # .tw
        "com.tw",
        "org.tw",
        "net.tw",
        "gov.tw",
        "edu.tw",
        # .kr
        "co.kr",
        "or.kr",
        "ne.kr",
        "go.kr",
        "ac.kr",
        # .cn
        "com.cn",
        "org.cn",
        "net.cn",
        "gov.cn",
        "edu.cn",
        "ac.cn",
        # .tr
        "com.tr",
        "org.tr",
        "net.tr",
        "gov.tr",
        "edu.tr",
        # .il
        "co.il",
        "org.il",
        "net.il",
        "gov.il",
        "ac.il",
        # Other common ccTLD second-level suffixes
        "co.id",
        "or.id",
        "go.id",
        "ac.id",
        "co.th",
        "or.th",
        "ac.th",
        "go.th",
        "com.ar",
        "org.ar",
        "gov.ar",
        "com.co",
        "com.pe",
        "com.ve",
        "com.uy",
        "com.ec",
        "com.ng",
        "com.eg",
        "com.sa",
        "com.pk",
        "com.bd",
        "com.vn",
        "com.my",
        "com.ph",
        "com.ua",
        "co.ke",
        "co.ug",
        "co.tz",
        # Multi-tenant hosting suffixes
        "github.io",
        "herokuapp.com",
        "appspot.com",
        "pages.dev",
        "workers.dev",
        "vercel.app",
        "netlify.app",
        "fly.dev",
    }
)


class SecretFillOriginError(ValueError):
    """Raised when the live page URL fails origin or scheme verification."""


@dataclass(frozen=True)
class WebOriginTarget:
    """Normalized host and HTTPS requirement parsed from an allowed URI."""

    host: str
    etld1: str | None
    is_ip: bool
    requires_https: bool


def _normalize_host(raw_host: str) -> tuple[str, bool] | None:
    host = raw_host.strip().rstrip(".").lower()
    if not host or any(c.isspace() for c in host) or "\\" in host:
        return None
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return str(ip_obj), True

    try:
        ascii_host = host.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return None
    if len(ascii_host) > _MAX_DNS_HOST_LEN:
        return None
    labels = ascii_host.split(".")
    if any(not _HOST_LABEL.fullmatch(label) for label in labels):
        return None
    return ascii_host, False


def registrable_domain(host: str, *, is_ip: bool = False) -> str | None:
    """Return eTLD+1 for non-IP, non-localhost domain names, or ``None``."""
    if is_ip:
        return None
    if host == "localhost" or host.endswith(".localhost"):
        return None
    labels = host.split(".")
    if len(labels) < _MIN_DOMAIN_LABELS:
        return None
    if host in _MULTI_PART_PUBLIC_SUFFIXES:
        return None
    if (
        len(labels) >= _MULTI_PART_MIN_LABELS
        and ".".join(labels[-2:]) in _MULTI_PART_PUBLIC_SUFFIXES
    ):
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _validate_port(port_text: str | None) -> bool:
    if port_text is None:
        return True
    try:
        port = int(port_text)
    except ValueError:
        return False
    return 1 <= port <= _MAX_PORT


def _make_target(
    raw_host: str, *, requires_https: bool, require_ip: bool = False
) -> WebOriginTarget | None:
    normalized = _normalize_host(raw_host)
    if normalized is None:
        return None
    host, is_ip = normalized
    if require_ip and not is_ip:
        return None
    return WebOriginTarget(
        host=host,
        etld1=registrable_domain(host, is_ip=is_ip),
        is_ip=is_ip,
        requires_https=requires_https,
    )


def _parse_bare_entry(text: str) -> WebOriginTarget | None:
    # Bare IPv6 literal without brackets, e.g. "::1"
    try:
        ip_obj = ipaddress.ip_address(text)
    except ValueError:
        pass
    else:
        return WebOriginTarget(
            host=str(ip_obj), etld1=None, is_ip=True, requires_https=True
        )

    if text.startswith("["):
        match = _BRACKETED_IPV6.fullmatch(text)
        if match and _validate_port(match.group(2)):
            return _make_target(match.group(1), requires_https=True, require_ip=True)
        return None

    authority = re.split(r"[/?#]", text, maxsplit=1)[0]
    if ":" not in authority:
        return _make_target(authority, requires_https=True)

    match = _HOST_PORT.fullmatch(text)
    if match and _validate_port(match.group(2)):
        return _make_target(match.group(1), requires_https=True)
    # Non-web scheme without "://", e.g. about:blank, javascript:..., data:...
    return None


def parse_allowed_uri(raw: str) -> WebOriginTarget | None:
    """Parse one Bitwarden/web URI entry; return ``None`` for blank/non-web URIs."""
    if not isinstance(raw, str):
        msg = "Each allowed URI entry must be a string."
        raise TypeError(msg)
    text = raw.strip()
    if not text or any(c.isspace() for c in text):
        return None
    if not _SCHEME_PREFIX.match(text):
        return _parse_bare_entry(text)

    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or "\\" in parsed.netloc or not parsed.hostname:
        return None
    try:
        _ = parsed.port
    except ValueError:
        return None
    return _make_target(parsed.hostname, requires_https=(scheme == "https"))


def normalize_allowed_uris(allowed_uris: Iterable[str]) -> list[WebOriginTarget]:
    """Normalize ``allowed_uris`` and fail closed if no valid web URI remains."""
    targets: list[WebOriginTarget] = []
    for entry in allowed_uris:
        parsed = parse_allowed_uri(entry)
        if parsed is not None:
            targets.append(parsed)
    if not targets:
        msg = (
            "Refusing secret fill: allowed_uris contains no valid http(s) host or URI."
        )
        raise SecretFillOriginError(msg)
    return targets


def _allowed_hosts_label(targets: list[WebOriginTarget]) -> str:
    return ", ".join(dict.fromkeys(t.host for t in targets))


def verify_page_origin(page_url: str, allowed_uris: list[WebOriginTarget]) -> str:
    """Verify live ``page_url`` matches ``allowed_uris``; return the verified host."""
    if not allowed_uris:
        msg = (
            "Refusing secret fill: allowed_uris contains no valid http(s) host or URI."
        )
        raise SecretFillOriginError(msg)
    allowed_label = _allowed_hosts_label(allowed_uris)

    if (
        not isinstance(page_url, str)
        or not page_url.strip()
        or not _SCHEME_PREFIX.match(page_url.strip())
    ):
        msg = f"Refusing secret fill on non-web or empty page URL; allowed hosts: {allowed_label}"
        raise SecretFillOriginError(msg)

    parsed = urlsplit(page_url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        msg = f"Refusing secret fill on unsupported scheme {scheme!r}; allowed hosts: {allowed_label}"
        raise SecretFillOriginError(msg)
    if "\\" in parsed.netloc:
        msg = f"Refusing secret fill on malformed page URL; allowed hosts: {allowed_label}"
        raise SecretFillOriginError(msg)
    try:
        _ = parsed.port
    except ValueError as exc:
        msg = f"Refusing secret fill on malformed page port; allowed hosts: {allowed_label}"
        raise SecretFillOriginError(msg) from exc

    normalized = _normalize_host(parsed.hostname or "")
    if normalized is None:
        msg = f"Refusing secret fill on page URL with invalid host; allowed hosts: {allowed_label}"
        raise SecretFillOriginError(msg)
    page_host, page_is_ip = normalized
    page_etld1 = registrable_domain(page_host, is_ip=page_is_ip)

    exact_matches = [t for t in allowed_uris if t.host == page_host]
    domain_matches = [
        t
        for t in allowed_uris
        if page_etld1 is not None and t.etld1 is not None and t.etld1 == page_etld1
    ]
    matches = exact_matches or domain_matches
    if not matches:
        msg = (
            f"Refusing secret fill on host {page_host!r}; "
            f"does not match allowed hosts: {allowed_label}"
        )
        raise SecretFillOriginError(msg)

    if scheme == "http" and page_host not in _LOOPBACK_HOSTS:
        if all(t.requires_https for t in matches):
            msg = (
                f"Refusing secret fill over insecure http:// on host {page_host!r}; "
                f"https:// is required for allowed hosts: {allowed_label}"
            )
            raise SecretFillOriginError(msg)

    return page_host


def compile_secret_pattern(secret_values: Iterable[str]) -> re.Pattern[str] | None:
    """Compile a single-pass regex matching every non-empty secret and URL-encoded form."""
    variants: set[str] = set()
    for value in secret_values:
        if not value:
            continue
        variants.add(value)
        variants.add(quote(value, safe=""))
        variants.add(quote(value))
        variants.add(quote_plus(value))
    if not variants:
        return None
    ordered = sorted(variants, key=len, reverse=True)
    return re.compile("|".join(re.escape(item) for item in ordered))


def scrub_text(text: str, pattern: re.Pattern[str] | None) -> str:
    """Replace all secret variants in ``text`` with ``[REDACTED]``."""
    if pattern is None or not text:
        return text
    return pattern.sub(REDACTED, text)


def scrub_payload(value: Any, pattern: re.Pattern[str] | None) -> Any:
    """Recursively scrub secrets from strings inside dicts, lists, and tuples."""
    if pattern is None:
        return value
    if isinstance(value, str):
        return scrub_text(value, pattern)
    if isinstance(value, dict):
        return {
            (scrub_text(k, pattern) if isinstance(k, str) else k): scrub_payload(
                v, pattern
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_payload(item, pattern) for item in value]
    if isinstance(value, tuple):
        return tuple(scrub_payload(item, pattern) for item in value)
    return value


def scrub_exception(exc: Exception, pattern: re.Pattern[str] | None) -> Exception:
    """Return an exception of the same type (or RuntimeError) with secrets redacted."""
    scrubbed = scrub_text(str(exc), pattern)
    try:
        return type(exc)(scrubbed)
    except Exception:  # noqa: BLE001 — custom exception constructors vary
        return RuntimeError(scrubbed)
