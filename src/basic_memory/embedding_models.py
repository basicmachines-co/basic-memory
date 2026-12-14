"""Embedding-model identities and the per-model score floors measured for them.

Cosine similarity is not comparable across embedding models: each one places a
different distance between a relevant note and an unrelated one, so a floor
measured on one model silently misjudges another. The multilingual benchmark
corpus of #8970 §5 measured that directly:

* ``bge-small-en-v1.5`` scores a judged positive at mean 0.699 and an unrelated
  pair at 0.549;
* ``sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`` scores the same
  positive at mean 0.373 but its negatives only at 0.202.

Reusing bge's 0.55 cutoff on MiniLM therefore drops most of its correct results.
Every floor in this module is keyed by the model it was measured on; the two
numbers never travel without their model.

Nothing here imports ``basic_memory`` itself, so ``config_models`` can read these
constants without an import cycle.
"""

DEFAULT_FASTEMBED_EMBEDDING_MODEL = "bge-small-en-v1.5"
MULTILINGUAL_MINILM_MODEL = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"

# The default model's cutoff, unchanged since semantic search shipped.
DEFAULT_SEMANTIC_MIN_SIMILARITY = 0.55

# FastEmbed's catalog spelling of the default model. Users copy it from
# ``TextEmbedding.list_supported_models()``, so both spellings are the same model.
_FASTEMBED_DEFAULT_MODEL_ALIAS = "baai/bge-small-en-v1.5"


def normalized_embedding_model_name(model_name: str) -> str:
    """Return the catalog identity a configured model name means.

    FastEmbed accepts a short alias for its default model and also reports the
    fully qualified one, so both normalize to the id the floors are keyed by. The
    normalized form is lowercase: catalog ids and persisted identities differ in
    case, and every lookup below is case-insensitive by construction.
    """
    normalized = model_name.strip().lower()
    if normalized == _FASTEMBED_DEFAULT_MODEL_ALIAS:
        return DEFAULT_FASTEMBED_EMBEDDING_MODEL
    return normalized


# Models that embed more than English, keyed by their normalized catalog id.
# Matching is a substring test on the normalized identity, so a persisted identity
# such as "FastEmbedEmbeddingProvider:<model>:384" matches too.
MULTILINGUAL_EMBEDDING_MODELS = frozenset(
    normalized_embedding_model_name(model)
    for model in (
        MULTILINGUAL_MINILM_MODEL,
        "sentence-transformers/paraphrase-multilingual-mpnet-base-v2",
        "intfloat/multilingual-e5-large",
        "minishlab/potion-multilingual-128M",
        "jinaai/jina-embeddings-v2-base-zh",
    )
)

# Per-model search floors, measured on the multilingual benchmark corpus (#8970 §5).
# MiniLM's judged positives averaged 0.373 while its negatives averaged 0.202, so
# 0.40 keeps the positive band and still clears the negative one.
MIN_SIMILARITY_BY_MODEL: dict[str, float] = {
    normalized_embedding_model_name(MULTILINGUAL_MINILM_MODEL): 0.40,
}

# Per-model floors for the similar-notes advisory, a stricter question than search
# ("might this be the same note?"). The bge entry is the one measured in #1718:
# rewrites scored 0.77-0.93, the nearest neighbor of an unrelated note 0.67. The
# MiniLM entry sits inside its positive band and above its negatives, so the
# advisory neither goes empty nor turns into noise on that model.
SIMILAR_NOTES_MIN_SIMILARITY_BY_MODEL: dict[str, float] = {
    DEFAULT_FASTEMBED_EMBEDDING_MODEL: 0.70,
    normalized_embedding_model_name(MULTILINGUAL_MINILM_MODEL): 0.50,
}


def is_multilingual_embedding_model(model_name: str) -> bool:
    """Whether this model name or persisted identity is one of the multilingual models.

    Accepts a bare catalog id as well as a persisted embedding identity, which
    wraps the id in a provider name and a dimensions suffix.
    """
    normalized = normalized_embedding_model_name(model_name)
    return any(model in normalized for model in MULTILINGUAL_EMBEDDING_MODELS)
