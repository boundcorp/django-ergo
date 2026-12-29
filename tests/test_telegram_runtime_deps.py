"""Dependency and lock alignment checks for the Telethon Telegram runtime extra."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]


def _pinned_freeze() -> dict[str, str]:
    freeze_path = ROOT / "ergonaut" / "requirements.freeze.txt"
    pinned: dict[str, str] = {}
    for raw_line in freeze_path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, version = line.partition("==")
        assert sep == "==", f"Unpinned line in requirements.freeze.txt: {raw_line}"
        pinned[name.lower()] = version
    return pinned


def test_pyproject_declares_bounded_telethon_extra_and_keeps_base_minimal():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    project = data["project"]
    base_names = {Requirement(dep).name.lower() for dep in project["dependencies"]}
    assert "telethon" not in base_names

    extras = project["optional-dependencies"]
    telegram_reqs = [Requirement(dep) for dep in extras["telegram"]]
    telethon_req = next(
        (req for req in telegram_reqs if req.name.lower() == "telethon"), None
    )
    assert telethon_req is not None
    assert str(telethon_req.specifier), "Telethon requirement must be bounded"
    assert not telethon_req.specifier.contains("2.0.0"), "Must cap major version <2"

    dev_reqs = {
        Requirement(dep).name.lower(): Requirement(dep) for dep in extras["dev"]
    }
    assert "telethon" in dev_reqs
    assert dev_reqs["telethon"].specifier == telethon_req.specifier


def test_ergonaut_packaging_and_lock_include_telethon():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    telethon_req = next(
        Requirement(dep)
        for dep in data["project"]["optional-dependencies"]["telegram"]
        if Requirement(dep).name.lower() == "telethon"
    )

    ergonaut_pyproject = tomllib.loads(
        (ROOT / "ergonaut" / "pyproject.toml").read_text()
    )
    ergo_dep = ergonaut_pyproject["tool"]["poetry"]["dependencies"]["django-ergo"]
    assert "telegram" in ergo_dep["extras"]

    makefile = (ROOT / "ergonaut" / "Makefile").read_text()
    assert re.search(r"\.\.\[[^\]]*\btelegram\b[^\]]*\]", makefile)

    dockerfile = (ROOT / "ergonaut" / "Dockerfile").read_text()
    assert re.search(r"/ergo\[[^\]]*\btelegram\b[^\]]*\]", dockerfile)

    workflow = (ROOT / ".github" / "workflows" / "ergonaut.yml").read_text()
    assert len(re.findall(r"\.\.\[[^\]]*\btelegram\b[^\]]*\]", workflow)) == 1
    assert "requirements.freeze.txt" in workflow

    pinned = _pinned_freeze()
    assert "telethon" in pinned
    assert telethon_req.specifier.contains(pinned["telethon"])
    for transitive in ("pyaes", "rsa", "pyasn1"):
        assert transitive in pinned
