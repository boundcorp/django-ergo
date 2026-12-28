"""Tests for secret-safe BrowserPlugin.fill_secret_fields and origin checks."""

from __future__ import annotations

import logging
import traceback
from dataclasses import dataclass
from dataclasses import field
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote
from urllib.parse import quote_plus

import pytest
from django.contrib.auth import get_user_model

from django_ergo.bots.definition import BotDefinition
from django_ergo.bots.runtime import Bot
from django_ergo.bots.tools import ToolContext
from django_ergo.conversation.models import Worker
from django_ergo.plugins.browser import INPUT_WATCH
from django_ergo.plugins.browser import SESSION_FUNCTION
from django_ergo.plugins.browser import SecretFillOriginError
from django_ergo.plugins.browser_secrets import compile_secret_pattern
from django_ergo.plugins.browser_secrets import normalize_allowed_uris
from django_ergo.plugins.browser_secrets import scrub_payload
from django_ergo.plugins.browser_secrets import verify_page_origin

User = get_user_model()


def _make_browser_plugin(*, sessions: bool = False):
    bot = Bot(
        BotDefinition.from_dict(
            {
                "name": "surfer",
                "chats": {"main": {"skills": ["browser"]}},
                "plugins": [{"name": "browser", "sessions": sessions}],
            }
        )
    )
    return bot, bot.plugin("browser")


class FakeCdpSession:
    def __init__(self, target_id: str):
        self._target_id = target_id

    def send(self, method: str) -> dict[str, Any]:
        assert method == "Target.getTargetInfo"
        return {"targetInfo": {"targetId": self._target_id}}

    def detach(self) -> None:
        pass


class FakeLocator:
    def __init__(self, page: FakePage, selector: str):
        self._page = page
        self._selector = selector

    def fill(self, value: str) -> None:
        self._page.fill_calls.append((self._selector, value))
        if self._page.on_fill is not None:
            self._page.on_fill(self._selector, value)

    def click(self) -> None:
        self._page.click_calls.append(self._selector)
        if self._page.on_click is not None:
            self._page.on_click(self._selector)

    def press(self, key: str) -> None:
        self._page.press_calls.append((self._selector, key))
        if self._page.on_press is not None:
            self._page.on_press(self._selector, key)


@dataclass
class FakePage:
    url: str
    title_text: str = "Sign in"
    snapshot_text: str = (
        '- textbox "Password" [ref=e4]\n'
        '- textbox "TOTP" [ref=e5]\n'
        '- button "Submit" [ref=e6]'
    )
    target_id: str = "tab12345abcdef"
    user_inputs: int = 0
    acting: bool = False
    fill_calls: list[tuple[str, str]] = field(default_factory=list)
    click_calls: list[str] = field(default_factory=list)
    press_calls: list[tuple[str, str]] = field(default_factory=list)
    on_fill: Any = None
    on_click: Any = None
    on_press: Any = None
    context: Any = None

    def title(self) -> str:
        return self.title_text

    def wait_for_load_state(self) -> None:
        pass

    def aria_snapshot(self, *, mode: str = "ai") -> str:
        assert mode == "ai"
        return self.snapshot_text

    def evaluate(self, script: str) -> int | None:
        if script == INPUT_WATCH:
            count = self.user_inputs
            self.user_inputs = 0
            return count
        if "window.__ergoActing = true" in script:
            self.acting = True
            return None
        if "window.__ergoActing = false" in script:
            self.acting = False
            return None
        return None

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)


class FakeBrowserContext:
    def __init__(self, *pages: FakePage):
        self.pages = list(pages)
        for page in self.pages:
            page.context = self

    def new_cdp_session(self, page: FakePage) -> FakeCdpSession:
        return FakeCdpSession(page.target_id)


def _wire_fake_page(plugin, monkeypatch, page: FakePage) -> FakeBrowserContext:
    context = FakeBrowserContext(page)
    monkeypatch.setattr(plugin, "_run", lambda fn: fn(context))
    return context


