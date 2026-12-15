"""Embedding provider protocol for pluggable semantic backends."""

import math
from typing import Any, Protocol, runtime_checkable


class EmbeddingProvider(Protocol):
    """Contract for semantic embedding providers."""

    @property
    def model_name(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    async def embed_query(self, text: str) -> list[float]:
        """Embed a single query string."""
        ...

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """Embed a list of document chunks."""
        ...

    def runtime_log_attrs(self) -> dict[str, Any]:
        """Return provider-specific runtime settings suitable for startup logs."""
        ...


@runtime_checkable
class EmbeddingIdentityProvider(Protocol):
    """Optional capability for providers with semantics beyond model and dimensions."""

    def identity_key(self) -> str:
        """Return a stable identity for persisted-vector invalidation."""
        ...


# Literal markers endpoints use when they reject an input for its length.
# Kept narrow on purpose: a rejection is classified only after the provider has
# established that the response was a bad request, so these never stand alone.
# A bare "exceeds the maximum" is unsafe: parameter and `dimensions` 400s say
# "requested dimensions exceeds the maximum supported value", which must keep
# failing loudly instead of being split and retried as an overflow.
INPUT_LENGTH_REJECTION_MARKERS = (
    "maximum context length",
    "context length",
    "context window",
    "too many tokens",
    "input is too long",
    "maximum input length",
    "input length exceeds",
    "reduce the length",
    "prompt is too long",
)


def is_input_length_rejection(error: BaseException) -> bool:
    """Return whether a provider error says the input was too long for the model.

    Why: callers pair this with a 400/bad-request class check. The class says the
    request was refused and the markers say the reason was length, so a malformed
    request keeps failing loudly instead of being split and retried as an overflow.
    """
    message = str(error).lower()
    return any(marker in message for marker in INPUT_LENGTH_REJECTION_MARKERS)


def unit_normalized(vector: list[float]) -> list[float]:
    """Scale a vector to length 1; a zero vector stays as it is.

    Every provider must return unit vectors: the SQLite vector index turns L2 distance
    into cosine similarity with ``1 - L²/2``, which holds only for unit vectors. Many
    models and OpenAI-compatible endpoints return vectors of other lengths, and
    unnormalized vectors make every semantic match fall below the similarity floor.
    """
    norm = math.sqrt(sum(value * value for value in vector))
    if norm == 0:
        return vector
    return [value / norm for value in vector]


def embedding_provider_identity(provider: EmbeddingProvider) -> str:
    """Return a provider's explicit semantic identity or the protocol fallback."""
    if isinstance(provider, EmbeddingIdentityProvider):
        return provider.identity_key()
    return f"{provider.model_name}:{provider.dimensions}"
