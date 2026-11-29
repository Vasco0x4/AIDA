"""
GET /api/system/host-helper: the host helper's token (tools/helper.py), for
signed-in users only. The containers reach the helper through
host.docker.internal: an agent's MCP key or gateway token must not get it.
"""
import asyncio

import httpx
import pytest
from fastapi import Depends, FastAPI

from api import system as system_api
from auth import create_access_token, get_current_user
from config import settings

TOKEN = "h" * 64


def _app() -> FastAPI:
    app = FastAPI()
    # As in main.py: the system router is for signed-in users.
    app.include_router(system_api.router, prefix="/api", dependencies=[Depends(get_current_user)])
    return app


def get(headers):
    async def run():
        transport = httpx.ASGITransport(app=_app(), client=("192.168.171.3", 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://aida-backend:8000") as c:
            return await c.get("/api/system/host-helper", headers=headers)
    return asyncio.run(run())


@pytest.fixture(autouse=True)
def helper_token(monkeypatch):
    monkeypatch.setattr(settings, "AIDA_HELPER_TOKEN", TOKEN)


def test_a_signed_in_user_gets_it(make):
    user = make.user()
    r = get({"authorization": f"Bearer {create_access_token(user.id, user.username)}"})
    assert r.status_code == 200 and r.json() == {"token": TOKEN}
    assert r.headers["cache-control"] == "no-store"


def test_an_agent_gets_nothing(make):
    user = make.user(role="admin")
    agent_key = make.api_key(user, scope="agent", assessment=make.assessment())
    gateway = make.gateway_token(make.assessment())
    for headers in ({}, {"authorization": f"Bearer {agent_key}"},
                    {"authorization": f"Bearer {gateway}"}, {"x-api-key": gateway}):
        r = get(headers)
        assert r.status_code == 401 and TOKEN not in r.text


def test_without_a_token_it_says_so(make, monkeypatch):
    monkeypatch.setattr(settings, "AIDA_HELPER_TOKEN", None)
    user = make.user()
    r = get({"authorization": f"Bearer {create_access_token(user.id, user.username)}"})
    assert r.status_code == 503 and "aida start" in r.json()["detail"]
