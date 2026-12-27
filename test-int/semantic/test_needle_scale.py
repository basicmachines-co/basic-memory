"""Control queries for the selective retry experiment, independent of embedding latency."""

import json
import os
from functools import partial
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

import pytest
from sqlalchemy import text as sql_text
from sqlalchemy.sql.elements import TextClause

from basic_memory.config import DatabaseBackend
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.schemas.search import SearchRetrievalMode
from basic_memory.repository import postgres_search_query, sqlite_search_query
from basic_memory.repository.search_query import PreparedSearchQuery, relaxed_query_words
from basic_memory.repository.search_repository_base import SearchRepositoryBase
from basic_memory.repository.search_trace import SearchTraceCollector
from semantic.conftest import SearchCombo, create_search_service
from semantic.test_needle_benchmark import (
    EngineFactory,
    Frequencies,
    backend_engine as backend_engine,
    row,
)


def test_guarded_selection() -> None:
    counts = Frequencies.build(["common"] * 98 + ["rare rare", "scarce"])
    assert counts.counts["rare"] == 1
    assert counts.select("common rare scarce unknown", "guarded") == ["rare", "scarce", "unknown"]
    assert counts.select("common rare unknown", "guarded") == ["common", "rare", "unknown"]
    for query in ['"common rare" OR scarce', "SPEC 42 test", "common rare", "適者 生存 不存在"]:
        assert counts.select(query, "guarded") == relaxed_query_words(query)


@pytest.mark.benchmark
@pytest.mark.skipif(os.getenv("BM_NEEDLE") != "1", reason="opt-in search experiment")
@pytest.mark.asyncio
async def test_needle_scale(needle_engine: EngineFactory, tmp_path: Path) -> None:
    """Measure one FTS leg with the same strict query and SQL limit for each policy."""
    backend = os.environ["BM_NEEDLE_DB"]
    service = await create_search_service(
        needle_engine, SearchCombo("scale", DatabaseBackend(backend), None, None), tmp_path
    )
    search_repository = service.repository
    assert isinstance(search_repository, SearchRepositoryBase)
    dialect = sqlite_search_query if backend == "sqlite" else postgres_search_query
    bodies = (
        [
            "quartz fulcrum backup restore archive",
            "zinnia unrelated",
            "zephyr unrelated",
            "cobalt backup restore archive",
            "recover photos",
        ]
        + ["backup restore archive checklist recover"] * 2500
        + ["backup restore archive checklist photos"] * 2495
    )
    stats = Frequencies.build(bodies)
    await search_repository.bulk_index_items(
        [
            row(search_repository.project_id, i, f"note-{i}", text)
            for i, text in enumerate(bodies, 1)
        ]
    )
    for case, text, expected in [
        ("strict", "quartz fulcrum backup", 1),
        ("selective", "quartz fulcrum backup missing", 1),
        ("one_rare", "cobalt backup restore missing", 4),
        ("distractors", "zinnia zephyr recover photos missing", 5),
        ("broad", "backup restore archive missing", 1),
    ]:
        query = PreparedSearchQuery(search_text=text)
        reader = await search_repository._reader_for(query)
        policies = ["main", "rare", "guarded"]
        for i in range(-1, 12):
            for j in range(len(policies)):
                policy = policies[(i + j) % len(policies)]
                selector = (
                    relaxed_query_words
                    if policy == "main"
                    else partial(stats.select, policy=policy)
                )
                trace = SearchTraceCollector()
                with patch.object(dialect, "relaxed_query_words", selector):
                    start = perf_counter()
                    hits = await reader.fts.search(
                        reader.scope,
                        query,
                        limit=100,
                        offset=0,
                        allow_relaxed=True,
                        trace=trace,
                        with_text=False,
                    )
                    ms = (perf_counter() - start) * 1000
                assert trace.fts and trace.fts.relaxed_fallback_used == (case != "strict")
                if case in ("strict", "selective"):
                    assert hits[0].id == expected
                if i >= 0:
                    print(
                        "SCALE",
                        json.dumps(
                            dict(
                                backend=backend,
                                case=case,
                                policy=policy,
                                ms=round(ms, 3),
                                rows=len(hits),
                                top=hits[0].id,
                                target_rank=next(
                                    (r for r, hit in enumerate(hits, 1) if hit.id == expected), 0
                                ),
                            )
                        ),
                        flush=True,
                    )

    await measure_permalinks(needle_engine, search_repository)


