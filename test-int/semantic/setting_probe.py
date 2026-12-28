"""Isolate network overhead of the three transaction-local settings for filtered HNSW."""

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.elements import TextClause

from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.schemas.search import SearchRetrievalMode
from semantic.article_probe import group_articles
from semantic.filtered_probe import run
from semantic.miracl_run import repository, topics


async def benchmark(root: Path) -> None:
    engine, _, model = repository(root)
    execute = AsyncSession.execute
    settings = [
        "SELECT set_config('hnsw.ef_search', :ef_search, true)",
        "SELECT set_config('hnsw.iterative_scan', 'relaxed_order', true)",
        "SELECT set_config('enable_sort', 'off', true)",
    ]
    combined = text("SELECT " + ", ".join(s.removeprefix("SELECT ") for s in settings))
    observed: list[str] = []

    async def split(
        session: AsyncSession, statement: TextClause, params: dict[str, Any] | None = None
    ) -> Result[tuple[object, ...]]:
        if isinstance(statement, TextClause) and statement.text == combined.text:
            observed.append(statement.text)
            first = await execute(session, text(settings[0]), params)
            for setting in settings[1:]:
                await execute(session, text(setting))
            return first
        return await execute(session, statement, params)

    try:
        async with engine.connect() as connection:
            await group_articles(connection)
            repo = PostgresSearchRepository(
                async_sessionmaker(connection, expire_on_commit=False),
                1,
                app_config=BasicMemoryConfig(database_backend=DatabaseBackend.POSTGRES),
                embedding_provider=model,
            )
            cases = topics(root, 4)
            for i, topic in enumerate([cases[-1], *cases], start=-1):
                expected = None
                for combine in [i % 2 == 1, i % 2 == 0]:
                    observed.clear()
                    with patch.object(AsyncSession, "execute", execute if combine else split):
                        hits, times = await run(
                            repo,
                            topic.question,
                            SearchRetrievalMode.VECTOR,
                            "candidate",
                            False,
                            miracl=True,
                        )
                    if not combine:
                        assert observed == [combined.text], observed
                    if expected is not None:
                        assert hits == expected
                    expected = hits
                    print("PAIR", i, topic.key, int(combine), json.dumps(times), flush=True)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(benchmark(Path(os.environ["BM_MIRACL"])))