# ---------------------------------------------------------------------------
# Origin / eTLD+1 verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("page_url", "allowed_uris"),
    [
        # Exact host (case-insensitive, trailing dot stripped)
        ("https://accounts.google.com/signin", ["https://accounts.google.com/signin"]),
        ("https://ACCOUNTS.GOOGLE.COM./login", ["https://accounts.google.com"]),
        # Subdomain / same eTLD+1 matching
        ("https://login.example.com/auth", ["https://example.com"]),
        ("https://example.com/auth", ["https://login.example.com"]),
        ("https://app.example.com/login", ["https://auth.example.com/signin"]),
        # Multi-part public suffixes
        ("https://a.example.co.uk/login", ["https://b.example.co.uk/signin"]),
        ("https://login.corp.org.uk/", ["https://corp.org.uk"]),
        ("https://sso.uni.ac.uk/", ["uni.ac.uk"]),
        ("https://portal.dept.gov.uk/", ["gov.uk", "dept.gov.uk"]),
        ("https://id.bank.com.au/", ["https://bank.com.au"]),
        ("https://a.shop.net.au/", ["https://b.shop.net.au"]),
        ("https://a.club.org.au/", ["https://club.org.au"]),
        ("https://a.store.co.nz/", ["https://b.store.co.nz"]),
        ("https://a.example.co.jp/", ["https://b.example.co.jp"]),
        ("https://a.example.ne.jp/", ["https://b.example.ne.jp"]),
        ("https://a.example.or.jp/", ["https://b.example.or.jp"]),
        ("https://a.example.com.br/", ["https://b.example.com.br"]),
        ("https://a.example.com.mx/", ["https://b.example.com.mx"]),
        ("https://a.example.co.in/", ["https://b.example.co.in"]),
        ("https://a.example.com.sg/", ["https://b.example.com.sg"]),
        ("https://a.example.com.hk/", ["https://b.example.com.hk"]),
        ("https://a.example.co.za/", ["https://b.example.co.za"]),
        ("https://a.example.com.tw/", ["https://b.example.com.tw"]),
        ("https://a.example.co.kr/", ["https://b.example.co.kr"]),
        ("https://a.example.com.cn/", ["https://b.example.com.cn"]),
        ("https://a.example.com.tr/", ["https://b.example.com.tr"]),
        ("https://a.example.co.il/", ["https://b.example.co.il"]),
        # Bare domains
        ("https://github.com/login", ["github.com"]),
        ("https://gist.github.com/login", ["github.com/session"]),
        # Localhost & loopback IPv4/IPv6 with HTTP allowed
        ("http://localhost/login", ["localhost"]),
        ("http://localhost:3000/login", ["localhost:3000"]),
        ("http://localhost:8080/login", ["https://localhost:8080"]),
        ("http://localhost:3000/login", ["http://localhost:3000/signin"]),
        ("http://127.0.0.1:8000/login", ["127.0.0.1"]),
        ("http://127.0.0.1:8000/login", ["https://127.0.0.1:8000"]),
        ("http://[::1]:8000/login", ["::1"]),
        ("http://[::1]:8000/login", ["[::1]:8000"]),
        ("http://[0:0:0:0:0:0:0:1]:8000/login", ["http://[::1]:8000"]),
        # Explicit http:// allowed for non-loopback
        ("http://intranet.local/login", ["http://intranet.local"]),
        ("https://intranet.local/login", ["http://intranet.local"]),
        # IPv4 / IPv6 exact match
        ("https://192.168.1.50/admin", ["192.168.1.50"]),
        ("https://[2001:db8::1]/admin", ["https://[2001:db8::1]/login"]),
        # Non-web androidapp:// ignored alongside valid web URI
        (
            "https://github.com/login",
            ["", "androidapp://com.github.android", "https://github.com/session"],
        ),
        (
            "https://github.com/login",
            ["github.com/login?next=https://evil.com"],
        ),
    ],
)
def test_origin_verification_allows_valid_matches(page_url, allowed_uris):
    targets = normalize_allowed_uris(allowed_uris)
    host = verify_page_origin(page_url, targets)
    assert host


