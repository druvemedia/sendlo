"""Async SQLAlchemy 2.0 database engine/session management.

Each service instantiates a single `Database` object at startup (in
`app/db/session.py`) pointed at its own `DATABASE_URL`, and depends on
`get_db` (bound via `functools.partial` or a small wrapper) inside its
FastAPI routes for a scoped `AsyncSession`.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from sendlo_shared.logging import get_logger

logger = get_logger("sendlo.database")


class Database:
    """Owns the async engine and session factory for a service."""

    def __init__(
        self,
        database_url: str,
        *,
        echo: bool = False,
        pool_size: int = 10,
        max_overflow: int = 20,
    ) -> None:
        self.engine: AsyncEngine = create_async_engine(
            database_url,
            echo=echo,
            pool_size=pool_size,
            max_overflow=max_overflow,
            pool_pre_ping=True,
            # Bound values are customer data (messages, phone numbers, tokens). Not configurable on purpose.
            hide_parameters=True,
        )
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            bind=self.engine,
            expire_on_commit=False,
            autoflush=False,
        )

    async def get_session(self) -> AsyncGenerator[AsyncSession, None]:
        """FastAPI dependency yielding a transactional `AsyncSession`.

        Commits on success, rolls back on any exception, always closes.
        """
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    @asynccontextmanager
    async def session_scope(self) -> AsyncGenerator[AsyncSession, None]:
        """Context manager for use outside of FastAPI's DI (workers, scripts)."""
        async with self.session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    async def dispose(self) -> None:
        """Dispose the engine's connection pool. Call on service shutdown."""
        await self.engine.dispose()

    async def check_connection(self) -> bool:
        """Used by /health endpoints to verify DB connectivity."""
        from sqlalchemy import text

        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception as exc:
            # Deliberately not `str(exc)`/the DSN — a DB driver's exception
            # message can embed connection parameters. The exception's own
            # class name is enough to tell "can't reach it" apart from
            # "reached it but auth/timeout failed" without that risk.
            logger.warning("database.check_connection_failed", extra={"error_type": type(exc).__name__})
            return False
