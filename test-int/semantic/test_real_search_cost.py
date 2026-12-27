"""Run the search-cost comparison against a copy of a CLI-indexed SQLite project."""

import asyncio
import json
import os
import re
import sqlite3
import struct
from collections import Counter
from contextlib import closing
from pathlib import Path
from statistics import median
from time import perf_counter
from unittest.mock import patch

import pytest
from sqlalchemy import text

from basic_memory.db import DatabaseType, engine_session_factory
from basic_memory.repository import search_reader
from basic_memory.repository.embedding_provider_factory import create_embedding_provider
from basic_memory.repository.search_repository_base import SearchRepositoryBase
from semantic.test_needle_benchmark import EngineFactory
from semantic.conftest import create_search_service, SearchCombo
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.schemas.search import SearchRetrievalMode
from semantic.lookup_mcp import indexed_text, lookup_sql
from semantic.multilingual_benchmark import (
    benchmark_storage_case,
    embedding_benchmark_config,
    embedding_model_case,
)
from semantic.test_search_cost import search
from semantic.world_books import passages

BOOK_QUERIES = {
    "zh": ("寶玉", "黛玉", "王夫人", "賈母", "大觀園", "寶玉 黛玉", "茯苓霜"),
    "ja": ("杉子", "野島", "友情", "大宮", "杉子 野島", "廻り気"),
    "ru": ("Московия", "женщин", "международное", "золотой", "союзов", "женское движение"),
}


def workload(documents: list[str]) -> list[str]:
    """Sample frequent and uncommon terms without exporting document contents."""
    counts: Counter[str] = Counter()
    for body in documents:
        counts.update(set(re.findall(r"\b[a-z]{5,}\b", body.lower())))
    ranked = sorted(counts, key=lambda token: (-counts[token], token))
    frequent = ranked[:6]
    medium = [t for t in ranked if 3 <= counts[t] <= 8][:4]
    rare = [t for t in ranked if counts[t] == 1][:4]
    return frequent + medium + rare + [f"{a} {b}" for a, b in zip(frequent, frequent[1:])]


def test_workload() -> None:
    assert workload(["alpha beta alpha bravo", "alpha bravo"]) == ["alpha", "bravo", "alpha bravo"]
    assert lookup_sql("SELECT * FROM search_index") == "SELECT * FROM search_index"
    preview = "SELECT type, id, substr(content_snippet,1,2) FROM search_index WHERE project_id IN (:scope_0) AND id IN (:id_0)"
    assert lookup_sql(preview).startswith(preview + " AND rowid IN (")
    source = "*** START ***\n" + "書" * 810 + "\n*** END ***"
    assert passages(source) == ["書" * 800, "書" * 10]
    with pytest.raises(ValueError):
        passages("missing markers")


@pytest.mark.real_embedder
@pytest.mark.benchmark
@pytest.mark.skipif("BM_REAL_DB" not in os.environ, reason="requires a prepared local project")
@pytest.mark.asyncio
async def test_project_snapshot(tmp_path: Path) -> None:
    database = Path(os.environ["BM_REAL_DB"]).resolve(strict=True)
    name = os.environ["BM_REAL_PROJECT"]
    snapshot = tmp_path / "frozen.db"
    with (
        closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source,
        closing(sqlite3.connect(snapshot)) as target,
    ):
        source.backup(target)
        (project,) = target.execute("SELECT id FROM project WHERE name = ?", (name,)).fetchone()
        total = target.execute(
            "SELECT count(*) FROM search_index WHERE project_id=?", (project,)
        ).fetchone()[0]
        chunks = target.execute(
            "SELECT count(*) FROM search_vector_chunks WHERE project_id=?", (project,)
        ).fetchone()[0]
        assert chunks > 0
        docs = [
            body
            for (body,) in target.execute(
                "SELECT content_snippet FROM search_index WHERE project_id=? AND type='entity' ORDER BY id",
                (project,),
            )
            if body
        ]
        print("SNAPSHOT", len(docs), total, chunks, flush=True)
    groups = BOOK_QUERIES if name == "world-books" else {"en": tuple(workload(docs))}
    config = embedding_benchmark_config(
        embedding_model_case("multilingual-minilm"), benchmark_storage_case("sqlite")
    )
    async with engine_session_factory(snapshot, DatabaseType.FILESYSTEM, config=config) as (
        engine,
        factory,
    ):
        repo = SQLiteSearchRepository(factory, project_id=project, app_config=config)
        await repo.init_search_index()
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "CREATE TABLE locations(project_id INTEGER, id INTEGER, rid INTEGER, "
                    "PRIMARY KEY(project_id,id,rid)) WITHOUT ROWID"
                )
            )
            await conn.execute(
                text("INSERT INTO locations SELECT project_id,id,rowid FROM search_index")
            )
        references = await measure(repo, groups, sqlite=True)
        # Apply one policy per batch. Never overlap the per-request accounting
        # hook above with concurrent requests.
        await concurrent_reads(repo, references)