@pytest.mark.parametrize(
    ("page_url", "allowed_uris"),
    [
        # Different hosts and multi-part public suffix isolation
        ("https://evil.co.uk/login", ["https://victim.co.uk/login"]),
        ("https://evil.org.uk/login", ["https://victim.org.uk/login"]),
        ("https://evil.com.au/login", ["https://victim.com.au/login"]),
        ("https://evil.co.jp/login", ["https://victim.co.jp/login"]),
        ("https://evil.com.br/login", ["https://victim.com.br/login"]),
        ("https://evil.co.il/login", ["https://victim.co.il/login"]),
        ("https://evil.github.io/login", ["https://victim.github.io/login"]),
        ("https://evil.co.uk/login", ["co.uk"]),
        # Lookalike domains
        ("https://example.com.evil.net/login", ["https://example.com"]),
        ("https://notexample.com/login", ["https://example.com"]),
        ("https://example.com.attacker.co.uk/login", ["https://example.com"]),
        ("https://evil-github.com/login", ["github.com"]),
        # Scheme downgrade protection
        ("http://bank.com/login", ["https://bank.com"]),
        ("http://bank.com/login", ["bank.com"]),
        ("http://sub.bank.com/login", ["https://bank.com"]),
        (
            "http://example.com/login",
            ["https://example.com", "http://dev.example.com"],
        ),
        # Non-HTTP schemes and invalid URLs
        ("about:blank", ["https://example.com"]),
        ("javascript:alert(1)", ["https://example.com"]),
        ("data:text/html,<input id=pw>", ["https://example.com"]),
        ("file:///etc/passwd", ["https://example.com"]),
        ("chrome://settings", ["https://example.com"]),
        ("", ["https://example.com"]),
        ("not-a-url", ["https://example.com"]),
        ("https://", ["https://example.com"]),
        ("https://example.com:99999/login", ["https://example.com"]),
        ("https://victim.com\\@evil.com/login", ["https://victim.com"]),
        # Localhost / IP isolation
        ("https://a.localhost/login", ["https://b.localhost"]),
        ("https://192.168.1.51/login", ["192.168.1.50"]),
        ("https://[2001:db8::2]/login", ["2001:db8::1"]),
    ],
)
def test_origin_verification_rejects_mismatches_and_downgrades(page_url, allowed_uris):
    targets = normalize_allowed_uris(allowed_uris)
    with pytest.raises(SecretFillOriginError):
        verify_page_origin(page_url, targets)


@pytest.mark.parametrize(
    "bad_allowed",
    [
        [],
        [""],
        ["   "],
        ["androidapp://com.example.app"],
        ["androidapp://com.example.app", "about:blank", "javascript:void(0)"],
        ["not a valid uri"],
    ],
)
def test_allowed_uris_fails_closed_when_no_valid_web_uri_remains(bad_allowed):
    with pytest.raises(SecretFillOriginError):
        normalize_allowed_uris(bad_allowed)


# ---------------------------------------------------------------------------
# BrowserPlugin.fill_secret_fields behavior & safety
# ---------------------------------------------------------------------------


def test_fill_secret_fields_not_exposed_as_llm_tool():
    _, plugin = _make_browser_plugin()
    ctx = ToolContext(
        bot=plugin.bot, session=SimpleNamespace(metadata={"bot_role": "main"})
    )
    outer_names = {t.name for t in plugin._tools()}
    driving_names = {t.name for t in plugin._tools(driving=True)}
    toolkit_names = {name for tk in plugin.toolkits(ctx) for name in tk.tools}
    assert toolkit_names  # sanity check: browser tools are registered
    for name_set in (outer_names, driving_names, toolkit_names):
        assert "fill_secret_fields" not in name_set
        assert "ergo_browser_fill_secret_fields" not in name_set
        assert not any("secret" in n for n in name_set)


