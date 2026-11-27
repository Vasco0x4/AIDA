"""
Test setup: a real Postgres (the models use ARRAY columns), wiped before and
after the run, and helpers to create users, assessments and API keys.

    docker run -d --rm --name aida-test-pg -p 127.0.0.1:55432:5432 \
        -e POSTGRES_USER=aida -e POSTGRES_PASSWORD=aida -e POSTGRES_DB=aida_test \
        postgres:16-alpine
    AIDA_TEST_DATABASE_URL=postgresql://aida:aida@127.0.0.1:55432/aida_test \
        python -m pytest backend/tests

The database name must contain "test": every table in it is dropped.
"""
import os
import sys
from pathlib import Path
from urllib.parse import urlparse

import pytest

TEST_DATABASE_URL = os.environ.get(
    "AIDA_TEST_DATABASE_URL", "postgresql://aida:aida@127.0.0.1:5432/aida_test"
)
if "test" not in (urlparse(TEST_DATABASE_URL).path or ""):
    raise RuntimeError(
        f"Refusing to run the tests against {TEST_DATABASE_URL!r}: they drop every "
        "table. Point AIDA_TEST_DATABASE_URL at a database whose name contains 'test'."
    )

# Before any backend import: config.py / auth.py read these at import time.
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ.setdefault("SECRET_KEY", "tests-only-secret-key-0123456789abcdef")
os.environ["LOG_FILE_ENABLED"] = "false"
os.environ["LOG_CONSOLE_ENABLED"] = "false"
# The MCP service would otherwise look for pentest containers with `docker ps`.
os.environ["AIDA_DEPLOYMENT_MODE"] = "localhost"
os.environ.pop("AIDA_TOKEN", None)

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from sqlalchemy import text  # noqa: E402

import models  # noqa: E402,F401  (registers every table)
from auth import generate_api_key, hash_password  # noqa: E402
from database import Base, SessionLocal, engine  # noqa: E402
from models.api_key import ApiKey  # noqa: E402
from models.assessment import Assessment  # noqa: E402
from models.platform_settings import PlatformSettings  # noqa: E402
from models.user import User  # noqa: E402


# Fake provider key used by the LLM gateway tests.
PROVIDER_KEY = "sk-test-provider-key-0123456789abcdef"


@pytest.fixture(scope="session", autouse=True)
def _schema():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    yield
    Base.metadata.drop_all(engine)


@pytest.fixture(autouse=True)
def _clean_tables(_schema):
    yield
    from sqlalchemy.exc import OperationalError

    names = ", ".join(t.name for t in reversed(Base.metadata.sorted_tables))
    for attempt in range(5):
        try:
            with engine.begin() as conn:
                # No RESTART IDENTITY: the HTTP MCP app caches client contexts by
                # API key id, and ids are never reused in a real database either.
                conn.execute(text(f"TRUNCATE {names} CASCADE"))
            return
        except OperationalError:
            # A served backend (agentd tests) may still be finishing a query:
            # TRUNCATE then loses a deadlock. Try again.
            if attempt == 4:
                raise
            import time
            time.sleep(0.3)


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


