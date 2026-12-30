"""Find the bots this Ergonaut serves and the people who use them.

``ERGONAUT_BOTS`` (default ``/bot``) is a path, or several separated by
``:``. Every folder at or under each path with a ``bot.yaml`` is a bot, and
a bot folder inside another bot's folder is its sub-bot, which the parent
can message (see ``django_ergo.bots.registry``)::

    config/
      bot.yaml          # boundcorp, the root bot
      kitchen/
        bot.yaml        # kitchen, a sub-bot of boundcorp

A path may instead hold an ``ergonaut.yaml`` that lists bot folders (each
searched the same way) and people::

      bots: [kitchen, ../sysadmin]
      people:
        lee: {telegram: 123456789, timezone: America/Los_Angeles}

``people:`` can also sit in a bot's own ``bot.yaml``. Each person becomes a
Django user (created if missing, updated otherwise), and their Telegram id
is added to every Telegram plugin, so the plugins and the web app agree on
who is who.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from django.contrib.auth import get_user_model
from django_ergo.bots.definition import CONFIG_FILE
from django_ergo.bots.providers import PROVIDERS_FILE, Providers, load_providers
from django_ergo.bots.registry import BotRegistry, find_bot_folders
from django_ergo.bots.tags import TagError, TagHints, merge_tag_hints, parse_tag_hints
from django_ergo.conversation.tag_syntax import MessageTagCatalog, parse_message_tags

logger = logging.getLogger(__name__)

HOST_CONFIG = "ergonaut.yaml"
DEFAULT_BOTS = "/bot"


class ErgonautConfigError(ValueError):
    pass


@dataclass
class Person:
    username: str
    telegram: int | None = None
    timezone: str = ""
    email: str = ""
    name: str = ""


@dataclass
class Setup:
    folders: list[Path] = field(default_factory=list)
    people: dict[str, Person] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)  # bot folder -> why it was skipped
    providers: Providers = field(default_factory=Providers)
    tag_hints: TagHints = field(default_factory=TagHints)
    message_tags: MessageTagCatalog = field(default_factory=MessageTagCatalog)
    message_tagging_enabled: bool | None = None


def bot_paths(value: str | None = None) -> list[Path]:
    value = (
        value
        if value is not None
        else os.environ.get("ERGONAUT_BOTS")
        or (
            str(Path(os.environ.get("DATA_DIR", "~/.ergonaut")).expanduser() / "bots")
            if os.environ.get("ERGONAUT_RUNTIME", "").strip().lower() == "local"
            else DEFAULT_BOTS
        )
    )
    return [Path(p).expanduser() for p in value.split(":") if p.strip()]


def _read_yaml(path: Path) -> dict:
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        msg = f"{path} must be a mapping"
        raise ErgonautConfigError(msg)
    return data


def _add_people(setup: Setup, data: dict, source: Path) -> None:
    people = data.get("people") or {}
    if not isinstance(people, dict):
        msg = f"people in {source} must map usernames to details"
        raise ErgonautConfigError(msg)
    for username, details in people.items():
        details = details or {}
        telegram = details.get("telegram")
        setup.people[str(username)] = Person(
            username=str(username),
            telegram=int(telegram) if telegram is not None else None,
            timezone=str(details.get("timezone") or ""),
            email=str(details.get("email") or ""),
            name=str(details.get("name") or ""),
        )


def find_setup(paths: list[Path] | None = None) -> Setup:
    setup = Setup()
    for path in paths if paths is not None else bot_paths():
        if (path / HOST_CONFIG).is_file() and not (path / CONFIG_FILE).is_file():
            data = _read_yaml(path / HOST_CONFIG)
            _add_people(setup, data, path / HOST_CONFIG)
            _add_tag_hints(setup, data.get("tags"), path / HOST_CONFIG)
            _add_message_tag_config(setup, data, path / HOST_CONFIG)
            folders = []
            for listed in data.get("bots") or []:
                folder = (path / listed).resolve()
                if not (folder / CONFIG_FILE).is_file():
                    msg = f"No {CONFIG_FILE} in {folder}"
                    raise ErgonautConfigError(msg)
                folders.extend(find_bot_folders(folder))
        elif path.is_dir():
            folders = find_bot_folders(path)
        else:
            logger.info("No bots at %s", path)
            continue
        for folder in folders:
            if folder in setup.folders:
                continue
            try:
                _add_people(setup, _read_yaml(folder / CONFIG_FILE), folder / CONFIG_FILE)
            except Exception as exc:  # noqa: BLE001 — skip this bot, load the others
                logger.exception("Skipping bot folder %s", folder)
                setup.failed[str(folder)] = f"{type(exc).__name__}: {exc}"[:2000]
                continue
            setup.folders.append(folder)
    _add_providers(setup, paths if paths is not None else bot_paths())
    return setup


def _add_providers(setup: Setup, paths: list[Path]) -> None:
    """The providers.yaml at the top of a bot path (see django_ergo.bots.providers)."""
    try:
        setup.providers = load_providers(paths)
    except Exception as exc:  # noqa: BLE001 — the bots still load, on their own engines
        logger.exception("Skipping %s", PROVIDERS_FILE)
        setup.failed[PROVIDERS_FILE] = f"{type(exc).__name__}: {exc}"[:2000]


def _add_tag_hints(setup: Setup, raw_tags, source: Path) -> None:
    """Optional ``tags:`` autocomplete hints in ``ergonaut.yaml``."""
    if raw_tags is None:
        return
    try:
        setup.tag_hints = merge_tag_hints(setup.tag_hints, parse_tag_hints(raw_tags))
    except TagError as exc:
        logger.exception("Skipping tags hints in %s", source)
        setup.failed[f"{source}:tags"] = f"{type(exc).__name__}: {exc}"[:2000]


def _add_message_tag_config(setup: Setup, data: dict, source: Path) -> None:
    """Validate optional host-level ``message_tags:`` / ``message_tagging_enabled:``."""
    if "message_tagging_enabled" in data and data["message_tagging_enabled"] is not None:
        val = data["message_tagging_enabled"]
        if isinstance(val, bool):
            setup.message_tagging_enabled = val
        else:
            setup.failed[f"{source}:message_tagging_enabled"] = (
                "ErgonautConfigError: message_tagging_enabled must be true or false"
            )
    raw_message_tags = data.get("message_tags")
    if raw_message_tags is None:
        return
    try:
        setup.message_tags = parse_message_tags(raw_message_tags)
    except TagError as exc:
        logger.exception("Skipping message_tags in %s", source)
        setup.failed[f"{source}:message_tags"] = f"{type(exc).__name__}: {exc}"[:2000]


def load_registry(setup: Setup | None = None) -> BotRegistry:
    setup = setup or find_setup()
    registry = BotRegistry.from_paths(setup.folders, skip_broken=True)
    registry.failed = {**setup.failed, **registry.failed}
    registry.providers = setup.providers
    registry.tag_hints = setup.tag_hints
    registry.message_tags = setup.message_tags
    registry.message_tagging_enabled = setup.message_tagging_enabled
    telegram_ids = {str(p.telegram): p.username for p in setup.people.values() if p.telegram}
    for bot in registry:
        plugin = bot.plugin("telegram")
        if plugin is not None:
            for telegram_id, username in telegram_ids.items():
                plugin.users.setdefault(telegram_id, username)
    return registry


def sync_people(setup: Setup | None = None) -> list[str]:
    """Create or update a user per person. Returns the usernames created."""
    setup = setup or find_setup()
    User = get_user_model()
    created_names = []
    for person in setup.people.values():
        user, created = User.objects.get_or_create(username=person.username)
        if created:
            user.set_unusable_password()
            created_names.append(person.username)
        if person.email:
            user.email = person.email
        if person.name:
            first, _, last = person.name.partition(" ")
            user.first_name, user.last_name = first, last
        if person.timezone:
            user.timezone = person.timezone
        if person.telegram is not None:
            user.telegram_id = person.telegram
        user.save()
    return created_names
