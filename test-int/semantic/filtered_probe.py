"""Run sequential filtered searches against a disposable synthetic schema on search_bench."""

import asyncio
import json
import ssl
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest.mock import patch

from sqlalchemy import event, text
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.sql.elements import TextClause

from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.repository import pgvector_index
from basic_memory.repository.fastembed_rerank_provider import FastEmbedRerankProvider
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_query import PreparedSearchQuery
from basic_memory.repository.search_reader import SemanticSearch
from basic_memory.repository.semantic_vector_index import VectorAdmission
from basic_memory.schemas.search import SearchRetrievalMode
from semantic.filtered_fixture import SCHEMA, TABLES, database, provider, seed


def plan_summary(data: dict[str, Any]) -> dict[str, Any]:
    root = data["Plan"]
    nodes = [root]
    scans = []
    while nodes:
        node = nodes.pop()
        nodes.extend(node.get("Plans", []))
        if node.get("Relation Name") or node.get("Rows Removed by Join Filter", 0) > 100:
            scans.append(
                (
                    node["Node Type"],
                    node.get("Relation Name", ""),
                    node["Actual Loops"],
                    node["Actual Rows"],
                    node.get("Rows Removed by Join Filter", 0),
                )
            )
    return dict(
        ms=data["Execution Time"],
        jit=data.get("JIT", {}).get("Timing", {}).get("Total", 0),
        hits=root["Shared Hit Blocks"],
        reads=root["Shared Read Blocks"],
        temp=root["Temp Written Blocks"],
        scans=scans,
    )


async def run(
    repo: PostgresSearchRepository,
    query: str,
    mode: SearchRetrievalMode,
    policy: str,
    explain: bool,
    *,
    miracl: bool = False,
) -> tuple[list[SearchIndexRow], dict[str, float]]:
    original = AsyncSession.execute
    admission = SemanticSearch._vector_admission
    collapse = pgvector_index.collapse_to_rows_sql
    times: dict[str, float] = {}

    async def choose(self: SemanticSearch, query: PreparedSearchQuery) -> VectorAdmission | None:
        value = await admission(self, query)
        if policy == "baseline" and value:
            return replace(value, keyed_predicate=None)
        return value

    def rank(candidate_ctes: str, *, single_chunk: bool = False) -> str:
        return collapse(candidate_ctes, single_chunk=single_chunk and policy != "baseline")

    async def measure(
        session: AsyncSession, statement: TextClause, params: dict[str, Any] | None = None
    ) -> Result[tuple[object, ...]]:
        sql = statement.text if isinstance(statement, TextClause) else ""
        kind = (
            "admission"
            if "LIMIT :exact_cap" in sql
            else "vector"
            if "WITH candidates AS MATERIALIZED" in sql
            else ""
        )
        if kind and explain:
            data = (
                await original(
                    session, text("EXPLAIN (ANALYZE,BUFFERS,FORMAT JSON) " + sql), params
                )
            ).scalar_one()[0]
            print("PLAN", policy, kind, json.dumps(plan_summary(data)), flush=True)
        start = perf_counter()
        result = await original(session, statement, params)
        if kind:
            times[kind] = times.get(kind, 0) + round((perf_counter() - start) * 1000, 2)
        return result

    # Patches are process-wide. Use only in this single-client benchmark.
    cap = 100000 if policy == "reference" else pgvector_index.EXACT_ADMISSION_CHUNK_LIMIT
    with (
        patch.object(AsyncSession, "execute", measure),
        patch.object(SemanticSearch, "_vector_admission", choose),
        patch.object(pgvector_index, "collapse_to_rows_sql", rank),
        patch.object(pgvector_index, "EXACT_ADMISSION_CHUNK_LIMIT", cap),
    ):
        start = perf_counter()
        hits = await repo.search(
            query,
            retrieval_mode=mode,
            limit=21,
            exclude_projector_owned=not miracl,
            after_date=datetime(2025, 1, 1, tzinfo=UTC) if miracl else None,
            min_similarity=0 if miracl else None,
        )
        times["total"] = round((perf_counter() - start) * 1000, 2)
    return hits, times