def test_fill_secret_fields_validates_inputs(monkeypatch):
    _, plugin = _make_browser_plugin()
    page = FakePage(url="https://example.com/login")
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    with pytest.raises(ValueError, match="fields must be a non-empty"):
        plugin.fill_secret_fields(ctx, fields={}, allowed_uris=["https://example.com"])

    with pytest.raises(ValueError, match="non-empty string"):
        plugin.fill_secret_fields(
            ctx, fields={"": "secret"}, allowed_uris=["https://example.com"]
        )

    with pytest.raises(ValueError, match="allowed_uris must be a non-empty"):
        plugin.fill_secret_fields(ctx, fields={"e4": "secret"}, allowed_uris=[])

    with pytest.raises(ValueError, match="allowed_uris must be a non-empty"):
        plugin.fill_secret_fields(
            ctx, fields={"e4": "secret"}, allowed_uris="https://example.com"
        )

    with pytest.raises(TypeError, match="submit must be a bool"):
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": "secret"},
            allowed_uris=["https://example.com"],
            submit="yes",  # type: ignore[arg-type]
        )

    with pytest.raises(TypeError, match="submit must be a bool"):
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": "secret"},
            allowed_uris=["https://example.com"],
            submit=1,  # type: ignore[arg-type]
        )

    with pytest.raises(TypeError, match="scrub_values must be a sequence"):
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": "secret"},
            allowed_uris=["https://example.com"],
            scrub_values="secret",
        )

    with pytest.raises(TypeError, match="scrub_values must be a sequence"):
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": "secret"},
            allowed_uris=["https://example.com"],
            scrub_values={"secret"},  # type: ignore[arg-type]
        )

    with pytest.raises(TypeError, match="Each entry in scrub_values must be a string"):
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": "secret"},
            allowed_uris=["https://example.com"],
            scrub_values=["secret", 123],  # type: ignore[list-item]
        )

    assert page.fill_calls == []
    assert page.click_calls == []
    assert page.press_calls == []


def test_fill_secret_fields_zero_fills_on_origin_mismatch(monkeypatch):
    _, plugin = _make_browser_plugin()
    secret = "S3cr3t-Sentinel-99!"
    page = FakePage(url="https://evil.co.uk/phish")
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    with pytest.raises(SecretFillOriginError) as exc_info:
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": secret, "#totp": "654321"},
            allowed_uris=["https://victim.co.uk/login"],
            submit_target="e6",
        )

    assert "evil.co.uk" in str(exc_info.value)
    assert "victim.co.uk" in str(exc_info.value)
    assert secret not in str(exc_info.value)
    assert page.fill_calls == []
    assert page.click_calls == []


def test_fill_secret_fields_aborts_if_page_redirects_mid_fill(monkeypatch):
    _, plugin = _make_browser_plugin()
    pw = "pw-first-secret"
    totp = "987654-totp"
    page = FakePage(url="https://example.com/login")

    def redirect_on_first_fill(selector: str, value: str) -> None:
        page.url = "https://evil.net/steal"

    page.on_fill = redirect_on_first_fill
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    with pytest.raises(SecretFillOriginError):
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": pw, "e5": totp},
            allowed_uris=["https://example.com"],
            submit_target="e6",
        )

    assert page.fill_calls == [("aria-ref=e4", pw)]
    assert page.click_calls == []
    assert page.press_calls == []


@pytest.mark.parametrize(
    "submit_kwargs",
    [
        {"submit_target": "e6"},
        {"submit": True},
    ],
)
def test_fill_secret_fields_aborts_submit_if_last_fill_redirects(
    monkeypatch, submit_kwargs
):
    _, plugin = _make_browser_plugin()
    pw = "pw-first-secret"
    totp = "987654-totp"
    page = FakePage(url="https://example.com/login")

    def redirect_on_last_fill(selector: str, value: str) -> None:
        if selector == "aria-ref=e5":
            page.url = "https://evil.net/steal"

    page.on_fill = redirect_on_last_fill
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    with pytest.raises(SecretFillOriginError):
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": pw, "e5": totp},
            allowed_uris=["https://example.com"],
            **submit_kwargs,
        )

    assert page.fill_calls == [("aria-ref=e4", pw), ("aria-ref=e5", totp)]
    assert page.click_calls == []
    assert page.press_calls == []


