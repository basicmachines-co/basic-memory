"""Compare hosted hybrid reads with deferred metadata on a settled MIRACL snapshot."""

import asyncio
import json
import os
import random
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from math import log2
from pathlib import Path
from time import perf_counter
from typing import Any
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession, AsyncConnection
from sqlalchemy.sql.elements import TextClause

from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.repository.search_index_row import SearchIndexRow, snippet_length_columns
from basic_memory.schemas.search import SearchRetrievalMode
from semantic.miracl_load import repository
from semantic.miracl_passages import LANGUAGES
from semantic.test_search_cost import projection


@dataclass(frozen=True)
class Topic:
    key: str
    question: str
    positives: list[str]


def topics(root: Path, count: int) -> list[Topic]:
    rng = random.Random(2433)
    by_language = []
    for lang in LANGUAGES:
        entries = json.loads((root / f"{lang}.json").read_text())
        by_language.append(
            rng.sample([Topic(f"{lang}-{k}", q, pos) for k, (q, pos) in entries.items()], count)
        )
    return [q for group in zip(*by_language, strict=True) for q in group]


def quality(keys: list[str], positives: list[str]) -> dict[str, float]:
    ranks = [i for i, key in enumerate(keys, 1) if key in positives]
    ideal = sum(1 / log2(i + 1) for i in range(1, min(10, len(positives)) + 1))
    return dict(
        recall=len(ranks) / len(positives),
        mrr=1 / ranks[0] if ranks else 0.0,
        ndcg=sum(1 / log2(i + 1) for i in ranks) / ideal,
    )


@dataclass
class Trial:
    mode: int
    account: bool
    metadata: dict[tuple[str, int], dict[str, Any]] = field(default_factory=dict)
    vector_ids: list[int] = field(default_factory=list)
    payload: int = 0
    candidates: int = 0
    calls: int = 0


# Each request can use several sessions. Carry its own preview metadata into
# the final result even when the vector and lexical readers run concurrently.
active = ContextVar[Trial]("active")
original = AsyncSession.execute


def candidate_projection(sql: str, mode: int) -> str:
    """In mode 2 also fetch titles and paths only for hits in the final page."""
    if mode == 0:
        return sql
    deferred = projection(sql)
    if mode == 1:
        return deferred
    if sql.startswith("SELECT type, id, substr("):
        return deferred.replace("id, metadata,", "id, metadata, title, permalink, file_path,", 1)
    # Only change the SELECT list. Keep score expressions and tie breaks intact.
    qualified = "search_index.project_id," in sql
    if qualified:
        for name in ("title", "permalink", "file_path"):
            expr = f"search_index.{name},"
            assert expr in deferred
            deferred = deferred.replace(expr, f"NULL AS {name},", 1)
    else:
        fields = "project_id, id, title, permalink, file_path, type,"
        assert fields in deferred
        deferred = deferred.replace(
            fields, "project_id, id, NULL AS title, NULL AS permalink, NULL AS file_path, type,", 1
        )
    return deferred


async def execute(
    session: AsyncSession, statement: TextClause, params: dict[str, Any] | None = None
) -> Result[tuple[object, ...]]:
    trial = active.get()
    sql = statement.text if isinstance(statement, TextClause) else ""
    candidate = snippet_length_columns("search_index") in sql
    preview = sql.startswith("SELECT type, id, substr(")
    vector = sql.startswith("WITH candidates AS MATERIALIZED")
    # Modes 3 and 4 isolate index selection. Reuse the transaction-local setting
    # statement so differences in round trips cannot explain a speedup.
    if trial.mode in (3, 4):
        if "set_config('hnsw.iterative_scan'" in sql:
            statement = text(sql + ", set_config('enable_sort','off',true)")
        if trial.mode == 4 and params:
            if "set_config('hnsw.ef_search'" in sql:
                params = {**params, "ef_search": "200"}
            if vector:
                assert params["chunk_scan"] == 1000
                params = {**params, "chunk_scan": 200}
    if trial.mode in (1, 2) and (candidate or preview):
        statement = text(candidate_projection(sql, trial.mode))
    result = await original(session, statement, params)
    trial.calls += 1
    if (trial.account and sql.lstrip().upper().startswith(("WITH", "SELECT"))) or (
        trial.mode in (1, 2) and preview
    ):
        frozen = result.freeze()
        for row in frozen().mappings():
            if trial.account:
                if vector:
                    trial.vector_ids.append(row["source_row_id"])
                trial.candidates += int(candidate)
                trial.payload += sum(len(str(v).encode()) for v in row.values() if v is not None)
            if trial.mode in (1, 2) and preview:
                value = row["metadata"]
                fields: dict[str, Any] = {
                    "metadata": (value if isinstance(value, dict) else json.loads(value or "{}"))
                }
                if trial.mode == 2:
                    fields.update({k: row[k] for k in ("title", "permalink", "file_path")})
                trial.metadata[row["type"], row["id"]] = fields
        return frozen()
    return result


