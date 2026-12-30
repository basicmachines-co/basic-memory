"""A cancelled tool call must not leak its database connection or write lock."""

import asyncio
import sqlite3
from pathlib import Path

import anyio
import pytest
from fastapi import FastAPI
from httpx import Timeout
from sqlalchemy import text
from sqlalchemy.pool import AsyncAdaptedQueuePool

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.mcp.async_client import _build_asgi_client

SLOW_QUERY = """
WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 200000)
SELECT count(*) FROM c
"""


@pytest.mark.asyncio
async def test_cancelled_requests_release_connections_and_write_lock(tmp_path: Path) -> None:
    db_path = tmp_path / "memory.db"
    engine, session_maker = db._create_engine_and_session(
        db_path, db.DatabaseType.FILESYSTEM, BasicMemoryConfig()
    )
    async with db.scoped_session(session_maker) as session:
        await session.execute(text("CREATE TABLE t (x)"))

    app = FastAPI()

    @app.post("/write")
    async def write() -> None:
        async with db.scoped_session(session_maker) as session:
            await session.execute(text("INSERT INTO t VALUES (1)"))
            await session.execute(text(SLOW_QUERY))

    cancelled = 0

    async def cancelled_call(client, delay: float) -> None:
        nonlocal cancelled
        with anyio.move_on_after(delay) as scope:
            await client.post("/write")
        cancelled += scope.cancel_called

    try:
        async with _build_asgi_client(app, Timeout(30)) as client:
            for _ in range(5):
                await asyncio.gather(*(cancelled_call(client, 0.001 + 0.002 * i) for i in range(4)))
        assert cancelled, "no request was cancelled, so the test proves nothing"
        assert isinstance(engine.pool, AsyncAdaptedQueuePool)
        assert engine.pool.checkedout() == 0
        with sqlite3.connect(db_path, timeout=0.5) as other_writer:
            other_writer.execute("INSERT INTO t VALUES (2)")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cancelled_caller_starts_no_further_request() -> None:
    """A tool that resolves a note and then deletes it must stop after the lookup."""
    app = FastAPI()
    calls: list[str] = []

    @app.get("/resolve")
    async def resolve() -> None:
        await asyncio.sleep(0.05)
        calls.append("resolve")

    @app.delete("/note")
    async def delete() -> None:
        calls.append("delete")

    async with _build_asgi_client(app, Timeout(30)) as client:
        with anyio.move_on_after(0.01) as scope:
            await client.get("/resolve")
            await client.delete("/note")

    assert scope.cancelled_caught
    assert calls == ["resolve"]
