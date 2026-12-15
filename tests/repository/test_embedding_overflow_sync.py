"""Repository vector-sync coverage for over-length embedding inputs (#2366)."""

from typing import Any

import pytest
from sqlalchemy import text

from basic_memory import db
from basic_memory.repository import embedding_overflow
from basic_memory.repository.embedding_provider import EmbeddingProvider
from basic_memory.repository.openai_provider import OpenAIEmbeddingProvider
from basic_memory.repository.prefixing_provider import PrefixingEmbeddingProvider
from basic_memory.repository.search_repository_base import SearchRepositoryBase
from basic_memory.schemas.search import SearchRetrievalMode
from tests.repository.test_sqlite_vector_search_repository import (
    _entity_row,
    _vector_chunk_section,
)


def _enable_semantic_provider(
    search_repository: SearchRepositoryBase,
    embedding_provider: EmbeddingProvider,
) -> None:
    """Attach a provider and let the repository's backend bind its own vector adapter.

    Unlike ``_enable_semantic`` this assumes no SQLite: the adapter is dropped so
    ``init_search_index`` rebuilds the sqlite-vec or pgvector adapter for this provider's
    dimensions, which keeps the test valid on the Postgres matrix.
    """
    search_repository._semantic_enabled = True
    search_repository._embedding_provider = embedding_provider
    search_repository._vector_dimensions = embedding_provider.dimensions
    search_repository.__dict__.pop("_semantic_vector_index", None)
    search_repository._vector_tables_initialized = False


