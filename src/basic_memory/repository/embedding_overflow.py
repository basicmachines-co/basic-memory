"""Isolate over-length embedding inputs inside one mixed sync batch.

Trigger: an embedding endpoint rejects one input in a flush as too long for the model
(``SemanticEmbeddingInputTooLongError``). Before this module, that rejection failed the
whole flush, so every valid neighbour in the batch stayed ``pending`` and unsearchable.

Why: a single oversized chunk is a per-chunk problem. The batch can be bisected so only
the failing half is retried, and the oversized chunk's text can be cut into parts that
still concatenate back to the original bytes. Each chunk keeps its one manifest row, so
no schema and no storage model changes are needed; the parts' vectors collapse back into
the chunk's own vector slot.

Outcome: neighbours embed and become searchable, and only an input that cannot fit at
any split stays ``pending`` with only its owning entity reported failed; the rest of the
flush goes through the existing ``continue_on_error`` machinery untouched.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from loguru import logger

from basic_memory.repository.embedding_provider import (
    EmbeddingProvider,
    unit_normalized,
)
from basic_memory.repository.semantic_errors import SemanticEmbeddingInputTooLongError

# Smallest input a split still cuts. Intentionally low: the endpoint decides what fits, and
# a rejected 200-character input still halves into parts that fit a 512-token model at three
# tokens per character. A higher floor would strand inputs whose parts do fit.
MIN_OVERFLOW_SPLIT_CHARS = 32
# Requests one rejected input may spend on splitting itself, never shared with the batch
# bisection. Bisection narrows the range every level and finishes on its own; this budget is
# what keeps an input no split can deliver (a document prefix that alone overflows rejects
# every piece at every size) from spending one request per halving.
MAX_OVERFLOW_SPLIT_REQUESTS = 16
# How far from the exact midpoint a split looks for whitespace to cut on.
OVERFLOW_SPLIT_WINDOW_CHARS = 32


@dataclass(frozen=True, slots=True)
class IsolatedEmbeddingBatch:
    """Vectors for one flush in input order.

    ``None`` is the explicit outcome for an input no split can fit: the caller keeps its
    manifest row ``pending`` and reports its entity, instead of failing the whole batch.
    """

    vectors: tuple[list[float] | None, ...]


@dataclass(slots=True)
class _OverflowIsolationCounters:
    """Mutable per-batch counts for the single isolation warning."""

    split_operations: int = 0


@dataclass(slots=True)
class _SplitAttempts:
    """Requests one rejected input has left to spend on its own split tree."""

    remaining: int


def split_text_losslessly(text: str) -> tuple[str, str]:
    """Cut text in two parts that concatenate back to the original bytes.

    Cuts at the nearest whitespace at or before the midpoint, within a small window, so
    the split lands on a readable boundary when one is close. ``semantic_chunking``'s
    long-section helpers are deliberately not reused: they overlap and strip whitespace,
    which would rewrite the chunk's canonical text instead of repartitioning it.
    """
    midpoint = len(text) // 2
    cut = midpoint
    for candidate in range(midpoint, max(midpoint - OVERFLOW_SPLIT_WINDOW_CHARS, 0), -1):
        if text[candidate - 1].isspace():
            cut = candidate
            break
    return text[:cut], text[cut:]


def combine_part_vectors(
    part_vectors: Sequence[list[float]],
    *,
    expected_dimensions: int,
) -> list[float]:
    """Collapse one chunk's part vectors into the single vector its manifest row stores.

    The manifest stores exactly one vector per chunk row, so parts must average back into
    the original slot: the mean keeps the chunk's semantic centre and stays
    cosine-comparable once normalized.
    """
    if not part_vectors:
        raise RuntimeError("Cannot combine an empty set of embedding part vectors.")
    dimensions = len(part_vectors[0])
    if any(len(vector) != dimensions for vector in part_vectors):
        raise RuntimeError("Embedding provider returned part vectors of mixed dimensions.")
    mean_vector = [
        sum(components) / len(part_vectors) for components in zip(*part_vectors, strict=True)
    ]
    combined = unit_normalized(mean_vector)
    if len(combined) != expected_dimensions:
        raise RuntimeError(
            f"Embedding parts produced {len(combined)}-dimensional vectors but the "
            f"provider is configured for {expected_dimensions} dimensions."
        )
    return combined


async def embed_texts_isolating_overflow(
    provider: EmbeddingProvider,
    texts: Sequence[str],
) -> IsolatedEmbeddingBatch:
    """Embed one flush, isolating any input the provider rejects as too long.

    Part requests go through the top-level provider, so ``PrefixingEmbeddingProvider``
    applies the document prefix exactly once per request: each part carries it, and the
    prefix counts toward that request's length budget rather than being lost on the part.
    """
    ordered_texts = list(texts)
    counters = _OverflowIsolationCounters()
    vectors = await _embed_isolating_overflow(provider, ordered_texts, None, counters)

    irreducible_count = sum(1 for vector in vectors if vector is None)
    if counters.split_operations > 0:
        # Trigger: at least one input needed splitting, so this flush behaved differently
        # from a plain batch call. Why: an operator seeing extra requests needs to know
        # what caused them without reading every entity's log line. Outcome: one warning
        # per affected flush, with project-agnostic counts.
        logger.warning(
            "Embedding batch isolated over-length inputs: inputs={inputs_total} "
            "split_operations={split_operations} irreducible_inputs={irreducible_inputs}",
            inputs_total=len(ordered_texts),
            split_operations=counters.split_operations,
            irreducible_inputs=irreducible_count,
        )
    return IsolatedEmbeddingBatch(vectors=tuple(vectors))


async def _embed_isolating_overflow(
    provider: EmbeddingProvider,
    texts: Sequence[str],
    split_attempts: _SplitAttempts | None,
    counters: _OverflowIsolationCounters,
) -> list[list[float] | None]:
    """Embed these texts, splitting or bisecting only the inputs a rejection covers."""
    if split_attempts is not None:
        # Trigger: this request belongs to one input's split tree, not to the batch.
        # Why: an input every part of which is rejected would otherwise spend one request
        #      per halving without limit. Outcome: the tree stops at the per-input budget.
        if split_attempts.remaining <= 0:
            return [None] * len(texts)
        split_attempts.remaining -= 1
    try:
        embedded = await provider.embed_documents(list(texts))
    except SemanticEmbeddingInputTooLongError:
        return await _reduce_rejected(provider, texts, split_attempts, counters)
    if len(embedded) != len(texts):
        raise RuntimeError("Embedding provider returned an unexpected number of vectors.")
    return list(embedded)


async def _reduce_rejected(
    provider: EmbeddingProvider,
    texts: Sequence[str],
    split_attempts: _SplitAttempts | None,
    counters: _OverflowIsolationCounters,
) -> list[list[float] | None]:
    """Narrow a rejected request to the inputs that cannot fit, splitting them in two."""
    if len(texts) > 1:
        # Trigger: more than one input shares the rejection, so any of them may be the
        #          over-long one. Why: bisecting retries only the half that rejected and
        #          narrows the range at every level, so it terminates on its own and
        #          never spends a single input's split budget. Outcome: a flush of any
        #          size reaches each rejected input as a single, where the splitter acts.
        midpoint = len(texts) // 2
        left = await _embed_isolating_overflow(provider, texts[:midpoint], split_attempts, counters)
        right = await _embed_isolating_overflow(
            provider, texts[midpoint:], split_attempts, counters
        )
        return left + right

    text = texts[0]
    if split_attempts is None:
        split_attempts = _SplitAttempts(remaining=MAX_OVERFLOW_SPLIT_REQUESTS)
    # Trigger: the input is at or below the smallest piece worth sending.
    # Why: rejection of a larger piece does not imply a smaller piece of the same text
    #      fails, so the endpoint, not this floor, is what stops an ordinary split; the
    #      per-input request budget stops a provider that rejects every piece.
    # Outcome: the input is reported as irreducible and its manifest row keeps waiting.
    if len(text) <= MIN_OVERFLOW_SPLIT_CHARS:
        return [None]

    counters.split_operations += 1
    head, tail = split_text_losslessly(text)
    part_vectors = await _embed_isolating_overflow(provider, [head, tail], split_attempts, counters)
    if any(vector is None for vector in part_vectors):
        return [None]
    return [
        combine_part_vectors(
            [vector for vector in part_vectors if vector is not None],
            expected_dimensions=provider.dimensions,
        )
    ]