async def concurrent_reads(
    repo: SQLiteSearchRepository, references: dict[str, list[SearchIndexRow]]
) -> None:
    prompts = list(references)
    assert len(prompts) >= 4

    async def request(prompt: str) -> float:
        started = perf_counter()
        result = await repo.search(
            prompt, retrieval_mode=SearchRetrievalMode.HYBRID, min_similarity=0.55, limit=10
        )
        latency = perf_counter() - started
        assert result == references[prompt]
        return latency * 1000

    durations: list[list[float]] = [[], []]
    elapsed = [0.0, 0.0]
    for i in range(-1, 20):
        batch = [prompts[(4 * i + j) % len(prompts)] for j in range(4)]
        for mode in (i % 2, 1 - i % 2):
            with patch.object(search_reader, "text", indexed_text if mode else text):
                start = perf_counter()
                times = await asyncio.gather(*(request(prompt) for prompt in batch))
                if i >= 0:
                    elapsed[mode] += perf_counter() - start
                    durations[mode].extend(times)
    print(
        "CONCURRENT",
        json.dumps(
            dict(
                rps=[round(80 / t, 2) for t in elapsed],
                p95=[round(sorted(times)[75], 2) for times in durations],
            )
        ),
        flush=True,
    )


async def measure(
    repo: SearchRepositoryBase, groups: dict[str, tuple[str, ...]], *, sqlite: bool
) -> dict[str, list[SearchIndexRow]]:
    modes = 3 if sqlite else 2
    references: dict[str, list[SearchIndexRow]] = {}
    for language, prompts in groups.items():
        assert prompts
        for number, prompt in enumerate(prompts):
            for offset in (0, 10) if number == 0 else (0,):
                baseline, original = await search(repo, prompt, offset, defer=False, account=True)
                optimized, measured = await search(
                    repo, prompt, offset, defer=True, account=True, lookup=sqlite
                )
                if not offset:
                    references[prompt] = baseline
                assert baseline == optimized
                assert original.rows == measured.rows and original.statements == measured.statements
                durations: list[list[float]] = [[] for _ in range(modes)]
                cpu: list[list[float]] = [[] for _ in range(modes)]
                for i in range(int(os.getenv("BM_REAL_REPS", "3"))):
                    for j in range(modes):
                        mode = (i + j) % modes
                        hits, trial = await search(
                            repo,
                            prompt,
                            offset,
                            defer=mode == modes - 1,
                            account=False,
                            lookup=sqlite and mode != 0,
                        )
                        assert hits == baseline
                        durations[mode].append(trial.ms)
                        cpu[mode].append(trial.cpu_ms)
                print(
                    "REAL",
                    json.dumps(
                        dict(
                            language=language,
                            case=number,
                            offset=offset,
                            hits=len(baseline),
                            candidates=original.candidates,
                            rows=original.rows,
                            calls=original.statements,
                            buffers=[original.buffers, measured.buffers],
                            payload=[original.payload, measured.payload],
                            ms=[round(median(t), 3) for t in durations],
                            cpu=[round(median(t), 3) for t in cpu],
                        )
                    ),
                    flush=True,
                )

    return references


