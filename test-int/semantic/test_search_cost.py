"""Opt-in paired search cost measurements on isolated SQLite and Postgres databases."""

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from time import perf_counter, process_time
from unittest.mock import patch

import pytest
from sqlalchemy import text
from sqlalchemy.engine import Result
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import TextClause

from basic_memory.repository.embedding_provider_factory import create_embedding_provider
from basic_memory.repository.search_index_row import SearchIndexRow, snippet_length_columns
from basic_memory.repository.search_repository_base import SearchRepositoryBase
from basic_memory.schemas.search import SearchRetrievalMode
from semantic.conftest import SearchCombo, create_search_service
from semantic.multilingual_benchmark import (
    benchmark_storage_case,
    embedding_benchmark_config,
    embedding_model_case,
)
from semantic.multilingual_corpus import (
    MULTILINGUAL_CORPUS,
    MultilingualDocument,
    MultilingualQuery,
    RetrievalCaseKind,
)
from semantic.test_needle_benchmark import EngineFactory, backend_engine as backend_engine, row

EXTRA = (
    (
        "zh-Hant",
        "遺失交通卡",
        "悠遊卡遺失後可透過客服辦理掛失，並申請退還餘額。",
        "悠遊卡遺失後如何申請退還餘額？",
    ),
    (
        "hi",
        "पुस्तकालय की सदस्यता",
        "पुस्तकालय का कार्ड नवीनीकृत करने के लिए पहचान पत्र लाएँ।",
        "पुस्तकालय का कार्ड कैसे नवीनीकृत करें?",
    ),
)
DOCUMENTS = (
    *MULTILINGUAL_CORPUS.documents,
    *(MultilingualDocument(title, f"extra/{lang}", lang, body) for lang, title, body, _ in EXTRA),
)
QUESTIONS = (
    *MULTILINGUAL_CORPUS.queries,
    *(
        MultilingualQuery(lang, query, lang, RetrievalCaseKind.SAME_LANGUAGE, (f"extra/{lang}",))
        for lang, _, _, query in EXTRA
    ),
)


@dataclass
class Cost:
    statements: int = 0
    rows: int = 0
    payload: int = 0
    candidates: int = 0
    ms: float = 0.0
    cpu_ms: float = 0.0
    buffers: int = 0


def projection(sql: str) -> str:
    """Restrict edits to the two ranking projections and existing preview SELECT."""
    if snippet_length_columns("search_index") in sql:
        sql = sql.replace(
            snippet_length_columns("search_index"),
            "NULL AS content_snippet, NULL AS content_snippet_length",
            1,
        )
        if "search_index.metadata," in sql:
            return sql.replace("search_index.metadata,", "NULL AS metadata,", 1)
        assert "file_path, type, metadata," in sql
        return sql.replace("file_path, type, metadata,", "file_path, type, NULL AS metadata,", 1)
    if sql.startswith("SELECT type, id, substr("):
        return sql.replace("SELECT type, id,", "SELECT type, id, metadata,", 1)
    return sql


