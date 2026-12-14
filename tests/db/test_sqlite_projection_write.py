"""SQLite publishers must agree on which rows already exist."""

from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from basic_memory import db


@pytest.mark.asyncio
async def test_sqlite_publishers_cannot_both_read_a_missing_row(tmp_path: Path) -> None:
    # A zero busy timeout makes contention observable without a race or a sleep.
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'projection.db'}", connect_args={"timeout": 0}
    )
    sessions = async_sessionmaker(engine)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE facts (id INTEGER)"))
        count = text("SELECT count(*) FROM facts")
        async with sessions.begin() as first:
            await db.begin_sqlite_projection_write(first)
            assert await first.scalar(count) == 0
            with pytest.raises(OperationalError, match="database is locked"):
                async with sessions.begin() as second:
                    await db.begin_sqlite_projection_write(second)
            await first.execute(text("INSERT INTO facts VALUES (1)"))
            # A caller can publish multiple projections within one transaction.
            await db.begin_sqlite_projection_write(first)

        async with sessions.begin() as retry:
            await db.begin_sqlite_projection_write(retry)
            assert await retry.scalar(count) == 1
    finally:
        await engine.dispose()
