"""
The version comes from the code. Installs made from the 1.1.0 templates have
VERSION=1.1.0 in backend/.env, which must not override it; the frontend
(package.json) shows the same version.
"""
import json
from pathlib import Path

import pytest

from config import Settings


def test_env_cannot_override_version(monkeypatch):
    monkeypatch.setenv("VERSION", "1.1.0")
    assert Settings(_env_file=None).VERSION == Settings.VERSION != "1.1.0"


def test_env_templates_have_no_version():
    backend = Path(__file__).resolve().parents[1]
    for name in (".env.example", ".env.docker"):
        path = backend / name
        if path.exists():
            assert not any(line.startswith("VERSION=") for line in path.read_text().splitlines()), name


def test_frontend_shows_the_same_version():
    package = Path(__file__).resolve().parents[2] / "frontend" / "package.json"
    if not package.exists():
        pytest.skip("frontend not in this checkout")
    assert json.loads(package.read_text())["version"] == Settings.VERSION
