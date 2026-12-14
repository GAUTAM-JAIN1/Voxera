"""
Async SQLAlchemy engine for Neon PostgreSQL.

- Normalizes postgres:// and postgresql:// to postgresql+asyncpg://
- Strips libpq-only query params (sslmode, channel_binding) that asyncpg rejects
- Enables TLS for any non-localhost host via connect_args={"ssl": True}
"""
from __future__ import annotations

import logging
from typing import AsyncGenerator, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from backend.config import settings

logger = logging.getLogger("voxera.database")

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}
_STRIPPED_QUERY_PARAMS = {"sslmode", "channel_binding"}


class Base(DeclarativeBase):
    pass


def normalize_database_url(raw_url: str) -> Tuple[str, bool]:
    """Returns (asyncpg_url, is_local_host)."""
    url = (raw_url or "").strip().strip("\"'")
    if not url:
        raise ValueError("DATABASE_URL is empty")

    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]

    if url.startswith("sqlite"):
        return url, True

    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k.lower() not in _STRIPPED_QUERY_PARAMS]
    clean = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
    host = (parts.hostname or "").lower()
    return clean, host in _LOCAL_HOSTS


def _build_engine():
    url, is_local = normalize_database_url(settings.DATABASE_URL)
    if url.startswith("sqlite"):
        return create_async_engine(
            url,
            echo=False,
            connect_args={"check_same_thread": False},
        )
    host = (urlsplit(url).hostname or "").lower()

    connect_args = {"timeout": 5.0, "command_timeout": 8.0}
    if not is_local:
        connect_args["ssl"] = True
    # Neon's PgBouncer pooler (-pooler hosts) does not support asyncpg prepared statements.
    if "-pooler" in host:
        connect_args["statement_cache_size"] = 0

    return create_async_engine(
        url,
        echo=False,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        pool_recycle=300,  # Neon scale-to-zero drops idle connections
        connect_args=connect_args,
    )


engine = _build_engine()
async_session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI dependency. Routes call `await db.commit()` themselves; errors roll back."""
    async with async_session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


#  Phase 1A idempotent migration: adds new `agents` columns to an already-deployed
#  Neon database with zero data loss. New tables themselves are handled by
#  Base.metadata.create_all (they don't exist yet anywhere, so there's nothing to migrate).
_AGENTS_NEW_COLUMNS: list[tuple[str, str, str]] = [
    # (column_name, postgres_ddl_type, sqlite_ddl_type)
    ("active_version", "INTEGER NOT NULL DEFAULT 1", "INTEGER NOT NULL DEFAULT 1"),
    ("telegram_owner_chat_id", "VARCHAR(64)", "VARCHAR(64)"),
    ("webhook_url", "VARCHAR(512)", "VARCHAR(512)"),
    ("webhook_secret", "VARCHAR(128)", "VARCHAR(128)"),
    ("business_type", "VARCHAR(32) NOT NULL DEFAULT 'general'", "VARCHAR(32) NOT NULL DEFAULT 'general'"),
    ("persona_config", "JSONB DEFAULT '{}'::jsonb", "TEXT DEFAULT '{}'"),
]


def _run_agents_migration_sync(sync_conn) -> None:
    """Runs inside conn.run_sync(...): sync_conn is a plain sqlalchemy.engine.Connection."""
    dialect = sync_conn.dialect.name
    inspector = __import__("sqlalchemy").inspect(sync_conn)
    if "agents" not in inspector.get_table_names():
        return  # fresh DB: create_all already created the table with every column
    existing = {col["name"] for col in inspector.get_columns("agents")}

    for name, pg_type, sqlite_type in _AGENTS_NEW_COLUMNS:
        if name in existing:
            continue
        ddl_type = pg_type if dialect == "postgresql" else sqlite_type
        if dialect == "postgresql":
            stmt = f'ALTER TABLE agents ADD COLUMN IF NOT EXISTS {name} {ddl_type}'
        else:
            # SQLite has no "ADD COLUMN IF NOT EXISTS"; the existence check above covers it.
            stmt = f"ALTER TABLE agents ADD COLUMN {name} {ddl_type}"
        logger.info("Phase 1A migration: adding agents.%s", name)
        sync_conn.exec_driver_sql(stmt)


async def run_startup_migrations() -> None:
    """Idempotent, safe to run on every boot. Call this AFTER init_db()'s create_all."""
    async with engine.begin() as conn:
        await conn.run_sync(_run_agents_migration_sync)
    logger.info("Phase 1A startup migrations ensured.")


async def init_db() -> None:
    """Create tables if missing (call from FastAPI lifespan)."""
    from backend import models  # noqa: F401  (register models on Base.metadata)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await run_startup_migrations()
    logger.info("Database tables ensured.")


async def close_db() -> None:
    await engine.dispose()
