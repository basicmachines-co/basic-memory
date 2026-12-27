"""Exact substring retrieval using temporary indexes in isolated benchmark databases."""

import json
import os
from random import Random
from statistics import median
from time import perf_counter

import pytest
from sqlalchemy import text

from semantic.test_needle_benchmark import EngineFactory, backend_engine as backend_engine


@pytest.mark.benchmark
@pytest.mark.skipif(os.getenv("BM_NEEDLE") != "1", reason="opt-in search experiment")
@pytest.mark.asyncio
async def test_literal(needle_engine: EngineFactory) -> None:
    engine, _ = needle_engine
    sqlite = engine.dialect.name == "sqlite"
    rng = Random(2429)
    rows = []
    for i in range(10000):
        body = "weekly backup " + " ".join(f"{rng.getrandbits(32):08x}" for _ in range(32))
        if i in (0, 4999, 9999):
            body += " incident-x4f8be2y"
        elif i % 10 == 0:
            # All trigrams exist but the literal does not. Verify against the body.
            body += " 4f8 f8b 8be be2"
        rows.append({"id": i, "body": body})

    patterns = ["4f8be2", "zzzzzz", "weekly", "4f"]
    expected: dict[str, list[int]] = {}
    scan = "SELECT id FROM notes WHERE body LIKE :pattern"
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TEMP TABLE notes(id INTEGER PRIMARY KEY, body TEXT)"))
        await conn.execute(text("INSERT INTO notes VALUES (:id, :body)"), rows)
        if not sqlite:
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            await conn.execute(text("ANALYZE notes"))
        sql = scan
        frequencies: dict[str, int] = {}
        for mode in ("scan", "indexed", "adaptive" if sqlite else "custom"):
            if mode == "custom":
                # A generic prepared plan cannot see that a short pattern has no
                # usable trigram. Scope this diagnostic to the test transaction.
                await conn.execute(text("SET LOCAL plan_cache_mode = force_custom_plan"))
            if mode == "adaptive":
                start = perf_counter()
                await conn.execute(
                    text("CREATE VIRTUAL TABLE temp.freq USING fts5vocab(grams, 'row')")
                )
                frequencies = {
                    term: n for term, n in await conn.execute(text("SELECT term, doc FROM freq"))
                }
                print("VOCAB", len(frequencies), perf_counter() - start)
            if mode == "indexed":
                start = perf_counter()
                if sqlite:
                    await conn.execute(
                        text(
                            "CREATE VIRTUAL TABLE temp.grams USING fts5("
                            "body, content='notes', content_rowid='id', tokenize='trigram', detail=none)"
                        )
                    )
                    await conn.execute(text("INSERT INTO grams(grams) VALUES ('rebuild')"))
                    sql = "SELECT rowid FROM grams WHERE body LIKE :pattern"
                else:
                    await conn.execute(
                        text("CREATE INDEX grams ON notes USING gin(body gin_trgm_ops)")
                    )
                print("BUILD", engine.dialect.name, perf_counter() - start, flush=True)
            for literal in patterns:
                params = {"pattern": f"%{literal}%"}

                # Only a routing hint. A stale frequency changes cost, never eligibility.
                def route(value: str) -> str:
                    if mode == "adaptive":
                        for pos in range(len(value) - 2):
                            if frequencies.get(value[pos : pos + 3], 0) < len(rows) * 0.15:
                                return sql
                        return scan
                    return sql

                statement = text(route(literal))
                plan = "EXPLAIN QUERY PLAN " if sqlite else "EXPLAIN "
                print(
                    "PLAN",
                    mode,
                    literal,
                    (await conn.execute(text(plan + route(literal)), params)).all(),
                )
                timings = []
                for i in range(-1, 20):
                    start = perf_counter()
                    if mode == "adaptive":
                        statement = text(route(literal))
                    ids = (await conn.execute(statement, params)).scalars().all()
                    elapsed = (perf_counter() - start) * 1000
                    assert sorted(ids) == expected.setdefault(literal, sorted(ids))
                    if i >= 0:
                        timings.append(elapsed)
                if not sqlite:
                    plans = await conn.execute(
                        text(
                            "SELECT generic_plans, custom_plans FROM pg_prepared_statements "
                            "WHERE statement LIKE 'SELECT id FROM notes WHERE body LIKE%'"
                        )
                    )
                    print("PREPARED", mode, literal, plans.all())
                print(
                    "LITERAL",
                    json.dumps(
                        dict(
                            backend=engine.dialect.name,
                            mode=mode,
                            literal=literal,
                            matches=len(ids),
                            p50=median(timings),
                            p95=sorted(timings)[18],
                        )
                    ),
                    flush=True,
                )
    assert {0, 4999, 9999} <= set(expected["4f8be2"])
    assert not expected["zzzzzz"]
