"""Database dependency injection for basic-memory.

This module provides database-related dependencies:
- Engine and session maker factories
- Session dependencies for request handling
"""

from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import Depends, Request
from loguru import logger
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
)

from basic_memory import db


async def get_engine_factory(
    request: Request,
) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:  # pragma: no cover
    """Get cached engine and session maker from app state.

    For API requests, returns cached connections from app.state for optimal performance.
    For non-API contexts (CLI), falls back to direct database connection.
    """
    # Try to get cached connections from app state (API context)
    if (
        hasattr(request, "app")
        and hasattr(request.app.state, "engine")
        and hasattr(request.app.state, "session_maker")
    ):
        return request.app.state.engine, request.app.state.session_maker

    # Fallback for non-API contexts (CLI): config comes from the composition
    # root rather than a ConfigManager read here.
    logger.debug("Using fallback database connection for non-API context")
    # Deferred import: only the non-API fallback needs the composition root, and
    # importing it here would pull config, database and read-cache wiring into
    # every deps import.
    from basic_memory.runtime.api_container import resolve_container

    app_config = resolve_container().config
    engine, session_maker = await db.get_or_create_db(app_config.database_path)
    # Deferred import for the same reason as resolve_container above: the
    # services layer is only reached on this borrowed-database fallback.
    from basic_memory.services.initialization import reconcile_projects_with_config_once

    # No server lifespan ran initialize_app() for this process, so seed
    # config.json's projects into the database here (#1334).
    # Trigger: this process borrows the database (a harness lifecycle hook).
    # Why: seeding writes project rows, deletes/renames them, and rewrites
    # config.json, all from a runtime that may not own the schema; the server or
    # the next `bm` command seeds it instead (#2276).
    # Outcome: a borrowed database keeps its project rows untouched, and a project
    # the database has never seen stays unresolved for this hook run.
    if not db.borrowing_database():
        await reconcile_projects_with_config_once(app_config)
    return engine, session_maker


EngineFactoryDep = Annotated[
    tuple[AsyncEngine, async_sessionmaker[AsyncSession]], Depends(get_engine_factory)
]


async def get_session_maker(engine_factory: EngineFactoryDep) -> async_sessionmaker[AsyncSession]:
    """Get session maker."""
    _, session_maker = engine_factory
    return session_maker


SessionMakerDep = Annotated[
    async_sessionmaker[AsyncSession],
    Depends(get_session_maker),
]


async def get_session(session_maker: SessionMakerDep) -> AsyncGenerator[AsyncSession, None]:
    """Yield a request-scoped SQLAlchemy session."""
    async with db.scoped_session(session_maker) as session:
        yield session


SessionDep = Annotated[AsyncSession, Depends(get_session)]
