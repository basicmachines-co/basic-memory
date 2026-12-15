"""Regression and unit coverage for isolating over-length embedding inputs."""

import math
from typing import cast

import pytest

from basic_memory.repository import embedding_overflow
from basic_memory.repository.embedding_provider import EmbeddingProvider
from basic_memory.repository.embedding_overflow import (
    MIN_OVERFLOW_SPLIT_CHARS,
    combine_part_vectors,
    embed_texts_isolating_overflow,
    split_text_losslessly,
)
from basic_memory.repository.openai_provider import OpenAIEmbeddingProvider
from basic_memory.repository.prefixing_provider import PrefixingEmbeddingProvider
from basic_memory.repository.semantic_errors import (
    SemanticEmbeddingInputTooLongError,
    SemanticEmbeddingTransientError,
)

DOCUMENT_PREFIX = "title: x | text: "


def _provider(base_url: str, *, batch_size: int = 8) -> PrefixingEmbeddingProvider:
    """Build the production stack the sync path uses: prefixing over the OpenAI SDK."""
    return PrefixingEmbeddingProvider(
        OpenAIEmbeddingProvider(
            model_name="text-embedding-3-small",
            dimensions=4,
            batch_size=batch_size,
            api_key="test-key",
            base_url=base_url,
        ),
        document_prefix=DOCUMENT_PREFIX,
    )


def _mixed_batch() -> tuple[list[str], int]:
    """Return two documents' chunks in one batch, with one chunk over budget."""
    chunks = [
        "auth token rotation for the session store",
        "schema migration ordering for the database",
        "queue worker backpressure for async tasks",
        "login retry budget for the session store",
        "auth session replay guard",
        "database sql migration review",
        "worker task scheduling notes",
        "unrelated release checklist item",
    ]
    overlong_index = 3
    chunks[overlong_index] = "login retry budget for the session store " + " ".join(
        ["auth session token detail"] * 40
    )
    return chunks, overlong_index


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 800}], indirect=True)
async def test_mixed_batch_keeps_every_vector_in_input_order(fake_embedding_endpoint):
    """One over-length chunk must not cost the rest of the batch its vectors."""
    chunks, overlong_index = _mixed_batch()
    provider = _provider(fake_embedding_endpoint.base_url)

    isolated = await embed_texts_isolating_overflow(provider, chunks)
    vectors = isolated.vectors

    assert len(vectors) == len(chunks)
    # Neighbours are not lost: each keeps exactly the vector it gets on its own.
    for index, chunk in enumerate(chunks):
        if index == overlong_index:
            continue
        assert vectors[index] == (await provider.embed_documents([chunk]))[0]
    # The over-long chunk still lands in its own slot, in the same bucket as its text.
    overlong_vector = vectors[overlong_index]
    assert overlong_vector is not None
    assert overlong_vector == [1.0, 0.0, 0.0, 0.0]
    assert len(overlong_vector) == provider.dimensions


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 800}], indirect=True)
async def test_mixed_batch_requests_carry_the_prefix_once_and_split_losslessly(
    fake_embedding_endpoint,
):
    """Every request input must carry the document prefix once, and parts must rebuild."""
    chunks, overlong_index = _mixed_batch()
    provider = _provider(fake_embedding_endpoint.base_url)

    await embed_texts_isolating_overflow(provider, chunks)

    recorded = [text for request in fake_embedding_endpoint.requests for text in request]
    assert all(text.startswith(DOCUMENT_PREFIX) for text in recorded)
    assert all(text.count(DOCUMENT_PREFIX) == 1 for text in recorded)
    # No valid neighbour is re-sent as a fragment: only the over-long chunk splits.
    neighbours = {
        DOCUMENT_PREFIX + chunk for index, chunk in enumerate(chunks) if index != overlong_index
    }
    assert neighbours <= set(recorded)

    part_texts = [text.removeprefix(DOCUMENT_PREFIX) for text in recorded]
    overlong = chunks[overlong_index]
    rebuilt = any(first + second == overlong for first in part_texts for second in part_texts)
    assert rebuilt


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 120}], indirect=True)
async def test_irreducible_input_is_none_and_neighbours_still_embed(
    monkeypatch: pytest.MonkeyPatch, fake_embedding_endpoint
):
    """An input no split can fit is reported, and the rest of the batch is kept."""
    # Trigger: this test asserts irreducibility, not the split arithmetic.
    # Why: at the real 32-character floor this chunk halves into parts the endpoint
    #      accepts, so the input would stop being irreducible. Outcome: the floor is
    #      raised for this test only and every neighbour still fits the same budget.
    monkeypatch.setattr(embedding_overflow, "MIN_OVERFLOW_SPLIT_CHARS", 10_000)
    provider = _provider(fake_embedding_endpoint.base_url)
    chunks, _overlong_index = _mixed_batch()
    # Over the budget, and refused any split by the raised floor above.
    irreducible_chunk = "auth session token detail " * 12 + "login retry budget"

    isolated = await embed_texts_isolating_overflow(
        provider,
        [chunks[0], irreducible_chunk, chunks[1]],
    )

    assert isolated.vectors[1] is None
    assert isolated.vectors[0] == [1.0, 0.0, 0.0, 0.0]
    assert isolated.vectors[2] == [0.0, 1.0, 0.0, 0.0]
    assert len(isolated.vectors) == 3
    # Retries stay bounded: one request per bisection node, and no part request because
    # the raised floor makes the rejected input irreducible without splitting it.
    assert len(fake_embedding_endpoint.requests) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 200}], indirect=True)
