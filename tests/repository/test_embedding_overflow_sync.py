"""A provider's input limit applies to one chunk, even in a mixed flush (#2366)."""

import sys
from types import SimpleNamespace

import pytest

from basic_memory.repository.litellm_provider import LiteLLMEmbeddingProvider
from basic_memory.repository.prefixing_provider import PrefixingEmbeddingProvider
from basic_memory.repository.semantic_errors import SemanticEmbeddingInputTooLongError
from basic_memory.schemas.search import SearchRetrievalMode
from tests.repository.test_sqlite_vector_search_repository import (
    StubEmbeddingProvider,
    _entity_row,
    _manifest_status_counts,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_size", [8, 16], ids=["full", "final"])
async def test_one_rejected_input_leaves_only_its_chunk_pending(
    search_repository, app_config, monkeypatch, batch_size
):
    class BadRequestError(Exception):
        pass

    class ContextWindowExceededError(BadRequestError):
        pass

    requests: list[list[str]] = []
    stub = StubEmbeddingProvider()

    async def embed(input: list[str], **kwargs):
        requests.append(input)
        if any(len(value) > 120 for value in input):
            raise BadRequestError("maximum context length is 120 tokens")
        vectors = await stub.embed_documents(input)
        return SimpleNamespace(
            data=[{"index": i, "embedding": vector} for i, vector in enumerate(vectors)]
        )

    monkeypatch.setitem(
        sys.modules,
        "litellm",
        SimpleNamespace(
            aembedding=embed,
            BadRequestError=BadRequestError,
            ContextWindowExceededError=ContextWindowExceededError,
        ),
    )
    provider = PrefixingEmbeddingProvider(
        LiteLLMEmbeddingProvider(model_name="openai/e5", dimensions=4, batch_size=8),
        document_prefix="passage: ",
    )
    repo = type(search_repository)(
        search_repository.session_maker,
        search_repository.project_id,
        app_config=app_config.model_copy(update={"semantic_embedding_sync_batch_size": batch_size}),
        embedding_provider=provider,
    )
    await repo.init_search_index()

    ids = list(range(3001, 3009))
    for entity_id in ids:
        await repo.index_item(
            _entity_row(
                project_id=repo.project_id,
                row_id=entity_id,
                entity_id=entity_id,
                title=f"Note {entity_id}",
                permalink=f"notes/{entity_id}",
                content_stems="auth token " * 30 if entity_id == 3004 else f"schema {entity_id}",
            )
        )

    progress: list[int] = []
    result = await repo.sync_entity_vectors_batch(
        ids, lambda entity_id, *_: progress.append(entity_id)
    )
    assert len(requests[0]) == 8
    assert result.failed_entity_ids == (3004,)
    assert result.entities_synced == 7
    assert sorted(progress) == ids
    assert "3004" in result.sample_errors[0]
    assert await _manifest_status_counts(repo, 3004) == {"pending": 1}
    # Every retry must reuse original inputs, including their prefix.
    assert all(value.startswith("passage: ") for value in requests[0])
    assert all(value in requests[0] for batch in requests for value in batch)
    accepted = [value for batch in requests if all(len(v) <= 120 for v in batch) for value in batch]
    assert sorted(accepted) == sorted(value for value in requests[0] if len(value) <= 120)
    assert len(requests) <= 7  # One failed request and two halves at each of three levels.

    hits = await repo.search(
        search_text="schema", retrieval_mode=SearchRetrievalMode.VECTOR, limit=10
    )
    assert {hit.id for hit in hits} == set(ids) - {3004}
    requests.clear()
    await repo.sync_entity_vectors_batch(ids)
    assert len(requests) == len(requests[0]) == 1
    assert "auth token" in requests[0][0]

    # Single-note sync keeps its fail-fast contract.
    with pytest.raises(SemanticEmbeddingInputTooLongError):
        await repo.sync_entity_vectors(3004)
