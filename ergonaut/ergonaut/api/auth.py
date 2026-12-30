from datetime import datetime

from django.contrib.auth import aauthenticate, alogin, alogout, get_user_model
from django.contrib.auth import login as sync_login
from django.middleware.csrf import get_token
from ninja import Router, Schema
from ninja.errors import HttpError
from ninja.security import HttpBearer, django_auth
from ninja_jwt.authentication import JWTAuth

from ergonaut.apps.bots.local_runner import (
    is_local_runtime,
    is_loopback_http_host,
    is_loopback_remote_addr,
    local_auto_login_enabled,
    validate_local_auto_login,
)
from ergonaut.utils.throttle import login_blocked, login_failed, login_succeeded

router = Router(tags=["auth"])


def _resolve_local_user():
    User = get_user_model()
    user = User.objects.filter(is_active=True, is_superuser=True).order_by("id").first()
    if user is None:
        user = User.objects.filter(is_active=True, is_staff=True).order_by("id").first()
    if user is None:
        user, _ = User.objects.get_or_create(
            username="local",
            defaults={"is_staff": True, "is_superuser": True, "is_active": True},
        )
    return user


class LocalAutoLoginMiddleware:
    """Authenticate loopback requests in local runtime when ERGONAUT_LOCAL_AUTO_LOGIN is enabled."""

    sync_capable = True
    async_capable = False

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        safe_configuration = False
        if local_auto_login_enabled():
            try:
                validate_local_auto_login()
            except ValueError:
                pass
            else:
                safe_configuration = not any(
                    name.lower() == "forwarded" or name.lower().startswith(("x-forwarded-", "x-real-ip"))
                    for name in request.headers
                )
        if (
            safe_configuration
            and is_local_runtime()
            and not request.path.startswith("/api/auth/logout")
            and not request.user.is_authenticated
            and is_loopback_remote_addr(request.META.get("REMOTE_ADDR"))
            and is_loopback_http_host(request.headers.get("host"))
        ):
            user = _resolve_local_user()
            sync_login(request, user, backend="django.contrib.auth.backends.ModelBackend")
        return self.get_response(request)


class ApiKeyAuth(HttpBearer):
    """``Authorization: Bearer ergo_...``: an API key made in Settings or with
    ``ergonaut manage api_key create``. It acts as the key's user."""

    def authenticate(self, request, token):
        from ergonaut.apps.users.models import ApiKey

        user = ApiKey.user_for(token)
        if user is not None:
            request.user = user
            request._ergonaut_auth_method = "api_key"
        return user


# The API's own endpoints: an API key, else the web app's session (with CSRF).
user_auth = [ApiKeyAuth(), django_auth]


class UserProfileSchema(Schema):
    id: str
    username: str
    email: str
    first_name: str
    last_name: str
    account_type: str


class LoginSchema(Schema):
    username: str
    password: str


@router.get("/profile", auth=JWTAuth(), response=UserProfileSchema)
def profile(request):
    return request.auth


@router.get("/csrf")
def csrf(request):
    """Sets the CSRF cookie the web app sends back on writes."""
    return {"csrftoken": get_token(request)}


@router.post("/login", response=UserProfileSchema)
async def login(request, data: LoginSchema):
    if login_blocked(request, data.username):
        raise HttpError(429, "Too many failed logins; try again later")
    user = await aauthenticate(request, username=data.username, password=data.password)
    if user is None:
        login_failed(request, data.username)
        raise HttpError(401, "Wrong username or password")
    login_succeeded(request, data.username)
    await alogin(request, user)
    return user


@router.post("/logout", auth=django_auth)
async def logout(request):
    await alogout(request)
    return {"ok": True}


@router.get("/me", auth=user_auth, response=UserProfileSchema)
def me(request):
    return request.auth


class ApiKeyOut(Schema):
    id: str
    name: str
    hint: str
    created_at: datetime
    last_used_at: datetime | None


class NewApiKeyIn(Schema):
    name: str


class NewApiKeyOut(ApiKeyOut):
    key: str  # shown this once


# Keys are made and revoked from a signed-in session, not with another key.
@router.get("/keys", auth=django_auth, response=list[ApiKeyOut])
def list_keys(request):
    return request.auth.api_keys.filter(revoked_at__isnull=True)


@router.post("/keys", auth=django_auth, response=NewApiKeyOut)
def create_key(request, data: NewApiKeyIn):
    from ergonaut.apps.users.models import ApiKey

    name = data.name.strip()
    if not name:
        raise HttpError(400, "Name the key after where it will be used")
    row, key = ApiKey.issue(request.auth, name[:100])
    return {**ApiKeyOut.from_orm(row).dict(), "key": key}


@router.delete("/keys/{key_id}", auth=django_auth)
def revoke_key(request, key_id: str):
    from django.utils import timezone

    revoked = request.auth.api_keys.filter(id=key_id, revoked_at__isnull=True).update(revoked_at=timezone.now())
    if not revoked:
        raise HttpError(404, "No such key")
    return {"ok": True}