async def measure_permalinks(engine_factory: EngineFactory, repo: SearchRepositoryBase) -> None:
    """Replay the real permalink query before and after adding a derived index."""
    engine, _ = engine_factory
    sqlite = engine.dialect.name == "sqlite"
    counts: dict[str, int] = {}
    threshold = 0.15 * 5000
    expected: dict[str, list[int | None]] = {}
    if not sqlite:
        async with engine.begin() as conn:
            await conn.execute(sql_text("ANALYZE search_index"))
    for indexed in (False, True):
        if indexed:
            async with engine.begin() as conn:
                if sqlite:
                    await conn.execute(
                        sql_text(
                            "CREATE VIRTUAL TABLE paths USING fts5(permalink, tokenize='trigram', detail=none)"
                        )
                    )
                    await conn.execute(
                        sql_text(
                            "INSERT INTO paths(rowid, permalink) SELECT rowid, permalink FROM search_index"
                        )
                    )
                    await conn.execute(
                        sql_text("CREATE VIRTUAL TABLE terms USING fts5vocab(paths, 'row')")
                    )
                    counts = {
                        k: n for k, n in await conn.execute(sql_text("SELECT term, doc FROM terms"))
                    }
                else:
                    await conn.execute(sql_text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
                    await conn.execute(
                        sql_text(
                            "CREATE INDEX paths ON search_index USING gin(permalink gin_trgm_ops)"
                        )
                    )
        used = False

        def route(statement: str) -> TextClause:
            nonlocal used
            predicate = "search_index.permalink GLOB :permalink"
            # These patterns contain a single literal surrounded by wildcards.
            # Keep the original predicate as a final check on every candidate.
            if (
                indexed
                and predicate in statement
                and any(
                    counts.get(literal[i : i + 3], 0) < threshold for i in range(len(literal) - 2)
                )
            ):
                used = True
                statement = statement.replace(
                    predicate,
                    predicate
                    + (
                        " AND search_index.rowid IN (SELECT rowid FROM paths WHERE permalink GLOB :permalink)"
                    ),
                )
            return sql_text(statement)

        for literal in ("1234", "99999", "note", "42"):
            used = False
            times = []
            with patch.object(sqlite_search_query, "text", route):
                for i in range(-1, 20):
                    start = perf_counter()
                    hits = await repo.search(permalink_match=f"*{literal}*", limit=10)
                    elapsed = (perf_counter() - start) * 1000
                    ids: list[int | None] = [h.id for h in hits]
                    assert ids == expected.setdefault(literal, ids)
                    if i >= 0:
                        times.append(elapsed)
            if sqlite:
                assert used == (indexed and literal in ("1234", "99999"))
            print("PATH", engine.dialect.name, indexed, literal, median(times), sorted(times)[18])
    assert expected["1234"] == [1234] and expected["99999"] == []
    assert len(expected["note"]) == len(expected["42"]) == 10


class BackupVectors:
    """Controlled similarity from MarcoG57's regression in #2433."""

    model_name = "backup-control"
    dimensions = 384

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [
            ([1.0, 0.0] if "backups" in body else [0.0, 1.0]) + [0.0] * (self.dimensions - 2)
            for body in texts
        ]

    async def embed_query(self, text: str) -> list[float]:
        return [0.6, 0.0, 0.8] + [0.0] * (self.dimensions - 3)

    def runtime_log_attrs(self) -> dict[str, object]:
        return {}


@pytest.mark.benchmark
@pytest.mark.skipif(os.getenv("BM_NEEDLE") != "1", reason="opt-in search experiment")
@pytest.mark.asyncio
async def test_backup_control(needle_engine: EngineFactory, tmp_path: Path) -> None:
    """Measure whether the answer beats a single-word distraction in #2429."""
    backend = DatabaseBackend(os.environ["BM_NEEDLE_DB"])
    service = await create_search_service(
        needle_engine,
        SearchCombo("control", backend, "fastembed", BackupVectors.dimensions),
        tmp_path,
        embedding_provider=BackupVectors(),
    )
    repo = service.repository
    assert isinstance(repo, SearchRepositoryBase)
    if backend == DatabaseBackend.SQLITE:
        # The shared fixture replaces the provider after constructing the SQLite
        # index. Bind the stub at construction so both use the same model scope.
        from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository

        repo = SQLiteSearchRepository(
            needle_engine[1],
            project_id=repo.project_id,
            app_config=repo._app_config,
            embedding_provider=BackupVectors(),
        )
        await repo.init_search_index()
    dialect = sqlite_search_query if backend == DatabaseBackend.SQLITE else postgres_search_query
    bodies = ["Weekly backups go to an external drive.", "The laptop bag is in the hall."]
    stats = Frequencies.build(bodies)
    await repo.bulk_index_items(
        [row(repo.project_id, n, f"note-{n}", body) for n, body in enumerate(bodies, 1)]
    )
    assert (await repo.sync_entity_vectors_batch([1, 2])).entities_synced == 2
    coverage = "relaxed_coverage" in SearchIndexRow.__dataclass_fields__
    for policy in ["coverage"] if coverage else ["main", "rare", "guarded"]:
        selector = (
            relaxed_query_words
            if policy in ("main", "coverage")
            else partial(stats.select, policy=policy)
        )
        with patch.object(dialect, "relaxed_query_words", selector):
            hits = await repo.search(
                "How do I keep my photos safe if the laptop breaks",
                retrieval_mode=SearchRetrievalMode.HYBRID,
                min_similarity=0.55,
            )
        order = [hit.id for hit in hits]
        print("BACKUP", backend.value, policy, order)
        assert order == ([1, 2] if coverage else [2, 1])