@pytest.mark.real_embedder
@pytest.mark.benchmark
@pytest.mark.skipif(os.getenv("BM_REAL_PG") != "1", reason="requires an indexed project and Docker")
@pytest.mark.asyncio
async def test_postgres_snapshot(postgres_engine_factory: EngineFactory, tmp_path: Path) -> None:
    """Rebuild Postgres search rows in a disposable container, reusing exact chunk vectors."""
    import sqlite_vec

    database = Path(os.environ["BM_REAL_DB"]).resolve(strict=True)
    name = os.environ["BM_REAL_PROJECT"]
    model = embedding_model_case("multilingual-minilm")
    config = embedding_benchmark_config(model, benchmark_storage_case("postgres"))
    provider = create_embedding_provider(config)
    assert provider is not None
    service = await create_search_service(
        postgres_engine_factory,
        SearchCombo("snapshot", config.database_backend, "fastembed", 384),
        tmp_path,
        embedding_provider=provider,
        benchmark_config=config,
    )
    repo = service.repository
    assert isinstance(repo, SearchRepositoryBase)
    with closing(sqlite3.connect(f"{database.as_uri()}?mode=ro", uri=True)) as source:
        source.enable_load_extension(True)
        sqlite_vec.load(source)
        source.enable_load_extension(False)
        source.row_factory = sqlite3.Row
        (project,) = source.execute("SELECT id FROM project WHERE name=?", (name,)).fetchone()
        rows = [
            SearchIndexRow.from_mapping(dict(r))
            for r in source.execute(
                "SELECT * FROM search_index WHERE project_id=? ORDER BY id,type", (project,)
            )
        ]
        expected = source.execute(
            "SELECT count(*) FROM search_vector_chunks WHERE project_id=?", (project,)
        ).fetchone()[0]
        cache: dict[str, bytes] = {}
        for model_id, chunk, vector in source.execute(
            "SELECT c.embedding_model,c.chunk_text,v.embedding FROM search_vector_chunks c "
            "JOIN search_vector_embeddings v ON c.id=v.rowid AND c.project_id=v.project_id "
            "AND c.source_hash=v.source_hash WHERE c.project_id=? AND c.embedding_status='ready'",
            (project,),
        ):
            assert model_id == f"FastEmbedEmbeddingProvider:{model.model_name}:384"
            cache[chunk] = vector
    assert cache
    for r in rows:
        r.project_id = repo.project_id
        # The reader maps null metadata to an empty dictionary. Restore a missing
        # value before binding raw JSON parameters through asyncpg.
        r.metadata = r.metadata or None
    for start in range(0, len(rows), 300):
        await repo.bulk_index_items(rows[start : start + 300])
    entities = [r for r in rows if r.type == "entity"]
    fresh = 0

    async def reuse(texts: list[str]) -> list[list[float]]:
        nonlocal fresh
        missing = [t for t in texts if t not in cache]
        if missing:
            fresh += len(missing)
            for t, values in zip(missing, await embed(missing), strict=True):
                cache[t] = struct.pack("<384f", *values)
        return [list(struct.unpack("<384f", cache[t])) for t in texts]

    embed = provider.embed_documents
    with patch.object(provider, "embed_documents", reuse):
        # A large note can require several bounded embedding batches.
        pending = [r.id for r in entities]
        while pending:
            synced = await repo.sync_entity_vectors_batch(pending)
            assert synced.entities_synced + synced.entities_deferred == len(pending)
            pending = list(synced.deferred_entity_ids)
            assert not pending or synced.embedding_jobs_total > 0
    async with postgres_engine_factory[0].begin() as conn:
        # PostgreSQL upserts rows sharing a non-null permalink and type.
        keyed = {(r.permalink, r.type) for r in rows if r.permalink is not None}
        stored = len(keyed) + sum(r.permalink is None for r in rows)
        assert await conn.scalar(text("SELECT count(*) FROM search_index")) == stored
        await conn.execute(text("ANALYZE search_index"))
        chunks = await conn.scalar(text("SELECT count(*) FROM search_vector_embeddings"))
        assert chunks and chunks == await conn.scalar(
            text("SELECT count(*) FROM search_vector_chunks")
        )
        print("SOURCE", len(rows), expected, flush=True)
    print("REPLAY", len(entities), stored, chunks, fresh, flush=True)
    docs = [r.content_snippet for r in entities if r.content_snippet]
    groups = BOOK_QUERIES if name == "world-books" else {"en": tuple(workload(docs))}
    await measure(repo, groups, sqlite=False)