async def test_chunk_below_twice_the_floor_is_still_split(fake_embedding_endpoint):
    """A 300-char chunk over a 200-char budget splits: its parts fit, so it must not fail.

    The floor is the smallest input worth cutting, not twice it: a rejected 300-char
    input still halves into two 150-char parts that the endpoint accepts.
    """
    provider = _provider(fake_embedding_endpoint.base_url)

    isolated = await embed_texts_isolating_overflow(provider, ["x" * 300])

    assert isolated.vectors == ([0.0, 0.0, 0.0, 1.0],)
    # The rejected batch, then the two parts in one request.
    assert len(fake_embedding_endpoint.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 10}], indirect=True)
async def test_split_chunk_without_a_fitting_part_is_irreducible(fake_embedding_endpoint):
    """A chunk whose parts never fit, at any depth, is one irreducible input."""
    provider = _provider(fake_embedding_endpoint.base_url)
    text = "auth session token detail " * 28

    isolated = await embed_texts_isolating_overflow(provider, [text])

    assert isolated.vectors == (None,)


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"mode": "bad_request"}], indirect=True)
async def test_unrelated_bad_request_propagates_without_splitting(fake_embedding_endpoint):
    """A 400 that is not about length must not be treated as an overflow."""
    import openai

    provider = _provider(fake_embedding_endpoint.base_url)

    with pytest.raises(openai.BadRequestError):
        await embed_texts_isolating_overflow(provider, ["auth token rotation"])

    assert len(fake_embedding_endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"mode": "rate_limit"}], indirect=True)
async def test_rate_limit_stays_transient_without_splitting(fake_embedding_endpoint):
    """A 429 is a transient failure, not an input-length rejection."""
    provider = _provider(fake_embedding_endpoint.base_url)

    with pytest.raises(SemanticEmbeddingTransientError):
        await embed_texts_isolating_overflow(provider, ["auth token rotation"])

    assert len(fake_embedding_endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 10}], indirect=True)
async def test_split_budget_bounds_a_provider_that_never_fits(monkeypatch, fake_embedding_endpoint):
    """The split budget keeps recovery bounded instead of trying every possible piece."""
    monkeypatch.setattr(embedding_overflow, "MAX_OVERFLOW_SPLIT_REQUESTS", 1)
    provider = _provider(fake_embedding_endpoint.base_url, batch_size=4)
    text = "auth session token detail " * 48  # 1200 chars, far above the floor

    isolated = await embed_texts_isolating_overflow(provider, [text])

    assert isolated.vectors == (None,)
    # The rejected input, then the one permitted split: both parts are refused by the
    # spent budget, so the tree stops there instead of halving again.
    assert len(fake_embedding_endpoint.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 10}], indirect=True)
async def test_impossible_prefix_split_requests_stay_bounded(fake_embedding_endpoint):
    """A prefix that alone overflows rejects every piece, so only the budget stops it.

    The endpoint budget is smaller than the document prefix, so no input and no part can
    ever fit, however far the text is split.
    """
    provider = _provider(fake_embedding_endpoint.base_url)
    text = "auth session token detail " * 60

    isolated = await embed_texts_isolating_overflow(provider, [text])

    assert isolated.vectors == (None,)
    # The rejected input plus exactly one request per unit of the per-input budget.
    assert len(fake_embedding_endpoint.requests) == 1 + (
        embedding_overflow.MAX_OVERFLOW_SPLIT_REQUESTS
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 800}], indirect=True)
@pytest.mark.parametrize("flush_size", [200, 512])
async def test_large_flush_still_reaches_the_splitter(fake_embedding_endpoint, flush_size):
    """A flush larger than 2**8 must still isolate and split, not give up on the way down.

    Bisection depth grows with the flush, so sharing one depth budget with the splitter
    would starve it here: the over-long input would come back irreducible and its
    neighbour at the same leaf would be reported with it.
    """
    provider = _provider(fake_embedding_endpoint.base_url, batch_size=64)
    chunks = [f"queue worker task {index}" for index in range(flush_size)]
    overlong = "auth session token detail " * 40  # 1080 chars: two parts still fit
    chunks[0] = overlong

    isolated = await embed_texts_isolating_overflow(provider, chunks)

    vectors = isolated.vectors
    assert len(vectors) == flush_size
    assert vectors[0] == [1.0, 0.0, 0.0, 0.0]
    # The neighbour that shares the failing leaf keeps its own vector.
    assert vectors[1] == [0.0, 0.0, 1.0, 0.0]
    assert all(vector is not None for vector in vectors)
    # The split really happened: both parts were sent, each with the prefix once.
    head, tail = split_text_losslessly(overlong)
    recorded = {text for request in fake_embedding_endpoint.requests for text in request}
    assert DOCUMENT_PREFIX + head in recorded
    assert DOCUMENT_PREFIX + tail in recorded


