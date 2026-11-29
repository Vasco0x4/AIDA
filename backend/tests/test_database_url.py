"""
config.DATABASE_URL with POSTGRES_HOST a Unix socket directory (Postgres has
no TCP port in docker-compose.yml): both drivers must get the directory.
"""
import pytest
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy import create_engine

from config import Settings


def url_for(monkeypatch, **env):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    for key in ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return Settings(_env_file=None).DATABASE_URL


def test_socket_directory(monkeypatch):
    url = url_for(monkeypatch, POSTGRES_HOST="/var/run/postgresql", POSTGRES_PASSWORD="Abc123xyz")
    assert url == "postgresql://aida:Abc123xyz@/aida_assessments?host=/var/run/postgresql"
    parsed = make_url(url)
    assert parsed.host is None and parsed.query == {"host": "/var/run/postgresql"}

    sync_args = create_engine(url).dialect.create_connect_args(parsed)[1]
    assert sync_args["host"] == "/var/run/postgresql" and sync_args["dbname"] == "aida_assessments"

    async_url = url.replace("postgresql://", "postgresql+asyncpg://")   # as database.py
    engine = create_async_engine(async_url)
    async_args = engine.dialect.create_connect_args(engine.url)[1]
    assert async_args["host"] == "/var/run/postgresql"
    assert async_args["database"] == "aida_assessments" and async_args["password"] == "Abc123xyz"


def test_socket_directory_with_another_port(monkeypatch):
    url = url_for(monkeypatch, POSTGRES_HOST="/run/pg", POSTGRES_PORT="5433")
    assert url.endswith("/aida_assessments?host=/run/pg&port=5433")


@pytest.mark.parametrize("host", ["postgres", "localhost", "127.0.0.1"])
def test_tcp_hosts_are_unchanged(monkeypatch, host):
    assert url_for(monkeypatch, POSTGRES_HOST=host) == f"postgresql://aida:aida@{host}:5432/aida_assessments"