def test_fill_secret_fields_submit_enter_presses_last_locator_and_scrubs_snapshot(
    monkeypatch,
):
    _, plugin = _make_browser_plugin()
    username = "alice@example.com"
    pw = "Visible$ecretOnError99"
    page = FakePage(url="https://example.com/login")

    def show_validation_error(selector: str, key: str) -> None:
        assert selector == "aria-ref=e4"
        assert key == "Enter"
        page.snapshot_text = (
            '- alert "Invalid credentials"\n'
            f'- textbox "Email" [ref=e3]: {username}\n'
            f'- textbox "Password" [ref=e4]: {pw}'
        )

    page.on_press = show_validation_error
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    result = plugin.fill_secret_fields(
        ctx,
        fields={"e3": username, "e4": pw},
        allowed_uris=["https://example.com"],
        submit=True,
    )

    assert page.fill_calls == [
        ("aria-ref=e3", username),
        ("aria-ref=e4", pw),
    ]
    assert page.press_calls == [("aria-ref=e4", "Enter")]
    assert page.click_calls == []
    assert result["submitted"] is True
    assert result["filled_targets"] == ["e3", "e4"]
    assert "Invalid credentials" in result["snapshot"]
    assert pw not in result["snapshot"]
    assert username not in result["snapshot"]
    assert "[REDACTED]" in result["snapshot"]


def test_fill_secret_fields_scrub_values_subset_vs_default_none(monkeypatch):
    _, plugin = _make_browser_plugin()
    username = "alice@example.com"
    pw = "Sub$etSecret42"
    totp = "654987"
    ctx = ToolContext(bot=plugin.bot)

    def make_page() -> FakePage:
        return FakePage(
            url=f"https://example.com/login?user={username}&pw={pw}",
            title_text=f"Sign in {username} {pw} {totp}",
            snapshot_text=(
                f'- textbox "Email" [ref=e3]: {username}\n'
                f'- textbox "Password" [ref=e4]: {pw}\n'
                f'- textbox "TOTP" [ref=e5]: {totp}'
            ),
        )

    # Custom scrub_values leaves non-secret username intact while redacting secrets.
    page_subset = make_page()
    _wire_fake_page(plugin, monkeypatch, page_subset)
    subset_result = plugin.fill_secret_fields(
        ctx,
        fields={"e3": username, "e4": pw, "e5": totp},
        allowed_uris=["https://example.com"],
        scrub_values=[pw, totp],
    )
    assert username in subset_result["url"]
    assert username in subset_result["title"]
    assert username in subset_result["snapshot"]
    assert pw not in repr(subset_result)
    assert totp not in repr(subset_result)
    assert "[REDACTED]" in subset_result["snapshot"]

    # Default scrub_values=None scrubs all filled values fail-safely.
    _, plugin_default = _make_browser_plugin()
    ctx_default = ToolContext(bot=plugin_default.bot)
    page_default = make_page()
    _wire_fake_page(plugin_default, monkeypatch, page_default)
    default_result = plugin_default.fill_secret_fields(
        ctx_default,
        fields={"e3": username, "e4": pw, "e5": totp},
        allowed_uris=["https://example.com"],
    )
    assert username not in repr(default_result)
    assert pw not in repr(default_result)
    assert totp not in repr(default_result)
    assert "[REDACTED]" in default_result["snapshot"]


