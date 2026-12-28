"""Human-only HTTPS views for unlocking and locking the personal bot's Vaultwarden runtime."""

from __future__ import annotations

import logging
from functools import wraps
from urllib.parse import urlparse

from django.conf import settings
from django.http import Http404, HttpResponseForbidden, HttpResponseRedirect
from django.shortcuts import render
from django.urls import reverse
from django.utils.http import urlencode
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_GET, require_POST

from ergonaut.apps.vault import bw_runner
from ergonaut.apps.vault.exceptions import VaultError, VaultNotConfiguredError, VaultStoreError
from ergonaut.apps.vault.store import (
    DEFAULT_SESSION_TTL,
    MAX_SESSION_TTL,
    MIN_SESSION_TTL,
    api_key_configured,
    get_vaultwarden_url,
)

logger = logging.getLogger(__name__)

PERSONAL_BOT_NAME = "personal"
FLASH_KEY = "vault_flash"

TTL_OPTIONS: tuple[tuple[int, str], ...] = (
    (1800, "30 minutes"),
    (3600, "1 hour"),
    (7200, "2 hours (default)"),
    (14400, "4 hours"),
    (28800, "8 hours"),
)

REASONS: dict[str, str] = {
    "unlocked": "Vaultwarden unlocked.",
    "locked": "Vaultwarden locked.",
    "missing_password": "Enter the Vaultwarden master password.",
    "invalid_ttl": f"Session duration must be between {MIN_SESSION_TTL} and {MAX_SESSION_TTL} seconds.",
    "not_configured": "Vaultwarden runtime is not configured on this server (missing Redis or API key).",
    "unlock_failed": "Could not unlock Vaultwarden. Check the master password and try again.",
    "lock_failed": "Could not clear the Vaultwarden session.",
    "store_error": "The stored Vaultwarden session could not be verified and needs re-unlocking.",
}


def get_personal_bot():
    from django_ergo.bots import webhooks

    registry = webhooks.get_registry()
    if registry is None:
        return None
    try:
        return registry.get(PERSONAL_BOT_NAME)
    except Exception:  # noqa: BLE001 - missing bot looks like 404
        return None


def user_may_access_vault(bot, user) -> bool:
    """Only active users listed in the personal bot's ``allowed_users``, or a superuser."""
    if not user.is_authenticated or not user.is_active:
        return False
    if user.is_superuser:
        return True
    allowed = list(getattr(getattr(bot, "definition", None), "allowed_users", []) or [])
    return user.get_username() in allowed


def _apply_security_headers(response):
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "same-origin"
    response["X-Frame-Options"] = "DENY"
    return response


def vault_headers(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        return _apply_security_headers(response)

    return wrapped


def vault_access(view):
    """Require an authenticated user authorized for the ``personal`` bot (404 otherwise)."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return HttpResponseRedirect("/login?" + urlencode({"next": request.get_full_path()}))
        bot = get_personal_bot()
        if bot is None or not user_may_access_vault(bot, request.user):
            raise Http404("Not found.")
        return view(request, *args, **kwargs)

    return wrapped


def _is_same_origin(request) -> bool:
    origin = request.headers.get("Origin")
    if origin is None:
        return True
    origin = origin.strip()
    if not origin or origin.lower() == "null":
        return False
    parsed = urlparse(origin)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return False
    expected_host = request.get_host()
    if parsed.netloc == expected_host and parsed.scheme == request.scheme:
        return True
    trusted = getattr(settings, "CSRF_TRUSTED_ORIGINS", []) or []
    return origin.rstrip("/") in {o.rstrip("/") for o in trusted}


def _flash(request, code: str) -> None:
    request.session[FLASH_KEY] = code


@vault_headers
@never_cache
@require_GET
@vault_access
def index(request):
    code = request.session.pop(FLASH_KEY, "")
    redis_configured = True
    try:
        status = bw_runner.vault_status()
    except VaultNotConfiguredError:
        redis_configured = False
        status = {
            "unlocked": False,
            "ttl_seconds": None,
            "expires_at": None,
            "unlocked_at": None,
            "unlocked_by": "",
            "api_key_configured": api_key_configured(),
            "server_url": get_vaultwarden_url(),
            "cli_status": "unavailable",
        }
    except VaultStoreError:
        status = {
            "unlocked": False,
            "ttl_seconds": None,
            "expires_at": None,
            "unlocked_at": None,
            "unlocked_by": "",
            "api_key_configured": api_key_configured(),
            "server_url": get_vaultwarden_url(),
            "cli_status": "unavailable",
        }
        code = code or "store_error"

    return render(
        request,
        "vault/index.html",
        {
            "status": status,
            "ttl_options": TTL_OPTIONS,
            "default_ttl": DEFAULT_SESSION_TTL,
            "redis_configured": redis_configured,
            "ready": redis_configured and bool(status.get("api_key_configured")),
            "message": REASONS.get(code, ""),
            "message_ok": code in ("unlocked", "locked"),
        },
    )


@vault_headers
@never_cache
@require_POST
@sensitive_post_parameters("master_password")
@sensitive_variables("master_password", "session_key")
@vault_access
def unlock(request):
    if not _is_same_origin(request):
        return HttpResponseForbidden("Cross-origin request refused.")

    master_password = request.POST.get("master_password", "")
    if not master_password:
        _flash(request, "missing_password")
        return HttpResponseRedirect(reverse("vault-index"))

    raw_ttl = request.POST.get("ttl_seconds", str(DEFAULT_SESSION_TTL))
    try:
        ttl_seconds = int(raw_ttl)
    except (TypeError, ValueError):
        _flash(request, "invalid_ttl")
        return HttpResponseRedirect(reverse("vault-index"))
    if ttl_seconds < MIN_SESSION_TTL or ttl_seconds > MAX_SESSION_TTL:
        _flash(request, "invalid_ttl")
        return HttpResponseRedirect(reverse("vault-index"))

    try:
        bw_runner.unlock_with_master_password(
            master_password,
            ttl_seconds=ttl_seconds,
            unlocked_by=request.user.get_username(),
        )
    except VaultNotConfiguredError:
        logger.warning("vault unlock failed: not_configured")
        _flash(request, "not_configured")
    except (VaultError, ValueError) as exc:
        logger.warning("vault unlock failed: %s", type(exc).__name__)
        _flash(request, "unlock_failed")
    else:
        logger.info("vault unlocked by %s for %ss", request.user.get_username(), ttl_seconds)
        _flash(request, "unlocked")

    return HttpResponseRedirect(reverse("vault-index"))


@vault_headers
@never_cache
@require_POST
@vault_access
def lock_view(request):
    if not _is_same_origin(request):
        return HttpResponseForbidden("Cross-origin request refused.")

    try:
        bw_runner.lock()
    except VaultNotConfiguredError:
        logger.warning("vault lock failed: not_configured")
        _flash(request, "not_configured")
    except VaultError as exc:
        logger.warning("vault lock failed: %s", type(exc).__name__)
        _flash(request, "lock_failed")
    else:
        logger.info("vault locked by %s", request.user.get_username())
        _flash(request, "locked")

    return HttpResponseRedirect(reverse("vault-index"))
