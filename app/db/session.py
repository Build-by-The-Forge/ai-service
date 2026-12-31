import asyncio
import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.safe_log import describe
from app.db.base import Base

DATABASE_URL = settings.DATABASE_URL

engine = None
AsyncSessionLocal = None


def _build_engine():
    global engine, AsyncSessionLocal
    if engine is None:
        engine = create_async_engine(
            DATABASE_URL,
            echo=False,
            pool_size=10,
            max_overflow=20,
            pool_pre_ping=True,
            # A failed statement's message would otherwise carry its values,
            # and a retrieval query's values are the student's question.
            hide_parameters=True,
        )
        AsyncSessionLocal = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
        )
    return engine


def get_async_session_local():
    _build_engine()
    return AsyncSessionLocal


def get_engine():
    """Return the active SQLAlchemy async engine, building it if necessary."""
    return _build_engine()


async def initialize_database() -> None:
    """Create every table in Base.metadata on an isolated test database.

    Test-only: real schema comes from Alembic. Base.metadata holds only the
    AI-owned tables. The test database user is a superuser, so it also
    enables pgvector, which provisioning does in deployment.
    """
    eng = _build_engine()
    # Retry loop: database containers can be starting when tests begin.
    max_attempts = 10
    delay = 1.0
    for attempt in range(1, max_attempts + 1):
        try:
            async with eng.begin() as conn:
                await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                await conn.run_sync(Base.metadata.create_all)
            break
        except Exception as exc:
            # Type and place only (#52): a connection error can carry the URL.
            logging.debug("initialize_database attempt %d failed: %s", attempt, describe(exc))
            if attempt == max_attempts:
                raise
            await asyncio.sleep(delay)
            delay = min(5.0, delay * 2)

    # Keep the engine alive for the application lifespan so request-scoped
    # sessions can reuse the same pool instead of rebuilding it on each init.
    # Disposal happens explicitly during shutdown/reset.


async def verify_connection() -> None:
    eng = _build_engine()
    async with eng.begin() as conn:
        await conn.execute(text("SELECT 1"))


async def reset_engine() -> None:
    global engine, AsyncSessionLocal
    if engine is not None:
        try:
            await engine.dispose()
        except Exception as exc:
            logging.warning("Failed to dispose SQLAlchemy engine cleanly: %s", describe(exc))
    engine = None
    AsyncSessionLocal = None
