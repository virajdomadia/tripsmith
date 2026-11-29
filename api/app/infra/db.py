"""Database engine + session dependency (05 §3: infra owns the vendor; services get sessions).

Engines are created lazily per database URL — the app must import and serve `/health` with no
`DATABASE_URL` at all (CI, tests, the meta endpoint) — and disposed by the lifespan. The
dependency reads the URL from the app's own `Settings` (`app.state.settings`), never from the
process env behind the app's back, so a test app with no URL stays offline even when the
developer's `.env.local` has one.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

from fastapi import Request
from sqlalchemy import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings

_engines: dict[str, AsyncEngine] = {}


class DatabaseNotConfigured(RuntimeError):
    pass


def constraint_name(exc: IntegrityError) -> str:
    """The violated constraint's name (asyncpg sets `constraint_name`), else the driver's
    message — callers match on a substring, so either carries the name they look for."""
    return str(getattr(exc.orig, "constraint_name", "") or exc.orig or "")


SUPABASE_TRANSACTION_POOLER_PORT = 6543


def connect_args(url: str) -> dict[str, Any]:
    """Supabase's transaction pooler (Supavisor, port 6543) hands each transaction to any server
    connection, so a statement prepared on one is unknown on the next: asyncpg's and
    SQLAlchemy's statement caches go off, and each statement gets a unique name. Any other
    port (the session pooler that migrations use, local Postgres) keeps the caches."""
    if make_url(url).port != SUPABASE_TRANSACTION_POOLER_PORT:
        return {}
    return {
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
        "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__",
    }


def make_engine(url: str) -> AsyncEngine:
    """One place for engine options. The pooler closes idle connections, so `pool_pre_ping`
    re-validates before use. The pool is sized for a burst on one instance (a web build
    prerendering every page at once queued behind 2 + 3); the pooler multiplexes these onto
    few server connections. `hide_parameters`: an error's text reaches function logs (and, on
    MCP, a tool result), and an enquiry's bound values are its name, phone and email."""
    return create_async_engine(
        url,
        pool_pre_ping=True,
        pool_size=5,
        max_overflow=5,
        hide_parameters=True,
        connect_args=connect_args(url),
    )


def get_engine(settings: Settings) -> AsyncEngine:
    url = settings.database_url.get_secret_value().strip() if settings.database_url else ""
    if not url:  # unset, or set to "" (an empty env var is not a database)
        raise DatabaseNotConfigured("DATABASE_URL is not set")
    engine = _engines.get(url)
    if engine is None:
        engine = _engines[url] = make_engine(url)
    return engine


def session_factory(settings: Settings) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(get_engine(settings), expire_on_commit=False)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, rolled back unless the service committed."""
    settings: Settings = request.app.state.settings
    async with session_factory(settings)() as session:
        yield session


async def dispose_engine() -> None:
    for engine in list(_engines.values()):
        await engine.dispose()
    _engines.clear()