async def search(
    repo: SearchRepositoryBase,
    prompt: str,
    offset: int,
    *,
    defer: bool,
    account: bool,
    lookup: bool = False,
) -> tuple[list[SearchIndexRow], Cost]:
    # The harness is single-project and runs one request at a time. Measure decoded
    # result values in a separate untimed pass so encoding never affects latency.
    original = AsyncSession.execute
    cost = Cost()
    metadata: dict[tuple[str, int], dict[str, object]] = {}

    async def execute(
        session: AsyncSession,
        statement: TextClause,
        params: dict[str, object] | None = None,
    ) -> Result[tuple[object, ...]]:
        sql = statement.text if isinstance(statement, TextClause) else ""
        candidate = snippet_length_columns("search_index") in sql
        preview = sql.startswith("SELECT type, id, substr(")
        if defer and (candidate or preview):
            statement = text(projection(sql))
        if lookup and (preview or candidate) and "AND id IN (" in sql:
            # FTS5 indexes its internal rowid. The application id is an UNINDEXED
            # column. Keep both predicates so membership stays project-scoped.
            _, separator, predicate = statement.text.partition("WHERE ")
            assert separator and predicate.startswith("project_id IN")
            statement = text(
                statement.text + " AND rowid IN (SELECT rid FROM locations WHERE " + predicate + ")"
            )
        result = await original(session, statement, params)
        if account and (candidate or preview) and session.get_bind().dialect.name == "postgresql":
            # Replay only the projections under study, outside timed trials.
            explain = text("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON, TIMING OFF) " + statement.text)
            plan = (await original(session, explain, params)).scalar_one()[0]["Plan"]
            cost.buffers += plan["Shared Hit Blocks"] + plan["Shared Read Blocks"]
        if (account and sql.lstrip().upper().startswith(("SELECT", "WITH"))) or (defer and preview):
            frozen = result.freeze()
            cost.statements += 1
            for record in frozen().mappings():
                if account:
                    cost.rows += 1
                    cost.candidates += int(candidate)
                    cost.payload += sum(
                        len(str(v).encode()) for v in record.values() if v is not None
                    )
                if defer and preview:
                    value = record["metadata"]
                    metadata[record["type"], record["id"]] = (
                        value if isinstance(value, dict) else json.loads(value or "{}")
                    )
            return frozen()
        return result

    with patch.object(AsyncSession, "execute", execute):
        cpu_start = process_time()
        start = perf_counter()
        hits = await repo.search(
            prompt,
            retrieval_mode=SearchRetrievalMode.HYBRID,
            min_similarity=0.55,
            limit=10,
            offset=offset,
        )
        if defer:
            hits = [replace(h, metadata=metadata[h.type, h.id]) for h in hits]
        cost.ms = (perf_counter() - start) * 1000
        cost.cpu_ms = (process_time() - cpu_start) * 1000
    return hits, cost


def test_cost_corpus() -> None:
    keys = {d.permalink for d in DOCUMENTS}
    assert len(keys) == len(DOCUMENTS)
    assert {"zh", "zh-Hant", "hi", "ko", "ja", "th", "ru", "ar", "es", "mixed"} <= {
        q.language for q in QUESTIONS
    }
    assert all(set(q.relevant_permalinks) <= keys for q in QUESTIONS)
    assert projection("SELECT metadata FROM search_index") == "SELECT metadata FROM search_index"