async def benchmark(rounds: int = 20) -> None:
    engine = create_async_engine(
        database().set(drivername="postgresql+asyncpg"),
        connect_args={
            "ssl": ssl.create_default_context(),
        },
    )

    @event.listens_for(engine.sync_engine, "connect")
    def select_fixture(connection: Any, record: Any) -> None:
        connection.run_async(
            lambda c: c.execute(f"SET search_path TO {SCHEMA},public; SET statement_timeout='60s'")
        )

    model = provider()
    ranker = FastEmbedRerankProvider(
        cache_dir=str(Path.home() / ".basic-memory/fastembed_cache"), threads=1
    )
    await model.embed_query("warmup")
    await ranker.rerank("warmup", ["warmup"])
    # CREATE SCHEMA fails on collision. Only clean up once our seed transaction commits.
    await seed()
    try:
        for count, project, rerank in [
            (230, 1, False),
            (52000, 2, False),
            (52000, 2, True),
            (50000, 2, False),
        ]:
            async with engine.begin() as connection:
                assert await connection.scalar(text("SELECT current_schema()")) == SCHEMA
                if count == 50000:
                    # Each generated note removes 40 chunks from eligibility.
                    await connection.exec_driver_sql("""UPDATE filtered_23485.entity
                        SET entity_metadata='{"generated":{"by":"Basic Memory Wiki Projector"},
                            "bm":{"profile":"wiki/1"}}'::jsonb,
                            file_path='folder-'||id||'/index.md' WHERE id>1480""")
            repo = PostgresSearchRepository(
                async_sessionmaker(engine, expire_on_commit=False),
                project,
                app_config=BasicMemoryConfig(database_backend=DatabaseBackend.POSTGRES),
                embedding_provider=model,
                rerank_provider=ranker if rerank else None,
            )
            for i in range(-1, rounds):
                for mode in (SearchRetrievalMode.VECTOR, SearchRetrievalMode.HYBRID):
                    query = f"habitat{i % 30} report"
                    policies = ["rerank"] if rerank else ["baseline", "candidate"]
                    expected = None
                    for policy in policies[:: 1 if i % 2 == 0 else -1]:
                        hits, times = await run(
                            repo,
                            query,
                            mode,
                            policy,
                            i == -1 and mode == SearchRetrievalMode.VECTOR,
                        )
                        assert hits and all(h.project_id == project for h in hits)
                        if expected is not None:
                            assert hits == expected, (count, i, mode, policy)
                        expected = hits
                        print(
                            "RESULT",
                            count,
                            mode.value,
                            policy,
                            i,
                            len(hits),
                            json.dumps(times),
                            flush=True,
                        )
                    if count == 52000 and not rerank and mode == SearchRetrievalMode.VECTOR:
                        reference, _ = await run(repo, query, mode, "reference", False)
                        assert expected is not None and len(reference) == 21
                        print(
                            "OVERLAP", i, len({h.id for h in expected} & {h.id for h in reference})
                        )
    finally:
        try:
            async with engine.begin() as connection:
                for table in (*TABLES, "entity", "project"):
                    await connection.exec_driver_sql(f"DROP TABLE {SCHEMA}.{table}")
                await connection.exec_driver_sql(f"DROP SCHEMA {SCHEMA}")
        finally:
            await engine.dispose()


async def multilingual(root: Path) -> None:
    """Alternate the plan order on the public corpus with a broad date filter."""
    from semantic.miracl_run import repository, topics

    engine, repo, _ = repository(root)
    try:
        for i, topic in enumerate(topics(root, 2)):
            results: dict[str, list[str | None]] = {}
            policies = ["baseline", "candidate", "reference"]
            for policy in policies[:: 1 if i % 2 == 0 else -1]:
                hits, times = await run(
                    repo, topic.question, SearchRetrievalMode.VECTOR, policy, False, miracl=True
                )
                keys = [h.permalink for h in hits]
                results[policy] = keys
                print(
                    "REAL",
                    topic.key,
                    policy,
                    len(keys),
                    len(set(keys) & set(topic.positives)),
                    json.dumps(times),
                    flush=True,
                )
            print("OVERLAP", topic.key, len(set(results["candidate"]) & set(results["reference"])))
            assert results["baseline"] == results["candidate"], topic.key
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(benchmark())