def test_fill_secret_fields_preserves_metadata_when_secret_matches_target_or_key(
    monkeypatch,
):
    _, plugin = _make_browser_plugin()
    page = FakePage(
        url="https://example.com/login?ref=e1&mode=pass",
        title_text="Sign in e1 pass",
        snapshot_text=(
            '- textbox "Code" [ref=e2]: e1\n- textbox "Password" [ref=e3]: pass'
        ),
        target_id="e1pass99abcdef",
    )
    _wire_fake_page(plugin, monkeypatch, page)
    monkeypatch.setattr(plugin, "_check_tab", lambda use, tab_id, p: "note e1 pass")
    ctx = ToolContext(bot=plugin.bot)

    result = plugin.fill_secret_fields(
        ctx,
        fields={"e1": "e1", "#pass": "pass"},
        allowed_uris=["https://example.com"],
    )

    assert set(result.keys()) == {
        "tab",
        "title",
        "url",
        "snapshot",
        "filled_targets",
        "submitted",
        "origin_verified",
        "note",
    }
    assert result["tab"] == "e1pass99"
    assert result["filled_targets"] == ["e1", "#pass"]
    assert result["submitted"] is False
    assert result["origin_verified"] is True
    assert result["title"] == "Sign in [REDACTED] [REDACTED]"
    assert result["url"] == "https://example.com/login?ref=[REDACTED]&mode=[REDACTED]"
    assert result["note"] == "note [REDACTED] [REDACTED]"
    assert "e1" not in result["snapshot"]
    assert "pass" not in result["snapshot"]
    assert "[REDACTED]" in result["snapshot"]


def test_fill_secret_fields_success_and_submit(monkeypatch):
    _, plugin = _make_browser_plugin()
    pw = "CorrectHorse!42"
    totp = "482910"
    page = FakePage(url="https://login.example.com/auth")
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    result = plugin.fill_secret_fields(
        ctx,
        fields={"e4": pw, "#totp": totp},
        allowed_uris=["androidapp://com.example", "https://example.com"],
        submit_target="e6",
    )

    assert page.fill_calls == [("aria-ref=e4", pw), ("#totp", totp)]
    assert page.click_calls == ["aria-ref=e6"]
    assert result["tab"] == "tab12345"
    assert result["title"] == "Sign in"
    assert result["url"] == "https://login.example.com/auth"
    assert result["filled_targets"] == ["e4", "#totp"]
    assert result["submitted"] is True
    assert result["origin_verified"] is True
    assert "textbox" in result["snapshot"]


def test_fill_secret_fields_respects_user_takeover(monkeypatch):
    _, plugin = _make_browser_plugin()
    page = FakePage(url="https://example.com/login", user_inputs=1)
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    # First two user interruptions warn via note and still allow filling.
    res1 = plugin.fill_secret_fields(
        ctx, fields={"e4": "pw1"}, allowed_uris=["https://example.com"]
    )
    assert "1 of 3 times" in res1["note"]

    page.user_inputs = 1
    res2 = plugin.fill_secret_fields(
        ctx, fields={"e4": "pw2"}, allowed_uris=["https://example.com"]
    )
    assert "2 of 3 times" in res2["note"]

    # Third interruption triggers takeover block before any fill runs.
    page.user_inputs = 1
    before_count = len(page.fill_calls)
    with pytest.raises(RuntimeError, match="taken it over"):
        plugin.fill_secret_fields(
            ctx, fields={"e4": "pw3"}, allowed_uris=["https://example.com"]
        )
    assert len(page.fill_calls) == before_count