class Factory:
    """Create rows the tests need, committed so the app's own sessions see them."""

    def __init__(self, session):
        self.db = session
        self._n = 0

    def _next(self) -> int:
        self._n += 1
        return self._n

    def user(self, username=None, active=True, role="user") -> User:
        user = User(
            username=username or f"user{self._next()}",
            hashed_password=hash_password("password123"),
            is_active=active,
            role=role,
        )
        self.db.add(user)
        self.db.commit()
        return user

    def assessment(self, name=None) -> Assessment:
        assessment = Assessment(name=name or f"assessment-{self._next()}", status="active")
        self.db.add(assessment)
        self.db.commit()
        return assessment

    def api_key(self, owner: User, scope="mcp", assessment: Assessment = None,
                revoked=False) -> str:
        """Create a key and return its plaintext."""
        from datetime import datetime, timezone

        full, prefix, hashed = generate_api_key()
        self.db.add(ApiKey(
            name=f"key{self._next()}",
            key_prefix=prefix,
            key_hash=hashed,
            owner_user_id=owner.id,
            scope=scope,
            assessment_id=assessment.id if assessment else None,
            revoked_at=datetime.now(timezone.utc) if revoked else None,
        ))
        self.db.commit()
        return full

    def setting(self, key: str, value: str) -> None:
        row = self.db.query(PlatformSettings).filter(PlatformSettings.key == key).first()
        if row:
            row.value = value
        else:
            self.db.add(PlatformSettings(key=key, value=value))
        self.db.commit()

    def llm_provider(self, kind="anthropic", key=PROVIDER_KEY, agent_model="claude-haiku-5-5",
                     retest_model="claude-sonnet-5-5", active=True, **fields):
        """Save a provider profile (and make it the active one)."""
        from models.llm import LlmProvider, LlmSettings
        from services.llm.crypto import encrypt_secret
        from services.llm.providers import PRESETS

        preset = PRESETS[kind]
        row = LlmProvider(
            kind=kind, base_url=fields.pop("base_url", preset.base_url or "https://llm.example.test"),
            auth_type=fields.pop("auth_type", preset.auth_type),
            api_key_encrypted=encrypt_secret(key) if key else None,
            agent_model=agent_model, retest_model=retest_model,
            manual_prices=fields.pop("manual_prices", {}), **fields,
        )
        self.db.add(row)
        if active:
            settings = self.db.get(LlmSettings, 1)
            if settings is None:
                settings = LlmSettings(id=1, default_budget_usd=10, default_budget_tokens=20_000_000)
                self.db.add(settings)
            settings.active_provider = kind
        self.db.commit()
        return row

    def gateway_token(self, assessment, revoked=False, expires_at=None) -> str:
        """Mint a container token and return its plaintext."""
        from datetime import datetime, timezone
        from models.llm import LlmGatewayToken
        from services.llm.policy import mint_token

        full, prefix, hashed = mint_token()
        self.db.add(LlmGatewayToken(
            assessment_id=assessment.id, name=f"agent{self._next()}", token_prefix=prefix,
            token_hash=hashed, expires_at=expires_at,
            revoked_at=datetime.now(timezone.utc) if revoked else None,
        ))
        self.db.commit()
        return full


@pytest.fixture
def make(db) -> Factory:
    return Factory(db)


# --- LLM gateway ---------------------------------------------------------------


class FakeProvider:
    """Stands in for Anthropic/OpenRouter/DeepInfra: records requests, replays responses."""

    def __init__(self):
        self.requests = []
        self.routes = {}

    def on(self, path, response):
        """response: httpx.Response, or a callable(request) -> httpx.Response."""
        self.routes[path] = response

    def handler(self, request):
        import httpx

        self.requests.append(request)
        response = self.routes.get(request.url.path)
        if response is None:
            return httpx.Response(404, json={"type": "error", "error": {
                "type": "not_found_error", "message": "Not found"}})
        return response(request) if callable(response) else response


@pytest.fixture(autouse=True)
def _offline_prices():
    """No test fetches OpenRouter's real price list."""
    from services.llm import pricing

    pricing.openrouter_prices.set_for_tests({})


@pytest.fixture
def fake_provider():
    import httpx
    from services.llm import http as llm_http

    provider = FakeProvider()
    llm_http.set_upstream_transport(httpx.MockTransport(provider.handler))
    yield provider
    llm_http.set_upstream_transport(None)


# --- aida-agentd ------------------------------------------------------------------


@pytest.fixture(scope="session")
def agentd_server(_schema):
    """The backend served by a real uvicorn: WebSockets, timers and the hub
    live in its own event loop (see agentd_support.py)."""
    from agentd_support import BackendServer

    server = BackendServer().start()
    yield server
    server.stop()


@pytest.fixture
def backend(agentd_server):
    """agentd_server with a fake container provider and a clean agentd state."""
    from agentd_support import FakeContainers
    from services.agentd import auth as agent_auth
    from services.agentd import containers
    from services.agentd.approvals import approvals
    from services.agentd.hub import hub

    fake = FakeContainers()
    containers.set_agent_containers(fake)
    agentd_server.containers = fake
    yield agentd_server
    agentd_server.call(approvals.shutdown())
    agentd_server.call(hub.close_all())
    # Let the server finish the disconnections (they read the database).
    import time
    time.sleep(0.3)
    hub.live.clear()
    agent_auth.clear_cache()
    containers.set_agent_containers(containers.DockerAgentContainers())