@pytest.mark.real_embedder
@pytest.mark.benchmark
@pytest.mark.skipif(os.getenv("BM_COST") != "1", reason="opt-in service cost experiment")
@pytest.mark.asyncio
async def test_search_cost(needle_engine: EngineFactory, tmp_path: Path) -> None:
    db = os.environ["BM_NEEDLE_DB"]
    config = embedding_benchmark_config(
        embedding_model_case("multilingual-minilm"), benchmark_storage_case(db)
    )
    provider = create_embedding_provider(config)
    assert provider is not None
    service = await create_search_service(
        needle_engine,
        SearchCombo("cost", config.database_backend, "fastembed", 384),
        tmp_path,
        embedding_provider=provider,
        benchmark_config=config,
    )
    repo = service.repository
    assert isinstance(repo, SearchRepositoryBase)
    notes = [
        replace(
            row(repo.project_id, i, d.permalink, d.content),
            title=d.title,
            metadata={"language": d.language, "labels": [d.title]},
        )
        for i, d in enumerate(DOCUMENTS, 1)
    ]
    await repo.bulk_index_items(notes)
    assert (await repo.sync_entity_vectors_batch([n.id for n in notes])).entities_synced == len(
        notes
    )
    print("READY", db, len(notes), flush=True)

    async def rebuild_locations(size: int) -> None:
        if db != "sqlite":
            return
        async with needle_engine[0].begin() as conn:
            await conn.execute(text("DROP TABLE IF EXISTS locations"))
            start = perf_counter()
            await conn.execute(
                text(
                    "CREATE TABLE locations(project_id INTEGER, id INTEGER, rid INTEGER, "
                    "PRIMARY KEY (project_id,id,rid)) WITHOUT ROWID"
                )
            )
            await conn.execute(
                text("INSERT INTO locations SELECT project_id,id,rowid FROM search_index")
            )
            print("BUILD", size, perf_counter() - start, flush=True)
            for suffix in (
                "",
                " AND rowid IN (SELECT rid FROM locations WHERE project_id IN (1) AND id IN (1,2))",
            ):
                plan = await conn.execute(
                    text(
                        "EXPLAIN QUERY PLAN SELECT type,id,metadata FROM search_index "
                        "WHERE project_id IN (1) AND id IN (1,2)" + suffix
                    )
                )
                print("PLAN", size, plan.all(), flush=True)

    await rebuild_locations(len(notes))

    async def compare(
        name: str, query: str, offset: int, reps: int, relevant: tuple[str, ...] = (), size: int = 0
    ) -> None:
        reference, baseline = await search(repo, query, offset, defer=False, account=True)
        result, slim = await search(repo, query, offset, defer=True, account=True)
        assert result == reference, name
        assert slim.statements == baseline.statements and slim.rows == baseline.rows
        assert slim.payload <= baseline.payload
        modes = 4 if db == "sqlite" else 2
        if modes == 4:
            indexed, cost = await search(repo, query, offset, defer=True, account=True, lookup=True)
            assert indexed == reference, name
            assert cost.payload == slim.payload and cost.statements == baseline.statements
        if size:
            assert baseline.candidates >= 100 and len(reference) == 10
        times: list[list[float]] = [[] for _ in range(modes)]
        cpu: list[list[float]] = [[] for _ in range(modes)]
        for i in range(reps):
            for j in range(modes):
                mode = (i + j) % modes
                hits, measured = await search(
                    repo, query, offset, defer=mode in (1, 3), account=False, lookup=mode >= 2
                )
                assert hits == reference, name
                times[mode].append(round(measured.ms, 3))
                cpu[mode].append(round(measured.cpu_ms, 3))
        print(
            "COST",
            json.dumps(
                dict(
                    db=db,
                    name=name,
                    size=size,
                    offset=offset,
                    rank=next(
                        (i for i, h in enumerate(reference, 1) if h.permalink in relevant), 0
                    ),
                    hits=len(reference),
                    candidates=baseline.candidates,
                    rows=baseline.rows,
                    calls=baseline.statements,
                    payload=[baseline.payload, slim.payload],
                    ms=times,
                    cpu=cpu,
                    buffers=[baseline.buffers, slim.buffers],
                )
            ),
            flush=True,
        )

    for q in QUESTIONS:
        await compare(q.name, q.text, 0, int(os.getenv("BM_COST_REPS", "3")), q.relevant_permalinks)

    # Stress lexical fan-out independently of vector index size. Equivalent
    # selectivity for a compact field, rich frontmatter, and larger bodies.
    prompts = ("archive", "архив", "資料備份", "復元手順")
    fixtures = []
    for i in range(len(notes) + 1, 1001):
        group = i % len(prompts)
        term = prompts[group]
        body = f"{term} {i} " + ("record " * 1200 if group == 3 else "record")
        fixtures.append(
            replace(
                row(repo.project_id, i, f"records/entry-{i}", body),
                title=f"{term} {i}",
                metadata={
                    "label": term,
                    "source": f"entry-{i}",
                    "details": "x" * (4096 if group in (1, 2) else 16),
                },
            )
        )
    await repo.bulk_index_items(fixtures)
    # Hold the vector population fixed across scale points.
    vector_ids = [n.id for n in fixtures[:128] if n.id % 4 != 3]
    assert (await repo.sync_entity_vectors_batch(vector_ids)).entities_synced == len(vector_ids)
    previous = 1000
    for size in (1000, 10000, 100000):
        if size > int(os.getenv("BM_COST_MAX", "100000")):
            break
        if size > previous:
            # Unrelated lexical rows grow the background without model downloads
            # or per-row round trips. Neither the match set nor the answers change.
            series = (
                f"WITH RECURSIVE ids(n) AS (SELECT {previous + 1} UNION ALL SELECT n+1 FROM ids WHERE n < {size})"
                if db == "sqlite"
                else f"WITH ids(n) AS (SELECT generate_series({previous + 1}, {size}))"
            )
            async with needle_engine[0].begin() as conn:
                await conn.execute(
                    text(
                        series
                        + """
                    INSERT INTO search_index (id, entity_id, project_id, type, title,
                        file_path, permalink, content_snippet, content_stems, script_ngrams,
                        metadata, created_at, updated_at)
                    SELECT n, n, :project, 'entity', 'background', 'bg/' || n || '.md',
                        'bg/' || n, 'neutral', 'neutral', '', '{}', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    FROM ids
                """
                    ),
                    {"project": repo.project_id},
                )
            previous = size
        async with needle_engine[0].begin() as conn:
            assert await conn.scalar(text("SELECT count(*) FROM search_index")) == size
        await rebuild_locations(size)
        for index, term in enumerate(prompts):
            await compare(
                f"fanout-{index}", term, 0, int(os.getenv("BM_COST_TRIALS", "12")), size=size
            )
        await compare("fanout-1", prompts[1], 10, 3, size=size)