def test_fill_secret_fields_scrubs_snapshot_url_title_and_nested_payload(monkeypatch):
    _, plugin = _make_browser_plugin()
    pw = "My$ecret Pass+1/2"
    totp = "739201"
    encoded_q = quote(pw, safe="")
    encoded_qp = quote_plus(pw)
    # Also test a secret that is a substring of "[REDACTED]" to confirm
    # single-pass replacement never corrupts "[REDACTED]".
    short_secret = "RED"

    page = FakePage(
        url=f"https://example.com/cb?pw={encoded_q}&qp={encoded_qp}",
        title_text=f"Auth {pw} ({totp}) {short_secret}",
        snapshot_text=(
            f'- textbox "Password" [ref=e4]: {pw}\n'
            f'- text "{encoded_q}"\n'
            f'- text "{encoded_qp}"\n'
            f'- textbox "TOTP" [ref=e5]: {totp}\n'
            f'- text "{short_secret}"'
        ),
        user_inputs=1,
    )
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    # Inject a secret-echoing note via _check_tab to test scrubbing on note too.
    monkeypatch.setattr(
        plugin, "_check_tab", lambda use, tab_id, p: f"notice {pw} {encoded_q}"
    )

    result = plugin.fill_secret_fields(
        ctx,
        fields={"e4": pw, "e5": totp, "#short": short_secret},
        allowed_uris=["https://example.com"],
    )

    serialized = repr(result)
    without_marker = serialized.replace("[REDACTED]", "")
    for sentinel in (pw, encoded_q, encoded_qp, totp, short_secret):
        assert sentinel not in without_marker
    assert "[REDACTED]" in result["snapshot"]
    assert "[REDACTED]" in result["url"]
    assert "[REDACTED]" in result["title"]
    assert "[REDACTED]" in result["note"]
    assert "[[REDACTED]" not in serialized

    pattern = compile_secret_pattern([pw, totp])
    nested = scrub_payload(
        {
            "outer": [
                {"url": f"https://example.com/?p={encoded_qp}", "items": (pw, totp)}
            ]
        },
        pattern,
    )
    assert nested == {
        "outer": [
            {
                "url": "https://example.com/?p=[REDACTED]",
                "items": ("[REDACTED]", "[REDACTED]"),
            }
        ]
    }


def test_fill_secret_fields_scrubs_exceptions_and_logs(monkeypatch, caplog):
    _, plugin = _make_browser_plugin()
    pw = "Top$ecret!Pass"
    encoded = quote(pw, safe="")
    page = FakePage(url="https://example.com/login")

    def explode(selector: str, value: str) -> None:
        msg = f"locator.fill({value!r}) failed at url?p={encoded}"
        raise TimeoutError(msg)

    page.on_fill = explode
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=plugin.bot)

    with caplog.at_level(logging.DEBUG), pytest.raises(TimeoutError) as exc_info:
        plugin.fill_secret_fields(
            ctx,
            fields={"e4": pw},
            allowed_uris=["https://example.com"],
        )

    err_text = str(exc_info.value)
    tb_text = "".join(
        traceback.format_exception(
            type(exc_info.value), exc_info.value, exc_info.value.__traceback__
        )
    )
    assert pw not in err_text
    assert encoded not in err_text
    assert "[REDACTED]" in err_text
    assert pw not in tb_text
    assert encoded not in tb_text
    assert exc_info.value.__cause__ is None
    assert pw not in caplog.text
    assert encoded not in caplog.text


@pytest.mark.django_db(transaction=True)
def test_fill_secret_fields_scrubs_worker_state(monkeypatch):
    bot, plugin = _make_browser_plugin(sessions=True)
    user = User.objects.create(username="secret-fill-user")
    session = (
        bot.create_session_sync(user) if hasattr(bot, "create_session_sync") else None
    )
    if session is None:
        from asgiref.sync import async_to_sync

        session = async_to_sync(bot.root_session)(user)
    worker = Worker.objects.create(
        bot_name=bot.name,
        session=session,
        function=SESSION_FUNCTION,
        status="running",
        title="Browser",
        state={"current": {}, "opened": [], "seen": {}, "interrupts": {}},
    )

    pw = "WorkerStateSecret!88"
    page = FakePage(url="https://example.com/login")

    def redirect_with_secret(_selector: str) -> None:
        page.url = f"https://example.com/done?pw={quote(pw, safe='')}"

    page.on_click = redirect_with_secret
    _wire_fake_page(plugin, monkeypatch, page)
    ctx = ToolContext(bot=bot, session=session, user=user)

    result = plugin.fill_secret_fields(
        ctx,
        fields={"e4": pw},
        allowed_uris=["https://example.com"],
        submit_target="e6",
    )

    worker.refresh_from_db()
    assert pw not in repr(result)
    assert quote(pw, safe="") not in repr(result)
    assert pw not in repr(worker.state)
    assert quote(pw, safe="") not in repr(worker.state)
    assert "[REDACTED]" in worker.state["seen"]["tab12345"]
