"""
Database connection and session management
"""
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
from config import settings
from utils.logger import get_logger

logger = get_logger(__name__)

# Sync engine (legacy compatibility)
engine = create_engine(
    settings.DATABASE_URL,
    pool_pre_ping=True,
    echo=False
)

# Async engine for improved performance
async_database_url = settings.DATABASE_URL.replace("postgresql://", "postgresql+asyncpg://")
async_engine = create_async_engine(
    async_database_url,
    pool_pre_ping=True,
    echo=False
)

# Session factories
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
AsyncSessionLocal = async_sessionmaker(
    async_engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False
)

# Base class for models
Base = declarative_base()


def get_db():
    """
    Dependency for FastAPI routes to get database session (sync)
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


async def get_async_db():
    """
    Dependency for FastAPI routes to get async database session
    """
    async with AsyncSessionLocal() as session:
        yield session


def init_db():
    """
    Initialize database via Alembic migrations, then ensure any new
    models not yet covered by migrations are created via create_all().
    """
    # A database that can't be reached (missing, wrong password...) is the
    # error to show: Alembic would only hide it behind its own warning.
    from sqlalchemy.exc import OperationalError
    try:
        with engine.connect():
            pass
    except OperationalError as exc:
        logger.error("Cannot connect to the database", database=engine.url.database,
                     error=str(getattr(exc, "orig", exc)).strip())
        raise

    try:
        from alembic.config import Config
        from alembic import command
        import os

        # Locate alembic.ini relative to this file
        backend_dir = os.path.dirname(os.path.abspath(__file__))
        alembic_ini = os.path.join(backend_dir, "alembic.ini")

        if os.path.exists(alembic_ini):
            alembic_cfg = Config(alembic_ini)
            alembic_cfg.set_main_option("script_location", os.path.join(backend_dir, "alembic"))
            alembic_cfg.set_main_option("sqlalchemy.url", str(settings.DATABASE_URL))
            command.upgrade(alembic_cfg, "head")
    except Exception as e:
        # Non-fatal: create_all() below still provisions the schema, but a real
        # migration/permission error should be visible rather than swallowed.
        logger.warning("Alembic upgrade failed; falling back to create_all", error=str(e))

    # Always run create_all to pick up new models not yet in migrations.
    # create_all is safe: it only creates tables that don't already exist.
    Base.metadata.create_all(bind=engine)

    # create_all does NOT add new columns to pre-existing tables. Ensure simple
    # column additions exist via idempotent ADD COLUMN IF NOT EXISTS (no migration
    # files needed, matching project convention).
    _ensure_columns()


def _ensure_columns():
    """Idempotently add simple new columns to existing tables (Postgres)."""
    from sqlalchemy import text

    statements = [
        # ASVS methodology fields on assessments
        "ALTER TABLE assessments ADD COLUMN IF NOT EXISTS methodology VARCHAR(50) DEFAULT 'standard'",
        "ALTER TABLE assessments ADD COLUMN IF NOT EXISTS asvs_level INTEGER",
        "ALTER TABLE assessments ADD COLUMN IF NOT EXISTS asvs_version VARCHAR(20)",
        # Binds an MCP API key to one assessment (agent keys from `aida run`)
        "ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS assessment_id INTEGER"
        " REFERENCES assessments(id) ON DELETE CASCADE",
        # Workers a session's lead may run at once (Settings > AI)
        "ALTER TABLE llm_settings ADD COLUMN IF NOT EXISTS max_workers INTEGER NOT NULL DEFAULT 3",
        # The worker (sub-agent) that ran a command
        "ALTER TABLE command_history ADD COLUMN IF NOT EXISTS agent_id VARCHAR(64)",
        # The agent model's context window, set in Settings > AI (NULL: detected)
        "ALTER TABLE llm_providers ADD COLUMN IF NOT EXISTS context_window INTEGER",
        # No budget any more: the old NOT NULL columns, when they exist, must
        # not refuse a new settings row (the columns are kept, unused).
        "DO $$ BEGIN ALTER TABLE llm_settings ALTER COLUMN default_budget_usd DROP NOT NULL;"
        " ALTER TABLE llm_settings ALTER COLUMN default_budget_tokens DROP NOT NULL;"
        " EXCEPTION WHEN undefined_column THEN NULL; END $$",
        # Several sessions per assessment: a title, a kind, the session it
        # copies, and when it was archived
        "ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS title VARCHAR(200)",
        "ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS kind VARCHAR(20) NOT NULL DEFAULT 'pentest'",
        "ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS forked_from VARCHAR(64)",
        "ALTER TABLE agent_sessions ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ",
    ]
    try:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))
    except Exception as e:
        # Non-fatal: a fresh DB already has these via create_all.
        logger.warning("_ensure_columns failed (non-fatal)", error=str(e))
