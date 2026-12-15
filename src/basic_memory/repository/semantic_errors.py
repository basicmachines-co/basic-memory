"""Typed errors for semantic search configuration and dependency failures."""

from collections.abc import Sequence


class SemanticSearchDisabledError(RuntimeError):
    """Raised when vector or hybrid retrieval is requested but semantic search is disabled."""


class SemanticDependenciesMissingError(RuntimeError):
    """Raised when a semantic search dependency is unavailable or misconfigured."""


class SemanticVectorIndexExtensionError(SemanticDependenciesMissingError):
    """Raised when a configured external vector index cannot be loaded safely."""


class RerankProviderContractError(RuntimeError):
    """Raised when a reranker provider violates its response contract.

    A distinct type so the search pipeline can surface this permanent fault (a
    provider/config bug) instead of degrading it to un-reranked results the way it
    handles transient reranker failures.
    """


class RerankTransientError(RuntimeError):
    """Raised when a reranker is temporarily unavailable and the request should be retried."""


class SemanticEmbeddingTransientError(RuntimeError):
    """Raised when an embedding provider is temporarily unavailable and the call can be retried."""


class SemanticEmbeddingInputTooLongError(RuntimeError):
    """Raised when an embedding provider rejects an input because it is too long.

    Deliberately not transient: retrying the same bytes fails the same way, so the
    caller must isolate and split the input instead of backing off. The distinct type
    lets isolation act on length rejections alone, so unrelated bad requests keep
    failing loudly.
    """


class SemanticEmbeddingIrreducibleInputError(SemanticEmbeddingInputTooLongError):
    """Raised when an input cannot fit the model however it is partitioned.

    Keeps the ``SemanticEmbeddingInputTooLongError`` contract for existing handlers while
    naming the manifest rows and the entities that own them: a plain message cannot tell
    a caller which entity failed, so a flush that persisted its other entities would
    report those neighbours failed with it.
    """

    def __init__(
        self,
        message: str,
        *,
        chunk_row_ids: Sequence[int],
        entity_ids: Sequence[int],
    ) -> None:
        super().__init__(message)
        self.chunk_row_ids = tuple(chunk_row_ids)
        self.entity_ids = tuple(entity_ids)
