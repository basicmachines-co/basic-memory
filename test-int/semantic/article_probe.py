"""Measure filtered retrieval after grouping public MIRACL passages by article."""

import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

from sqlalchemy.ext.asyncio import AsyncConnection, async_sessionmaker

from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.repository import pgvector_index
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.schemas.search import SearchRetrievalMode
from semantic.filtered_probe import run
from semantic.miracl_run import Topic, repository, topics


async def group_articles(connection: AsyncConnection) -> None:
    # Preserve the public HNSW graph and all source hashes. Only the reader's
    # session sees the replacement manifest and one search row per article.
    await connection.exec_driver_sql("""
        CREATE TEMP TABLE article_map AS
        SELECT id, split_part(permalink,'#',1) AS article,
               min(id) OVER (PARTITION BY split_part(permalink,'#',1)) AS parent,
               row_number() OVER (PARTITION BY split_part(permalink,'#',1)
                   ORDER BY split_part(permalink,'#',2)::int)-1 AS position
        FROM public.search_index WHERE project_id=1
    """)
    await connection.exec_driver_sql("""
        CREATE TEMP TABLE search_index AS
        SELECT s.* FROM public.search_index s JOIN article_map m USING(id)
        WHERE m.id=m.parent
    """)
    await connection.exec_driver_sql("""
        UPDATE pg_temp.search_index SET permalink=split_part(permalink,'#',1)
    """)
    await connection.exec_driver_sql("""
        CREATE UNIQUE INDEX ON pg_temp.search_index(project_id,type,id)
    """)
    await connection.exec_driver_sql("""
        CREATE TEMP TABLE search_vector_chunks AS
        SELECT c.id,m.parent AS entity_id,c.project_id,
               'entity:'||m.parent||':'||m.position AS chunk_key,c.chunk_text,c.source_hash,
               c.source_type,m.parent AS source_row_id,m.position::int AS chunk_index,
               c.entity_fingerprint,c.embedding_model,c.vector_index,c.embedding_status,c.updated_at
        FROM public.search_vector_chunks c JOIN article_map m USING(id)
        WHERE c.project_id=1
    """)
    for keys in ("id", "project_id,source_type,source_row_id", "project_id,entity_id,chunk_key"):
        await connection.exec_driver_sql(f"CREATE INDEX ON pg_temp.search_vector_chunks({keys})")
    await connection.exec_driver_sql("ANALYZE pg_temp.search_vector_chunks")
    await connection.exec_driver_sql("ANALYZE pg_temp.search_index")
    stats = (
        await connection.exec_driver_sql("""
        SELECT count(*),sum(n),max(n),count(*) FILTER(WHERE n>=40)
        FROM (SELECT parent,count(*) n FROM article_map GROUP BY parent) groups
    """)
    ).one()
    print("ARTICLES", *stats, flush=True)
    # A diagnostic exact retry is bounded by this snapshot size.
    assert stats[1] == 100000
    await connection.commit()


async def long_articles(connection: AsyncConnection, count: int) -> list[Topic]:
    # A lead passage is a known source lookup. Keep this separate from judged
    # questions, which need not share wording with the relevant article.
    rows = await connection.exec_driver_sql(
        """
        WITH sizes AS (
            SELECT article,count(*) n FROM article_map GROUP BY article
        ), largest AS (
            SELECT article,row_number() OVER (
                PARTITION BY left(article,2) ORDER BY n DESC,article
            ) AS rank FROM sizes WHERE n>=40
        )
        SELECT article,left(c.chunk_text,300)
        FROM largest JOIN article_map USING(article)
        JOIN pg_temp.search_vector_chunks c USING(id)
        WHERE position=0 AND rank <= $1 ORDER BY rank,article
    """,
        (count,),
    )
    cases = [Topic(article, query, [article]) for article, query in rows]
    assert len(cases) == 5 * count
    await connection.commit()
    return cases


async def benchmark(root: Path, per_language: int = 4, *, long: bool = False) -> None:
    engine, _, model = repository(root)
    try:
        async with engine.connect() as connection:
            await group_articles(connection)
            repo = PostgresSearchRepository(
                async_sessionmaker(connection, expire_on_commit=False),
                1,
                app_config=BasicMemoryConfig(database_backend=DatabaseBackend.POSTGRES),
                embedding_provider=model,
            )
            cases = (
                await long_articles(connection, per_language)
                if long
                else topics(root, per_language)
            )
            for i, topic in enumerate([cases[-1], *cases], start=-1):
                results: dict[int, list[str | None]] = {}
                times: dict[int, float] = {}
                windows = [2100, 500, 200, 0]
                # Rotate the reference and smaller scans through all cache positions.
                offset = i % len(windows)
                for width in windows[offset:] + windows[:offset]:
                    policy = "candidate" if width else "reference"
                    with patch.object(pgvector_index, "HNSW_MAX_CHUNK_SCAN", width or 50000):
                        hits, timing = await run(
                            repo,
                            topic.question,
                            SearchRetrievalMode.VECTOR,
                            policy,
                            i == -1,
                            miracl=True,
                        )
                    results[width] = [h.permalink for h in hits]
                    assert len(set(results[width])) == len(hits)
                    times[width] = timing["total"]
                    print("TIME", i, topic.key, width, json.dumps(timing), flush=True)
                assert len(results[0]) == 21
                positives = {key.split("#")[0] for key in topic.positives}
                for width, keys in results.items():
                    chosen = keys
                    elapsed = times[width]
                    if len(keys) < 21:
                        # A single exact retry is safe to measure on this fixed snapshot.
                        again, extra = await run(
                            repo,
                            topic.question,
                            SearchRetrievalMode.VECTOR,
                            "reference",
                            False,
                            miracl=True,
                        )
                        chosen = [h.permalink for h in again]
                        assert chosen == results[0]
                        elapsed += extra["total"]
                    print(
                        "QUALITY",
                        i,
                        topic.key,
                        width,
                        len(keys),
                        len(set(keys) & set(results[0])),
                        len(set(positives) & set(keys)),
                        len(set(chosen) & set(results[0])),
                        round(elapsed),
                        flush=True,
                    )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(benchmark(Path(os.environ["BM_MIRACL"])))
