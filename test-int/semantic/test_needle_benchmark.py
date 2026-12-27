"""Opt-in comparison of selective lexical retries in the real hybrid reader."""

import json
import os
import random
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import pytest
from pydantic import BaseModel, TypeAdapter

from basic_memory.config import DatabaseBackend
from basic_memory.repository import postgres_search_query, sqlite_search_query
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_query import relaxation_word_tokens, relaxed_query_words
from basic_memory.repository.search_repository_base import SearchRepositoryBase
from basic_memory.repository.search_trace import SearchTraceCollector
from basic_memory.schemas.search import SearchRetrievalMode
from semantic.conftest import SearchCombo, _create_fastembed_provider, create_search_service
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

type EngineFactory = tuple[AsyncEngine, async_sessionmaker[AsyncSession]]

pytestmark = [
    pytest.mark.real_embedder,
    pytest.mark.benchmark,
    pytest.mark.skipif(os.getenv("BM_NEEDLE") != "1", reason="opt-in search experiment"),
]


@dataclass(frozen=True)
class Frequencies:
    """Project-local snapshot. Count a word once per note, independent of query labels."""

    counts: Counter[str]
    size: int

    @classmethod
    def build(cls, documents: list[str]) -> "Frequencies":
        counts: Counter[str] = Counter()
        for document in documents:
            counts.update(set(relaxation_word_tokens(document.lower())))
        return cls(counts, len(documents))

    def select(self, query: str | None, policy: str) -> list[str] | None:
        words = relaxed_query_words(query)
        # Preserve strict-only queries and avoid treating script grams as English tokens.
        if not words or len(words) < 3 or not all(w.isascii() and w.isalpha() for w in words):
            return words
        ranked = sorted((self.counts[w], w) for w in words if self.counts[w])
        if policy == "rare":
            return [ranked[0][1]] if ranked else words
        if policy != "guarded":
            raise ValueError(policy)
        # Require two independent signals and a common term worth dropping. Unknown
        # tokens may have prefix/stem matches even when their exact count is zero.
        rare = [w for n, w in ranked if n * 20 <= self.size]
        if len(rare) >= 2 and ranked[-1][0] * 5 >= self.size:
            return [w for w in words if w in rare or not self.counts[w]]
        return words


class Question(BaseModel):
    id: str
    query: str
    ground_truth: list[str]
    category: str


def row(project: int, number: int, key: str, body: str) -> SearchIndexRow:
    timestamp = datetime(2026, 1, 1, tzinfo=UTC)
    return SearchIndexRow(
        project_id=project,
        id=number,
        entity_id=number,
        type="entity",
        title=key,
        file_path=f"{key}.md",
        permalink=key,
        content_snippet=body,
        content_stems=body.lower(),
        created_at=timestamp,
        updated_at=timestamp,
    )


@pytest.fixture(name="needle_engine")
def backend_engine(request: pytest.FixtureRequest) -> EngineFactory:
    backend = os.environ["BM_NEEDLE_DB"]
    assert backend in ("sqlite", "postgres")
    engine = request.getfixturevalue(f"{backend}_engine_factory")
    assert engine is not None
    return engine


@pytest.mark.asyncio
async def test_needle_quality(needle_engine: EngineFactory, tmp_path: Path) -> None:
    root = Path(os.environ["BM_NEEDLE_DATA"])
    backend = DatabaseBackend(os.environ["BM_NEEDLE_DB"])
    dialect = sqlite_search_query if backend == DatabaseBackend.SQLITE else postgres_search_query
    policies = os.getenv("BM_NEEDLE_POLICIES", "main,rare,guarded").split(",")
    assert ("relaxed_coverage" in SearchIndexRow.__dataclass_fields__) == (policies == ["coverage"])
    service = await create_search_service(
        needle_engine,
        SearchCombo("needle", backend, "fastembed", 384),
        tmp_path,
        embedding_provider=_create_fastembed_provider(),
        reranker_enabled=True,
    )
    repo = service.repository
    assert isinstance(repo, SearchRepositoryBase)
    reranker = repo._rerank_provider
    assert reranker is not None
    docs = sorted((root / "docs").glob("*.md"))
    rows = [
        row(repo.project_id, i, doc.stem, doc.read_text().split("---\n", 2)[2])
        for i, doc in enumerate(docs, 1)
    ]
    assert len(rows) == 272
    start = perf_counter()
    stats = Frequencies.build([r.content_snippet or "" for r in rows])
    print("STATS", len(stats.counts), perf_counter() - start, flush=True)
    await repo.bulk_index_items(rows)
    synced = await repo.sync_entity_vectors_batch(list(range(1, len(rows) + 1)))
    assert synced.entities_synced == len(rows), synced
    questions = TypeAdapter(list[Question]).validate_json((root / "queries.json").read_bytes())
    assert len(questions) == 1986
    eligible = [q for q in questions if q.ground_truth and q.category != "adversarial"]
    random.Random(2429).shuffle(eligible)
    sample = eligible[: int(os.getenv("BM_NEEDLE_N", "200"))]
    assert all(set(q.ground_truth) <= {r.permalink for r in rows} for q in sample)
    print("READY", len(eligible), len(sample), flush=True)
    for rerank, prompts in [(False, sample), (True, sample[: int(os.getenv("BM_NEEDLE_R", "4"))])]:
        if not prompts:
            continue
        repo._rerank_provider = reranker if rerank else None
        # Rotate order to distribute warm cache effects. Keep one immutable index.
        for i, q in enumerate([prompts[0], *prompts], -1):
            for j in range(len(policies)):
                policy = policies[(i + j) % len(policies)]
                trace = SearchTraceCollector()

                def select(text: str | None) -> list[str] | None:
                    return stats.select(text, policy)

                selector = relaxed_query_words if policy in ("main", "coverage") else select
                # Change only the retry renderer's term source. The coverage checkout
                # already implements its own SQL and fusion, so use it unmodified.
                with patch.object(dialect, "relaxed_query_words", selector):
                    start = perf_counter()
                    hits = await repo.search(
                        q.query,
                        retrieval_mode=SearchRetrievalMode.HYBRID,
                        min_similarity=0.55,
                        limit=10,
                        trace=trace,
                    )
                    elapsed = (perf_counter() - start) * 1000
                assert trace.fts and trace.vector
                assert bool(trace.rerank) == rerank, (q.id, trace.rerank)
                if i < 0:
                    continue
                rank = next((n for n, h in enumerate(hits, 1) if h.permalink in q.ground_truth), 0)
                print(
                    "NEEDLE",
                    json.dumps(
                        dict(
                            backend=backend.value,
                            policy=policy,
                            rerank=rerank,
                            id=q.id,
                            category=q.category,
                            rank=rank,
                            ms=round(elapsed, 3),
                            fts_ms=trace.fts.fts_ms,
                            candidates=trace.fts.result_count,
                            relaxed=trace.fts.relaxed_fallback_used,
                            top=hits[0].permalink if hits else None,
                        )
                    ),
                    flush=True,
                )