@pytest.mark.asyncio
async def test_whole_batch_without_rejections_makes_one_request(fake_embedding_endpoint):
    """A batch that fits costs exactly one request and keeps input order."""
    provider = _provider(fake_embedding_endpoint.base_url)

    isolated = await embed_texts_isolating_overflow(provider, ["auth token", "queue worker"])

    assert isolated.vectors == ([1.0, 0.0, 0.0, 0.0], [0.0, 0.0, 1.0, 0.0])
    assert len(fake_embedding_endpoint.requests) == 1


def test_split_text_losslessly_cuts_near_the_midpoint_without_losing_bytes():
    text = "auth session " * 60 + "\n" + "login retry " * 60

    head, tail = split_text_losslessly(text)

    assert head + tail == text
    assert head
    assert tail
    assert abs(len(head) - len(text) // 2) <= 32


def test_split_text_losslessly_handles_text_without_whitespace():
    text = "a" * 700

    head, tail = split_text_losslessly(text)

    assert head + tail == text
    assert head == "a" * 350
    assert tail == "a" * 350


def test_combine_part_vectors_mean_pools_and_normalizes():
    combined = combine_part_vectors(
        [[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]],
        expected_dimensions=4,
    )

    assert combined == pytest.approx([math.sqrt(0.5), math.sqrt(0.5), 0.0, 0.0])


def test_combine_part_vectors_rejects_an_empty_set():
    with pytest.raises(RuntimeError, match="empty set"):
        combine_part_vectors([], expected_dimensions=4)


def test_combine_part_vectors_rejects_mixed_dimensions():
    with pytest.raises(RuntimeError, match="mixed dimensions"):
        combine_part_vectors([[1.0, 0.0], [1.0, 0.0, 0.0]], expected_dimensions=4)


def test_combine_part_vectors_preserves_the_expected_dimension():
    with pytest.raises(RuntimeError, match="configured for 3 dimensions"):
        combine_part_vectors([[1.0, 0.0], [0.0, 1.0]], expected_dimensions=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 150}], indirect=True)
async def test_split_recovers_a_200_character_input(fake_embedding_endpoint):
    """A rejected 200-character input splits into parts that fit and keeps its vector.

    A model charging three tokens per character rejects 200 characters plus the document
    prefix at 512 tokens, while each 100-character half fits. The 256-character floor this
    test guards against would have declared the input irreducible without trying.
    """
    provider = _provider(fake_embedding_endpoint.base_url)
    text = "ünïcödé" * 29 + "ü"  # 204 characters, no whitespace to cut on

    isolated = await embed_texts_isolating_overflow(provider, [text])

    vector = isolated.vectors[0]
    assert vector == [0.0, 0.0, 0.0, 1.0]
    assert vector is not None
    assert len(vector) == provider.dimensions
    # The rejected batch, then both halves in one request: a single split, no bisection.
    assert len(fake_embedding_endpoint.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"mode": "dimensions"}], indirect=True)
async def test_dimensions_bad_request_propagates_without_splitting(fake_embedding_endpoint):
    """A `dimensions` 400 says "exceeds the maximum" but is a configuration error.

    Classifying it as an input-length rejection would bisect and split valid inputs and
    leave their rows pending, hiding a real misconfiguration.
    """
    import openai

    provider = _provider(fake_embedding_endpoint.base_url)

    with pytest.raises(openai.BadRequestError):
        await embed_texts_isolating_overflow(provider, ["auth token rotation", "queue worker"])

    assert len(fake_embedding_endpoint.requests) == 1


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("This model's maximum context length is 512 tokens", True),
        ("input length exceeds the maximum", True),
        ("requested dimensions exceeds the maximum supported value", False),
    ],
)
def test_input_length_rejection_markers_stay_length_scoped(message: str, expected: bool):
    """Only length-scoped wording counts; a bare "exceeds the maximum" is a parameter 400."""
    from basic_memory.repository.embedding_provider import is_input_length_rejection

    assert is_input_length_rejection(ValueError(message)) is expected


def test_minimum_split_size_is_a_module_constant():
    """The size floor is a constant, not configuration: the endpoint decides what fits."""
    assert MIN_OVERFLOW_SPLIT_CHARS == 32


@pytest.mark.asyncio
async def test_input_too_long_is_not_transient():
    """The typed error must stay out of the retryable hierarchy."""
    assert not issubclass(SemanticEmbeddingInputTooLongError, SemanticEmbeddingTransientError)


@pytest.mark.asyncio
async def test_vector_count_mismatch_stays_an_error():
    """A provider that returns the wrong number of vectors still breaks the invariant."""

    class _ShortProvider:
        dimensions = 4

        async def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return []

    with pytest.raises(RuntimeError, match="unexpected number of vectors"):
        await embed_texts_isolating_overflow(cast(EmbeddingProvider, _ShortProvider()), ["one"])
