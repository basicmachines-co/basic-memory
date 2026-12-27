"""Measure evidence ranks and vector count on a disposable copy of world-books."""

import os
import sqlite3
from contextlib import closing
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import pytest
from pydantic import BaseModel, TypeAdapter
from sqlalchemy import text

from basic_memory.db import DatabaseType, engine_session_factory
from basic_memory.repository import semantic_chunking
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.schemas.search import SearchRetrievalMode
from semantic.multilingual_benchmark import (
    benchmark_storage_case,
    embedding_benchmark_config,
    embedding_model_case,
)


class Evidence(BaseModel):
    id: str
    category: str
    query: str
    ground_truth: tuple[str]


QUESTIONS = TypeAdapter(list[Evidence]).validate_json(
    Path(__file__).with_name("world_queries.json").read_bytes()
)


def test_evidence_pairs() -> None:
    assert len({q.id for q in QUESTIONS}) == len(QUESTIONS) == 12
    for lang in ("ja", "zh", "ru"):
        targets = [q.ground_truth for q in QUESTIONS if q.category == lang]
        assert len(set(targets)) == 2
        assert targets == [q.ground_truth for q in QUESTIONS if q.category == f"en-to-{lang}"]


@pytest.mark.real_embedder
@pytest.mark.benchmark
@pytest.mark.skipif("BM_BOOK_DB" not in os.environ, reason="requires world-books")
@pytest.mark.asyncio
async def test_book_passages(tmp_path: Path) -> None:
    source = Path(os.environ["BM_BOOK_DB"]).resolve(strict=True)
    copy = tmp_path / "books.db"
    with (
        closing(sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True)) as original,
        closing(sqlite3.connect(copy)) as db,
    ):
        original.backup(db)
        (project,) = db.execute("SELECT id FROM project WHERE name='world-books'").fetchone()
        ids = {
            key: n
            for key, n in db.execute(
                "SELECT permalink,id FROM search_index WHERE type='entity' AND project_id=?",
                (project,),
            )
        }
        assert len(ids) == 1346 and all(q.ground_truth[0] in ids for q in QUESTIONS)
    config = embedding_benchmark_config(
        embedding_model_case("multilingual-minilm"), benchmark_storage_case("sqlite")
    )
    async with engine_session_factory(copy, DatabaseType.FILESYSTEM, config=config) as (
        engine,
        factory,
    ):
        for size in (900, 320):
            repo = SQLiteSearchRepository(factory, project_id=project, app_config=config)
            if size == 320:
                # Only replace the vector index on the temporary copy. Keep note
                # boundaries and lexical results fixed across both experiments.
                await repo.drop_vector_tables()
            await repo.init_search_index()
            if size == 320:
                start = perf_counter()
                with (
                    patch.object(semantic_chunking, "MAX_VECTOR_CHUNK_CHARS", size),
                    patch.object(semantic_chunking, "VECTOR_CHUNK_OVERLAP_CHARS", 48),
                ):
                    result = await repo.sync_entity_vectors_batch(sorted(ids.values()))
                    assert result.entities_synced == len(ids)
                print("BUILD", size, perf_counter() - start, flush=True)
            async with engine.begin() as conn:
                count = await conn.scalar(
                    text(
                        "SELECT count(*) FROM search_vector_chunks WHERE project_id=:p AND embedding_status='ready'"
                    ),
                    {"p": project},
                )
                assert count and (count == len(ids) if size == 900 else count > len(ids))
            for q in QUESTIONS:
                hits = await repo.search(
                    q.query,
                    retrieval_mode=SearchRetrievalMode.HYBRID,
                    limit=10,
                    min_similarity=0.55,
                )
                rank = next((i for i, h in enumerate(hits, 1) if h.permalink in q.ground_truth), 0)
                print("EVIDENCE", size, count, q.id, rank, flush=True)
