"""
aida-runner tests: request validation, the frozen container template and the
HTTP API, against a fake Docker Engine (no daemon needed).

    python -m pytest runner/tests
"""
import sys
from pathlib import Path

import pytest

RUNNER_DIR = Path(__file__).resolve().parents[1]
for path in (RUNNER_DIR, Path(__file__).resolve().parent):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from aida_runner import Runner  # noqa: E402
from fake_docker import FakeDocker, agent_key, make_config  # noqa: E402


@pytest.fixture
def docker():
    fake = FakeDocker()
    fake.add_image()
    fake.add_backend()
    return fake


@pytest.fixture
def cfg():
    return make_config()


@pytest.fixture
def runner(cfg, docker):
    return Runner(cfg, docker)


@pytest.fixture
def ensure_request():
    def build(assessment_id=7, **fields):
        body = {"assessment_id": assessment_id, "assessment_name": "Acme Corp",
                "workspace": "/workspace/Acme_Corp", "agent_key": agent_key()}
        body.update(fields)
        return body
    return build
