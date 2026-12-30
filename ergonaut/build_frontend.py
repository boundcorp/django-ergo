"""Prepare SPA assets for a distribution build (editable/Docker paths stay intact)."""

import shutil
import subprocess
from pathlib import Path


def build():
    root = Path(__file__).parent
    source = root / "frontend" / "dist"
    target = root / "ergonaut" / "frontend_dist"
    if not (source / "index.html").is_file():
        if (target / "index.html").is_file():
            return  # Building a wheel from an sdist with bundled assets.
        if not (root / "frontend" / "package.json").is_file():
            raise RuntimeError("Missing frontend assets; run `make frontend_bundle` before packaging")
        shared = root.parent / "packages" / "ergo-chat-ui"
        for folder in (shared, root / "frontend"):
            subprocess.run(["npm", "ci"], cwd=folder, check=True)
            subprocess.run(["npm", "run", "build"], cwd=folder, check=True)
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(source, target)


if __name__ == "__main__":
    build()
