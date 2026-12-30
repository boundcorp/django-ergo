"""Distribution contents are prepared before Poetry enumerates package files."""

import importlib.util
import tomllib
from pathlib import Path
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[4]


def test_distribution_extras_and_build_backend():
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    poetry = config["tool"]["poetry"]
    assert poetry["dependencies"]["celery"]["optional"] is True
    assert poetry["extras"]["distributed"] == ["celery"]
    assert "celery" not in poetry["extras"]["local"]
    assert config["build-system"]["build-backend"] == "build_backend"
    assert any(
        item["path"] == "ergonaut/frontend_dist/**/*" and "wheel" in item["format"] for item in poetry["include"]
    )
    assert '-e ".[distributed]"' in (ROOT / "Makefile").read_text()
    docker = (ROOT / "Dockerfile").read_text()
    assert "-r requirements.freeze.txt" in docker
    assert "ergonaut/build_backend.py /app/" in docker


def test_frontend_build_replaces_stale_assets_and_sdist_needs_no_node(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("frontend_build_test", ROOT / "build_frontend.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "__file__", str(tmp_path / "build_frontend.py"))
    source = tmp_path / "frontend" / "dist"
    target = tmp_path / "ergonaut" / "frontend_dist"
    source.mkdir(parents=True)
    target.mkdir(parents=True)
    (source / "index.html").write_text("app")
    (target / "stale.js").write_text("old")
    npm = Mock(side_effect=AssertionError("prebuilt assets must not require Node"))
    monkeypatch.setattr(module.subprocess, "run", npm)
    module.build()
    assert (target / "index.html").read_text() == "app"
    assert not (target / "stale.js").exists()
    (source / "index.html").unlink()
    module.build()  # Wheel from an sdist with only packaged assets.
    npm.assert_not_called()
