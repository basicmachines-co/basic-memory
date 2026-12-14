"""The similar-note advisory's similarity floor, owned by the server that searches.

Cosine scores are specific to the embedding model, so the floor is decided where the
model is known: the search service of the server holding the vectors. A local client
routed to Cloud and Cloud's in-process MCP tools then get the same answer (#1982).
"""

from basic_memory.config import BasicMemoryConfig
from basic_memory.embedding_models import (
    DEFAULT_FASTEMBED_EMBEDDING_MODEL,
    SIMILAR_NOTES_MIN_SIMILARITY_BY_MODEL,
    normalized_embedding_model_name,
)
from basic_memory.repository.prefixing_provider import normalize_embedding_prefix

# The advisory asks "might this be the same note?", a stricter question than search's
# "is this relevant at all?" (semantic_min_similarity, 0.55). This is the bge-small-en-v1.5
# entry, measured on that model (#1718): rewrites of an existing note scored 0.77-0.93
# against it (0.78-0.87 on the Moby Dick vault, #1259), while the nearest neighbor of a
# note on an unrelated topic topped out at 0.67. Below this floor the list was only
# noise; near the top, a duplicate and a closely related note still share one band, so
# ranking decides. Other models have their own entry; see similar_notes_min_similarity.
SIMILAR_NOTES_MIN_SIMILARITY = SIMILAR_NOTES_MIN_SIMILARITY_BY_MODEL[
    DEFAULT_FASTEMBED_EMBEDDING_MODEL
]

# A prefixed or resized vector is not the setup any floor was measured on.
_MEASURED_EMBEDDING_DIMENSIONS = 384


def similar_notes_min_similarity(config: BasicMemoryConfig) -> float | None:
    """Return the advisory's similarity floor for this server, or None for its search floor.

    Cosine scores are model-specific: on OpenAI's text-embedding-3-small correct
    paraphrases cluster near 0.37, so the floor measured on the default model would hide
    real duplicates there. Only a setup with an entry in
    ``SIMILAR_NOTES_MIN_SIMILARITY_BY_MODEL`` gets a floor of its own; anything else
    keeps semantic_min_similarity, which users tune for their model. 0.70 would not
    transfer to a multilingual model either: it sits above that model's whole positive
    band, which would empty the advisory instead of narrowing it.
    """
    # Only FastEmbed can be a measured setup; checking it first also keeps the
    # lookup away from provider configs whose model ids mean something else.
    if config.semantic_embedding_provider.strip().lower() != "fastembed":
        return None
    if config.semantic_embedding_dimensions not in (None, _MEASURED_EMBEDDING_DIMENSIONS):
        return None
    if (
        normalize_embedding_prefix(config.semantic_embedding_document_prefix) is not None
        or normalize_embedding_prefix(config.semantic_embedding_query_prefix) is not None
    ):
        return None
    floor = SIMILAR_NOTES_MIN_SIMILARITY_BY_MODEL.get(
        normalized_embedding_model_name(config.semantic_embedding_model)
    )
    if floor is None:
        return None
    # A user who raised the search floor above the advisory's keeps the stricter one.
    return max(config.resolved_semantic_min_similarity(), floor)
