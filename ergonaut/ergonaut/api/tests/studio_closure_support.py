"""The real Storytime bot from an ergo-bots checkout, with every provider faked or bombed.

Real: bot.yaml, tool modules, tables, migrations (with their triggers), service intake, ``Bot.ask``,
the tool dispatch, the sealed-plan guard and the bridge's real queue adapter. Faked: the model and
the policy reviewer model. Every internet socket raises, so nothing can reach a provider.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from django.core.management import call_command
from django.test import Client
from django_ergo.bots import policy_review, service_intake, webhooks
from django_ergo.bots.registry import BotRegistry
from django_ergo.conversation.models import ConversationSession

from ergonaut.api.tests import studio_bridge_support as support
from ergonaut.api.tests.test_studio_render_bridge import (
    LEE_TELEGRAM_ID,
    TEST_BRIDGE_HOST,
    TEST_TOKEN_NEXT,
    TEST_TOKEN_PRIMARY,
    _bridge_headers,
    _key_ids,
    _make_policy,
    _sample_submit_body,
)
from ergonaut.apps.users.factories import UserFactory
from ergonaut.studio_bridge.config import compute_token_sha256

CHECKOUT = os.environ.get("ERGO_BOTS_CHECKOUT", "")
# Neutral names: this repository is public, so nothing is copied from the live bot's issuer config.
PROJECT = "title-e"
EPISODE = "ep01"
INTENT = "first-image"
OWNER = "owner@example.com"


def _usage():
    return SimpleNamespace(input_tokens=10, output_tokens=5, cache_creation_input_tokens=0, cache_read_input_tokens=0)


def _response(*blocks):
    return SimpleNamespace(content=list(blocks), stop_reason="tool_use", usage=_usage())


class StallingClient:
    """The stalled shape: a skill load that fails, then a reply, and no queue call."""

    def __init__(self):
        self.calls: list[dict] = []
        self.messages = self
        self.step = 0

    async def create(self, **kwargs):
        self.calls.append(json.loads(json.dumps(kwargs, default=str)))
        self.step += 1
        if self.step % 2:
            return _response(
                SimpleNamespace(
                    type="tool_use", id=f"load_{self.step}", name="ergo_skill_load", input={"name": "introspection"}
                )
            )
        return _response(
            SimpleNamespace(
                type="tool_use",
                id=f"reply_{self.step}",
                name="send_reply",
                input={"type": "message", "text": "Nothing was enqueued."},
            )
        )


class SwitchingClient:
    """Delegates to whichever scripted model the test picks."""

    def __init__(self):
        self.stall = StallingClient()
        self.follow = support.PlanFollowingClient()
        self.mode = "stall"
        self.messages = self
        self.calls: list[dict] = []

    async def create(self, **kwargs):
        response = await (self.stall if self.mode == "stall" else self.follow).create(**kwargs)
        self.calls.append((self.stall if self.mode == "stall" else self.follow).calls[-1])
        return response


def _use_test_issuer(config: Path) -> None:
    """Point the bot's one service issuer at this test's credential and project."""
    data = yaml.safe_load(config.read_text())
    [intake] = [p for p in data["plugins"] if isinstance(p, dict) and p.get("name") == "service_intake"]
    issuer = intake["issuers"]["storytime-studio"]
    issuer["auth"] = {"key_id": _key_ids()}
    issuer["projects"] = {PROJECT: {"humans": [LEE_TELEGRAM_ID]}}
    # The bot's own owner username becomes the test user's, wherever it is configured.
    [telegram] = [p for p in data["plugins"] if isinstance(p, dict) and p.get("name") == "telegram"]
    live_owner = telegram["users"][LEE_TELEGRAM_ID]["username"]
    config.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True).replace(live_owner, OWNER))


@pytest.fixture
def no_network(monkeypatch):
    attempts: list = []
    real = socket.socket.connect

    def connect(sock, address):
        if sock.family != socket.AF_UNIX:
            attempts.append(address)
            raise AssertionError(f"network call attempted in a no-provider test: {address}")
        return real(sock, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    return attempts


def fence_migrations(root: Path) -> list[Path]:
    """The Storytime fence migration, whatever number it carries on the checkout's branch."""
    return sorted((root / "migrations").glob("*_closed_queue_intent.py"))


def require_checkout() -> None:
    """Skip on a machine without a checkout; in CI, or given a wrong one, fail."""
    if CHECKOUT and fence_migrations(Path(CHECKOUT) / "storytime"):
        return
    problem = "set ERGO_BOTS_CHECKOUT to an ergo-bots checkout with the Storytime closed_queue_intent migration"
    if CHECKOUT or os.environ.get("CI"):
        pytest.fail(problem, pytrace=False)
    pytest.skip(problem)


