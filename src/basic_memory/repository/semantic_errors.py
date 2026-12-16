"""Typed errors for semantic search configuration and dependency failures."""


class SemanticSearchDisabledError(RuntimeError):
    """Raised when vector or hybrid retrieval is requested but semantic search is disabled."""


class SemanticDependenciesMissingError(RuntimeError):
    """Raised when a semantic search dependency is unavailable or misconfigured."""


class VectorDimensionsMismatchError(SemanticDependenciesMissingError):
    """Raised when stored vectors were built at a size the configured model cannot query.

    Raised instead of deleting or re-embedding them: the stored bytes are still every
    note's embeddings, and nothing has been deleted when this is raised. It subclasses
    ``SemanticDependenciesMissingError`` so every boundary that already degrades that
    family (the startup keyword-only fallback, the API search error boundary, indexing)
    degrades a mismatch to keyword search instead of crashing or destroying storage.
    """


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
    """The embedding endpoint rejected a request because an input exceeded its limit."""