async def _manifest_state(
    search_repository: SearchRepositoryBase, entity_id: int
) -> list[dict[str, Any]]:
    """Read one entity's chunk manifest rows in chunk order."""
    async with db.scoped_session(search_repository.session_maker) as session:
        rows = await session.execute(
            text(
                "SELECT id, source_hash, updated_at, embedding_status FROM search_vector_chunks "
                "WHERE project_id = :project_id AND entity_id = :entity_id ORDER BY chunk_index"
            ),
            {"project_id": search_repository.project_id, "entity_id": entity_id},
        )
        return [dict(row) for row in rows.mappings()]


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 800}], indirect=True)
async def test_oversized_chunk_splits_and_neighbours_stay_ready_and_searchable(
    search_repository,
    fake_embedding_endpoint,
):
    """One over-length chunk must not cost its neighbours their vectors (#2366).

    The neighbour row is already ``ready`` before the flush that contains the over-long
    chunk, so it also proves the split path leaves published rows untouched. Its vector
    is proven through the vector search rather than read back, which keeps this test on
    both storage backends.
    """
    provider = PrefixingEmbeddingProvider(
        OpenAIEmbeddingProvider(
            model_name="text-embedding-3-small",
            dimensions=4,
            batch_size=8,
            api_key="test-key",
            base_url=fake_embedding_endpoint.base_url,
        ),
        document_prefix="title: none | text: ",
    )
    _enable_semantic_provider(search_repository, provider)
    await search_repository.init_search_index()
    search_repository._semantic_min_similarity = 0.0
    search_repository._semantic_vector_k = 10
    project = search_repository.project_id

    await search_repository.index_item(
        _entity_row(
            project_id=project,
            row_id=3001,
            entity_id=3001,
            title="Neighbour",
            permalink="specs/neighbour",
            content_stems="schema migration notes",
        )
    )
    await search_repository.index_item(
        _entity_row(
            project_id=project,
            row_id=3002,
            entity_id=3002,
            title="Oversized",
            permalink="specs/oversized",
            content_stems="auth session token detail " * 60,
        )
    )

    await search_repository.sync_entity_vectors(3001)
    published = await _manifest_state(search_repository, 3001)
    assert [row["embedding_status"] for row in published] == ["ready"]

    result = await search_repository.sync_entity_vectors(3002)
    assert result.entities_failed == 0

    # The already-published neighbour keeps its row, checksum and vector identity.
    assert await _manifest_state(search_repository, 3001) == published
    oversized = await _manifest_state(search_repository, 3002)
    # Every chunk of the oversized entity is ready, the split one included.
    assert len(oversized) >= 2
    assert {row["embedding_status"] for row in oversized} == {"ready"}

    neighbour_hits = await search_repository.search(
        search_text="schema",
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=10,
    )
    oversized_hits = await search_repository.search(
        search_text="auth",
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=10,
    )
    assert 3001 in {hit.id for hit in neighbour_hits}
    assert 3002 in {hit.id for hit in oversized_hits}


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 120}], indirect=True)
async def test_irreducible_chunk_fails_only_its_entity_and_neighbour_stays_synced(
    search_repository,
    fake_embedding_endpoint,
    monkeypatch: pytest.MonkeyPatch,
):
    """An input that cannot fit fails its entity alone, not its flush neighbours.

    Both entities are one chunk each, so they share the failing flush: the irreducible
    input's error must name only entity 3004. The neighbour's vector persisted inside
    that same flush, so it reports synced, stays searchable, and a later pass stamps its
    checksum without rewriting the row.
    """
    # Trigger: this test pins per-entity attribution, not the split arithmetic.
    # Why: at the real floor this 252-character chunk now halves into parts the endpoint
    #      accepts, so the input would stop being irreducible and the assertion would
    #      pass for the wrong reason. Outcome: the split has its own tests, and this one
    #      reaches the flush rejection deterministically.
    monkeypatch.setattr(embedding_overflow, "MIN_OVERFLOW_SPLIT_CHARS", 10_000)
    provider = PrefixingEmbeddingProvider(
        OpenAIEmbeddingProvider(
            model_name="text-embedding-3-small",
            dimensions=4,
            batch_size=8,
            api_key="test-key",
            base_url=fake_embedding_endpoint.base_url,
        ),
        document_prefix="title: none | text: ",
    )
    _enable_semantic_provider(search_repository, provider)
    await search_repository.init_search_index()
    search_repository._semantic_min_similarity = 0.0
    search_repository._semantic_vector_k = 10
    project = search_repository.project_id

    await search_repository.index_item(
        _entity_row(
            project_id=project,
            row_id=3003,
            entity_id=3003,
            title="Neighbour",
            permalink="specs/neighbour-two",
            content_stems="schema migration notes",
        )
    )
    await search_repository.index_item(
        _entity_row(
            project_id=project,
            row_id=3004,
            entity_id=3004,
            title="Irreducible",
            permalink="specs/irreducible",
            # One chunk, over the endpoint's budget and refused any split.
            content_stems="auth session token detail " * 12,
        )
    )

    result = await search_repository.sync_entity_vectors_batch([3003, 3004])

    # Only the input's owning entity is reported failed; its flush neighbour synced.
    assert result.entities_synced == 1
    assert result.synced_entity_ids == (3003,)
    assert result.entities_failed == 1
    assert result.failed_entity_ids == (3004,)
    assert result.entities_deferred == 0
    assert result.sample_errors
    assert "chunk_row_ids" in result.sample_errors[0]

    # The neighbour is embedded, searchable, and its row is never rolled back.
    published = await _manifest_state(search_repository, 3003)
    assert {row["embedding_status"] for row in published} == {"ready"}
    neighbour_hits = await search_repository.search(
        search_text="schema",
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=10,
    )
    assert 3003 in {hit.id for hit in neighbour_hits}
    # The irreducible entity's only row keeps waiting.
    assert {row["embedding_status"] for row in await _manifest_state(search_repository, 3004)} == {
        "pending"
    }

    # Trigger: the neighbour's checksum stamp is deferred to the next pass.
    # Why: its rows are already ready, so the pass writes nothing and only stamps.
    # Outcome: the entity reports synced with its row, checksum and vector untouched.
    healed = await search_repository.sync_entity_vectors_batch([3003])
    assert healed.entities_synced == 1
    assert healed.failed_entity_ids == ()
    assert await _manifest_state(search_repository, 3003) == published


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 800}], indirect=True)
async def test_mid_batch_flush_isolates_the_irreducible_entity(
    search_repository,
    fake_embedding_endpoint,
    monkeypatch: pytest.MonkeyPatch,
):
    """A flush that mixes a neighbour's last chunk with a rejected one fails only its owner.

    The neighbour needs three chunks and the sync batch size is two, so its jobs flush as
    ``[A1, A2]`` and then ``[A3, B1]``: the second flush persists A3 and raises for B1. The
    neighbour therefore reaches ``remaining_jobs == 0`` inside the failing flush, and only
    the flush handler can finalize it.
    """
    # Trigger: this test pins mid-batch attribution, not the split arithmetic.
    # Why: at the real floor the rejected section halves into parts the endpoint accepts.
    # Outcome: the section stays irreducible and the flush rejection is deterministic.
    monkeypatch.setattr(embedding_overflow, "MIN_OVERFLOW_SPLIT_CHARS", 10_000)
    provider = PrefixingEmbeddingProvider(
        OpenAIEmbeddingProvider(
            model_name="text-embedding-3-small",
            dimensions=4,
            batch_size=8,
            api_key="test-key",
            base_url=fake_embedding_endpoint.base_url,
        ),
        document_prefix="title: none | text: ",
    )
    _enable_semantic_provider(search_repository, provider)
    await search_repository.init_search_index()
    search_repository._semantic_min_similarity = 0.0
    search_repository._semantic_vector_k = 10
    search_repository._semantic_embedding_sync_batch_size = 2
    project = search_repository.project_id

    await search_repository.index_item(
        _entity_row(
            project_id=project,
            row_id=3005,
            entity_id=3005,
            title="Neighbour",
            permalink="specs/neighbour-three",
            content_stems="\n\n".join(
                [
                    _vector_chunk_section("Auth"),
                    _vector_chunk_section("Schema"),
                    _vector_chunk_section("Queue"),
                ]
            ),
        )
    )
    await search_repository.index_item(
        _entity_row(
            project_id=project,
            row_id=3006,
            entity_id=3006,
            title="Irreducible",
            permalink="specs/irreducible-two",
            # One chunk under the chunker's cap but over the endpoint's budget: the source
            # text is the title line plus this body, so 32 phrases keep it a single chunk.
            content_stems="## Irreducible\n" + " ".join(["auth session token detail"] * 32),
        )
    )
    result = await search_repository.sync_entity_vectors_batch([3005, 3006])

    assert result.entities_synced == 1
    assert result.synced_entity_ids == (3005,)
    assert result.entities_failed == 1
    assert result.failed_entity_ids == (3006,)
    assert result.entities_deferred == 0
    assert "chunk_row_ids" in result.sample_errors[0]
    neighbour_rows = await _manifest_state(search_repository, 3005)
    # Three chunks means the second flush really mixed A3 with the neighbour's B1.
    assert len(neighbour_rows) == 3
    assert {row["embedding_status"] for row in neighbour_rows} == {"ready"}
    assert {row["embedding_status"] for row in await _manifest_state(search_repository, 3006)} == {
        "pending"
    }
    hits = await search_repository.search(
        search_text="schema",
        retrieval_mode=SearchRetrievalMode.VECTOR,
        limit=10,
    )
    assert 3005 in {hit.id for hit in hits}
