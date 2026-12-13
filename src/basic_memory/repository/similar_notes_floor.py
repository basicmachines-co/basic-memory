"""Cosine floors owned by the server that searches.

Cosine scores are specific to the embedding model, so the floors are decided where the
model is known: the search service of the server holding the vectors. A local client
routed to Cloud and Cloud's in-process MCP tools then get the same answer (#1982).
"""

from basic_memory.config import BasicMemoryConfig
from basic_memory.repository.embedding_provider_factory import (
    configured_embedding_provider_identity,
)

# The advisory asks "might this be the same note?", a stricter question than search's
# "is this relevant at all?" (semantic_min_similarity, 0.55). Measured on the default
# bge-small-en-v1.5 model (#1718): rewrites of an existing note scored 0.77-0.93 against
# it (0.78-0.87 on the Moby Dick vault, #1259), while the nearest neighbor of a note on an
# unrelated topic topped out at 0.67. Below this floor the list was only noise; near the
# top, a duplicate and a closely related note still share one band, so ranking decides.
# The number holds for that model only; see similar_notes_min_similarity.
SIMILAR_NOTES_MIN_SIMILARITY = 0.70

# The floor for a hybrid search whose full-text leg found nothing at all. Without a
# lexical candidate, every fused score is a raw cosine similarity, so a query with no
# real match returns its nearest neighbours. Measured on the same default model over a
# 240-note seed_benchmark_notes corpus (#1718, investigation #6312, report #6471):
# gibberish queries (zzqxnonexistent, zxqvnonexistentterm) returned ten rows each with
# no text results, the worst of them scoring 0.6339 (0.6183 when re-measured at 240
# notes through the search service), while a correct vector-only paraphrase ("How does
# the AI assistant remember things between separate conversations?") scored 0.682. This
# floor separates those two bands; it is not a global cutoff, since it would lose real
# cross-language matches. See hybrid_no_text_min_similarity.
HYBRID_NO_TEXT_MIN_SIMILARITY = 0.65


def measured_fastembed_setup(config: BasicMemoryConfig) -> bool:
    """Whether this server embeds with the exact FastEmbed setup the floors were measured on.

    Only FastEmbed can be it; checking it first also keeps the identity resolution away
    from provider configs it would reject. The persisted embedding identity is what
    decides whether stored vectors are reusable, so it is the definition of "the same
    embeddings": it covers the model, dimensions, and document/query prefixes.
    """
    if config.semantic_embedding_provider.strip().lower() != "fastembed":
        return False
    # model_construct() yields the field defaults without reading BASIC_MEMORY_*
    # overrides, which would otherwise make an env-configured model compare equal to
    # itself.
    measured = configured_embedding_provider_identity(BasicMemoryConfig.model_construct())
    return configured_embedding_provider_identity(config) == measured


def similar_notes_min_similarity(config: BasicMemoryConfig) -> float | None:
    """Return the advisory's similarity floor for this server, or None for its search floor.

    Cosine scores are model-specific: on OpenAI's text-embedding-3-small correct
    paraphrases cluster near 0.37, so the floor measured on the default model would hide
    real duplicates there. Only the exact embedding setup it was measured on gets the
    floor; anything else keeps semantic_min_similarity, which users tune for their model.
    The setup is this server's config, the one that embedded the candidates.
    """
    if not measured_fastembed_setup(config):
        return None
    # A user who raised the search floor above the advisory's keeps the stricter one.
    return max(config.semantic_min_similarity, SIMILAR_NOTES_MIN_SIMILARITY)


def hybrid_no_text_min_similarity(config: BasicMemoryConfig) -> float | None:
    """Return the floor a vector-only hybrid search applies, or None to leave it alone.

    The measured band belongs to the default model and the default search floor. A
    different model lives on a different similarity scale, and a tuned
    ``semantic_min_similarity`` is the user's own answer for this model: both keep
    behaving exactly as they did.
    """
    if not measured_fastembed_setup(config):
        return None
    # Trigger: the user set no search floor, so the shipped default is in force.
    # Why: a tuned floor is deliberate; overriding it with the measured one would
    #     quietly tighten a search the user had already tuned for this model.
    # Outcome: only the untouched default gets the extra floor; any other value skips it.
    default_floor = BasicMemoryConfig.model_construct().semantic_min_similarity
    if config.semantic_min_similarity != default_floor:
        return None
    return HYBRID_NO_TEXT_MIN_SIMILARITY