async def request(
    repo: PostgresSearchRepository, topic: Topic, mode: int, account: bool, threshold: float = 0.55
) -> tuple[list[SearchIndexRow], dict[str, Any]]:
    token = active.set(Trial(mode, account))
    try:
        trial = active.get()
        start = perf_counter()
        hits = await repo.search(
            topic.question,
            retrieval_mode=SearchRetrievalMode.HYBRID,
            min_similarity=threshold,
            limit=10,
        )
        if mode in (1, 2):
            hits = [replace(h, **trial.metadata[h.type, h.id]) for h in hits]
        elapsed = 1000 * (perf_counter() - start)
        scores = quality([h.permalink for h in hits if h.permalink], topic.positives)
        return hits, dict(
            key=topic.key,
            ms=round(elapsed, 2),
            hits=len(hits),
            calls=trial.calls,
            bytes=trial.payload,
            candidates=trial.candidates,
            vectors=trial.vector_ids,
            ids=[h.id for h in hits],
            **scores,
        )
    finally:
        active.reset(token)


async def stats(conn: AsyncConnection) -> dict[str, float]:
    # Dedicated database only. Difference counters without resetting server statistics.
    row = (
        (
            await conn.execute(
                text("""
        SELECT sum(calls) calls,sum(total_exec_time) db_ms,sum(shared_blks_hit) hits,
               sum(shared_blks_read) reads,sum(temp_blks_written) temp_writes,sum(rows) rows
        FROM pg_stat_statements
        WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())
        AND userid=(SELECT oid FROM pg_roles WHERE rolname=current_user)
        AND (ltrim(query) ILIKE 'SELECT%' OR ltrim(query) ILIKE 'WITH%')
        AND query ILIKE '%search_%' AND query NOT ILIKE '%pg_stat_statements%'
        """)
            )
        )
        .mappings()
        .one()
    )
    return {k: float(v or 0) for k, v in row.items()}


async def inspect_scan(repo: PostgresSearchRepository, topic: Topic) -> None:
    """Explain the actual vector statement outside all timed trials."""

    async def explain(
        session: AsyncSession, statement: TextClause, params: dict[str, Any] | None = None
    ) -> Result[tuple[object, ...]]:
        if statement.text.startswith("WITH candidates AS MATERIALIZED"):
            for setting in ("on", "off"):
                await original(
                    session, text("SELECT set_config('enable_sort',:flag,true)"), {"flag": setting}
                )
                sql = text("EXPLAIN (ANALYZE,BUFFERS,TIMING OFF,FORMAT JSON) " + statement.text)
                plan = (await original(session, sql, params)).scalar_one()[0]
                root = plan["Plan"]
                nodes = [root]
                scans = []
                while nodes:
                    node = nodes.pop()
                    nodes.extend(node.get("Plans", []))
                    if node.get("Relation Name") == "search_vector_embeddings":
                        scans.append(node["Node Type"])
                print(
                    "PLAN",
                    setting,
                    plan["Execution Time"],
                    root["Shared Hit Blocks"],
                    root["Shared Read Blocks"],
                    scans,
                    flush=True,
                )
        return await original(session, statement, params)

    with patch.object(AsyncSession, "execute", explain):
        await request(repo, topic, 0, False)


async def run(
    root: Path, per_language: int, width: int, rounds: int, threshold: float = 0.55
) -> None:
    engine, repo, _ = repository(root)
    cases = topics(root, per_language)
    assert len(cases) % width == 0
    try:
        await repo.init_search_index()
        await inspect_scan(repo, topics(root, 1)[0])
        async with engine.connect() as conn:
            size = await conn.scalar(text("select count(*) from search_index"))
            assert size and size == await conn.scalar(
                text("select count(*) from search_index_fts_chunks")
            )
            print("COUNT", size, flush=True)
            with patch.object(AsyncSession, "execute", execute):
                for mode in range(5):
                    await asyncio.gather(
                        *(request(repo, t, mode, False, threshold) for t in cases[:width])
                    )
                for rep in range(rounds + 1):
                    # Keep byte accounting outside the timed repetitions.
                    for i in range(0, len(cases), width):
                        batch = cases[i : i + width]
                        first = (rep + i // width) % 5
                        before = await stats(conn)
                        results = {}
                        for step in range(5):
                            mode = (first + step) % 5
                            started = perf_counter()
                            pairs = await asyncio.gather(
                                *(request(repo, t, mode, rep == 0, threshold) for t in batch)
                            )
                            elapsed = perf_counter() - started
                            after = await stats(conn)
                            delta = {k: round(after[k] - before[k], 3) for k in after}
                            before = after
                            results[mode] = [hits for hits, _ in pairs]
                            print(
                                "BATCH",
                                json.dumps(
                                    dict(
                                        rep=rep,
                                        batch=i,
                                        mode=mode,
                                        width=width,
                                        threshold=threshold,
                                        wall=elapsed,
                                        server=delta,
                                        cases=[v for _, v in pairs],
                                    )
                                ),
                                flush=True,
                            )
                        for t, left, right, narrow in zip(
                            batch, results[0], results[1], results[2], strict=True
                        ):
                            assert left == right == narrow, t.key
                        print(
                            "MATCH",
                            rep,
                            i,
                            *[
                                sum(a == b for a, b in zip(results[0], results[m], strict=True))
                                for m in (3, 4)
                            ],
                            flush=True,
                        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--topics", type=int, default=8)
    parser.add_argument("--width", type=int, default=8)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--threshold", type=float, default=0.55)
    args = parser.parse_args()
    asyncio.run(
        run(Path(os.environ["BM_MIRACL"]), args.topics, args.width, args.rounds, args.threshold)
    )