@pytest.fixture
def studio(transactional_db, settings, tmp_path, monkeypatch, no_network):
    require_checkout()
    from ergonaut.apps.bots.tasks import _run_service_request_now
    from ergonaut.studio_bridge import intake as bridge_intake

    lee = UserFactory(username=OWNER, email=OWNER, telegram_id=LEE_TELEGRAM_ID)
    folder = tmp_path / "bots" / uuid.uuid4().hex
    shutil.copytree(
        Path(CHECKOUT) / "storytime", folder / "storytime", ignore=shutil.ignore_patterns("__pycache__", "test_*")
    )
    shutil.copy(Path(CHECKOUT) / "providers.yaml", folder / "providers.yaml")
    _use_test_issuer(folder / "storytime" / "bot.yaml")

    client = SwitchingClient()
    bot = support.load_bot(folder / "storytime", client)
    bot.plugin("telegram").api = support.FakeTelegramApi()
    call_command("migrate", "ergo_bot_storytime", interactive=False, verbosity=0)
    registry = BotRegistry()
    registry.add(bot)
    previous = webhooks.get_registry()
    webhooks.set_registry(registry)

    reviewer = support.FakeReviewerEngine()
    monkeypatch.setattr(policy_review, "reviewer_engine", lambda *_a: (reviewer, "claude/test-small"))
    monkeypatch.setattr(service_intake, "service_spend_problem", lambda *_a: "")
    dispatched: list[str] = []
    settings.DJANGO_ERGO = {**getattr(settings, "DJANGO_ERGO", {}), "SERVICE_REQUEST_RUNNER": dispatched.append}
    bridge_intake._reset_for_tests()

    owning = ConversationSession.objects.create(bot_name="storytime", user=lee)
    policy = _make_policy(owning_session_id=str(owning.id), lee_username=lee.username)
    account = policy["account_bindings"]["studio_user:lee"]
    project = account["approved_projects"].pop("title-e")
    account["approved_projects"][PROJECT] = {**project, "storytime_project": PROJECT, "allowed_episodes": [EPISODE]}

    settings.STORYTIME_RENDER_BRIDGE_ENABLED = True
    settings.STORYTIME_RENDER_BRIDGE_SERVICE_ID = "storytime-studio"
    settings.STORYTIME_RENDER_BRIDGE_TOKEN_SHA256 = compute_token_sha256(TEST_TOKEN_PRIMARY)
    settings.STORYTIME_RENDER_BRIDGE_TOKEN_SHA256_NEXT = compute_token_sha256(TEST_TOKEN_NEXT)
    settings.STORYTIME_RENDER_BRIDGE_REVOKED_SHA256 = []
    settings.STORYTIME_RENDER_BRIDGE_TRANSPORT_MODE = "direct_tls"
    settings.STORYTIME_RENDER_BRIDGE_ALLOWED_HOSTS = [TEST_BRIDGE_HOST]
    settings.STORYTIME_RENDER_BRIDGE_TIMESTAMP_SKEW_SECONDS = 60
    settings.STORYTIME_RENDER_BRIDGE_POLICY_FILE = ""
    settings.STORYTIME_RENDER_BRIDGE_POLICY_JSON = json.dumps(policy)
    settings.STORYTIME_RENDER_BRIDGE_ALLOW_FIXTURE_ADAPTER = False
    bot.table("Project").objects.create(slug=PROJECT)
    bot.table("Episode").objects.create(project=PROJECT, key=EPISODE)

    def drain() -> list[str]:
        from django_ergo.conversation.models import ExternalServiceRequest

        pending = ExternalServiceRequest.objects.filter(status="admitted").order_by("received_at")
        return [_run_service_request_now(str(pk)) for pk in pending.values_list("pk", flat=True)]

    def submit(key="studio-first", intent=INTENT, *, run=True, **overrides):
        body = _sample_submit_body(
            studio_project_id=PROJECT,
            episode=EPISODE,
            max_attempts=1,
            intents=[{**_sample_submit_body()["intents"][0], "intent_id": intent, "revision": 1}],
        )
        body.update(overrides)
        response = Client().post(
            "/api/studio-render-bridge/v1/submit",
            data=json.dumps(body),
            content_type="application/json",
            **_bridge_headers(idempotency_key=key),
        )
        if run and response.status_code in (200, 201):
            drain()
        return response

    def status(job_id):
        return Client().get(f"/api/studio-render-bridge/v1/jobs/{job_id}", **_bridge_headers())

    def stalled(**kwargs):
        """A stalled job: intake completed, turn replied, nothing enqueued."""
        from ergonaut.apps.bots.models import StudioBridgeJob

        client.mode = "stall"
        response = submit(**kwargs)
        assert response.status_code == 201, response.content
        job = StudioBridgeJob.objects.get(pk=response.json()["job_id"])
        assert (job.status, job.intake_status) == ("uncertain", "completed"), (job.status, job.intake_response)
        return job

    try:
        yield SimpleNamespace(
            bot=bot,
            client=client,
            reviewer=reviewer,
            lee=lee,
            dispatched=dispatched,
            drain=drain,
            submit=submit,
            status=status,
            stalled=stalled,
            table=bot.table,
            network=no_network,
        )
    finally:
        webhooks.set_registry(previous)
        bridge_intake._reset_for_tests()
