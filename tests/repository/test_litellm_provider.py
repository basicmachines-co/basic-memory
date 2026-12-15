"""Tests for LiteLLMEmbeddingProvider and factory litellm branch."""

import math
import os
import sys
from types import ModuleType, SimpleNamespace

import pytest
from pydantic import ValidationError

from basic_memory.config import BasicMemoryConfig
import basic_memory.repository.embedding_provider_factory as embedding_provider_factory_module
from basic_memory.repository.embedding_provider_factory import (
    create_embedding_provider,
    reset_embedding_provider_cache,
)
from basic_memory.repository.litellm_provider import LiteLLMEmbeddingProvider
from basic_memory.repository.semantic_errors import (
    SemanticDependenciesMissingError,
    SemanticEmbeddingInputTooLongError,
    SemanticEmbeddingTransientError,
)
from typing import Any


def _make_embedding_response(inputs: list[str], dim: int = 3):
    """Build a fake litellm.aembedding response matching the real shape."""
    data = []
    for index, text in enumerate(inputs):
        base = float(len(text))
        data.append(
            SimpleNamespace(
                index=index,
                embedding=[base + float(d) for d in range(dim)],
            )
        )
    return SimpleNamespace(data=data)


def _install_litellm_stub(monkeypatch, dim: int = 3):
    """Install a fake litellm module and return the mock aembedding callable."""
    calls: list[dict[str, Any]] = []

    async def _aembedding(**kwargs):
        calls.append(kwargs)
        return _make_embedding_response(kwargs["input"], dim)

    module = type(sys)("litellm")
    setattr(module, "aembedding", _aembedding)
    monkeypatch.setitem(sys.modules, "litellm", module)
    return calls


@pytest.fixture(autouse=True)
def _reset_cache():
    reset_embedding_provider_cache()
    yield
    reset_embedding_provider_cache()


@pytest.mark.asyncio
async def test_litellm_provider_embed_query(monkeypatch):
    """embed_query should return a single vector through litellm.aembedding."""
    _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(
        model_name="openai/text-embedding-3-small", batch_size=2, dimensions=3
    )
    result = await provider.embed_query("hello world")
    assert len(result) == 3
    assert all(isinstance(v, float) for v in result)


@pytest.mark.asyncio
async def test_litellm_provider_embed_documents(monkeypatch):
    """embed_documents should return vectors for each input text."""
    _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(
        model_name="openai/text-embedding-3-small", batch_size=2, dimensions=3
    )
    texts = ["first doc", "second doc", "third doc"]
    result = await provider.embed_documents(texts)
    assert len(result) == 3
    assert all(len(v) == 3 for v in result)


@pytest.mark.asyncio
async def test_litellm_provider_empty_input(monkeypatch):
    """embed_documents with empty list should return empty list."""
    _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(dimensions=3)
    result = await provider.embed_documents([])
    assert result == []


@pytest.mark.asyncio
async def test_litellm_provider_batching(monkeypatch):
    """Provider should split inputs into batches of batch_size."""
    calls = _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(
        model_name="openai/text-embedding-3-small", batch_size=2, dimensions=3
    )
    texts = ["a", "b", "c", "d", "e"]
    result = await provider.embed_documents(texts)

    assert len(result) == 5
    assert len(calls) == 3  # 2 + 2 + 1


@pytest.mark.asyncio
async def test_litellm_provider_api_key_forwarded(monkeypatch):
    """api_key should be passed to litellm.aembedding when set."""
    calls = _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(
        model_name="openai/text-embedding-3-small",
        api_key="sk-test-key",
        dimensions=3,
    )
    await provider.embed_query("test")
    assert calls[0]["api_key"] == "sk-test-key"


@pytest.mark.asyncio
async def test_litellm_provider_api_key_omitted_when_none(monkeypatch):
    """api_key should not appear in kwargs when not set."""
    calls = _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(model_name="openai/text-embedding-3-small", dimensions=3)
    await provider.embed_query("test")
    assert "api_key" not in calls[0]


@pytest.mark.asyncio
async def test_litellm_provider_api_base_forwarded(monkeypatch):
    """api_base should be passed to litellm.aembedding when configured."""
    calls = _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(
        model_name="openai/local-embedding-model",
        api_base="http://127.0.0.1:8080/v1",
        dimensions=3,
    )

    await provider.embed_query("test")

    assert calls[0]["api_base"] == "http://127.0.0.1:8080/v1"


@pytest.mark.asyncio
async def test_litellm_provider_api_base_omitted_when_none(monkeypatch):
    """api_base should not override LiteLLM's endpoint resolution when unset."""
    calls = _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(dimensions=3)

    await provider.embed_query("test")

    assert "api_base" not in calls[0]


def test_litellm_provider_identity_key_ignores_api_base():
    """Endpoint routing is not part of Basic Memory's persisted vector identity."""
    default_endpoint = LiteLLMEmbeddingProvider(dimensions=3)
    custom_endpoint = LiteLLMEmbeddingProvider(
        dimensions=3,
        api_base="http://127.0.0.1:8080/v1",
    )

    assert default_endpoint.identity_key() == (
        "openai/text-embedding-3-small:3:document_input_type=-:"
        "query_input_type=-:forward_dimensions=true"
    )
    assert custom_endpoint.identity_key() == default_endpoint.identity_key()
    assert "api_base" not in custom_endpoint.identity_key()
    assert "127.0.0.1" not in custom_endpoint.identity_key()


@pytest.mark.asyncio
async def test_litellm_provider_drop_params_always_set(monkeypatch):
    """drop_params=True should always be in the call kwargs."""
    calls = _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(dimensions=3)
    await provider.embed_query("test")
    assert calls[0]["drop_params"] is True


@pytest.mark.asyncio
async def test_litellm_provider_forwards_configured_dimensions(monkeypatch):
    """Configured output dimensions should be sent to LiteLLM."""
    calls = _install_litellm_stub(monkeypatch, dim=4)
    provider = LiteLLMEmbeddingProvider(
        model_name="openai/text-embedding-3-small",
        dimensions=4,
    )

    await provider.embed_query("test")

    assert calls[0]["dimensions"] == 4


@pytest.mark.asyncio
async def test_litellm_provider_forwards_dimensions_when_explicitly_enabled(monkeypatch):
    """Arbitrary Azure/OpenAI deployments can opt in to provider-side dimensions."""
    calls = _install_litellm_stub(monkeypatch, dim=768)
    provider = LiteLLMEmbeddingProvider(
        model_name="azure/basic-memory-embedding",
        dimensions=768,
        forward_dimensions=True,
    )

    await provider.embed_query("test")

    assert calls[0]["dimensions"] == 768


@pytest.mark.asyncio
async def test_litellm_provider_uses_cohere_document_and_query_input_types(monkeypatch):
    """Cohere v3 embeddings require different input_type values per embedding role."""
    calls = _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(
        model_name="cohere/embed-english-v3.0",
        batch_size=2,
        dimensions=3,
    )

    await provider.embed_documents(["indexed passage"])
    await provider.embed_query("retrieval query")

    assert calls[0]["input_type"] == "search_document"
    assert calls[1]["input_type"] == "search_query"


@pytest.mark.asyncio
async def test_litellm_provider_does_not_forward_dimensions_to_cohere_v3(monkeypatch):
    """Cohere v3 uses configured dimensions only for schema validation."""
    calls = _install_litellm_stub(monkeypatch, dim=1024)
    provider = LiteLLMEmbeddingProvider(
        model_name="cohere/embed-english-v3.0",
        dimensions=1024,
    )

    await provider.embed_documents(["indexed passage"])

    assert "dimensions" not in calls[0]
    assert calls[0]["input_type"] == "search_document"


@pytest.mark.asyncio
async def test_litellm_provider_uses_explicit_document_and_query_input_types(monkeypatch):
    """Explicit input_type overrides should support asymmetric providers beyond Cohere."""
    calls = _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(
        model_name="nvidia_nim/nvidia/embed-qa-4",
        batch_size=2,
        dimensions=3,
        document_input_type="passage",
        query_input_type="query",
    )

    await provider.embed_documents(["indexed passage"])
    await provider.embed_query("retrieval query")

    assert calls[0]["input_type"] == "passage"
    assert calls[1]["input_type"] == "query"


@pytest.mark.asyncio
async def test_litellm_provider_dimension_mismatch_raises_error(monkeypatch):
    """Provider should fail fast when response dimensions differ from configured."""
    _install_litellm_stub(monkeypatch, dim=3)
    provider = LiteLLMEmbeddingProvider(dimensions=5)
    with pytest.raises(RuntimeError, match="3-dimensional vectors"):
        await provider.embed_documents(["test text"])


@pytest.mark.asyncio
async def test_litellm_provider_missing_dependency_raises_actionable_error(monkeypatch):
    """Missing litellm package should raise SemanticDependenciesMissingError."""
    monkeypatch.setitem(sys.modules, "litellm", None)

    provider = LiteLLMEmbeddingProvider(model_name="openai/text-embedding-3-small")
    with pytest.raises(SemanticDependenciesMissingError):
        await provider.embed_query("test")


@pytest.mark.asyncio
async def test_litellm_provider_sets_production_mode_before_import(monkeypatch):
    """Unset LiteLLM mode should not let LiteLLM import load cwd .env files."""
    monkeypatch.delitem(sys.modules, "litellm", raising=False)
    monkeypatch.delenv("LITELLM_MODE", raising=False)
    observed_modes: list[str | None] = []

    async def _aembedding(**kwargs):
        return _make_embedding_response(kwargs["input"])

    def _observing_import(name: str) -> ModuleType:
        assert name == "litellm"
        observed_modes.append(os.environ.get("LITELLM_MODE"))
        module = ModuleType("litellm")
        setattr(module, "aembedding", _aembedding)
        return module

    monkeypatch.setattr("basic_memory.repository.litellm_provider.import_module", _observing_import)

    provider = LiteLLMEmbeddingProvider(dimensions=3)
    await provider.embed_query("test")

    assert observed_modes == ["PRODUCTION"]
    assert os.environ["LITELLM_MODE"] == "PRODUCTION"


@pytest.mark.asyncio
async def test_litellm_provider_preserves_explicit_litellm_mode(monkeypatch):
    """An explicit LiteLLM mode should stay under the caller's control."""
    monkeypatch.setenv("LITELLM_MODE", "CUSTOM")
    _install_litellm_stub(monkeypatch)

    provider = LiteLLMEmbeddingProvider(dimensions=3)
    await provider.embed_query("test")

    assert os.environ["LITELLM_MODE"] == "CUSTOM"


@pytest.mark.asyncio
async def test_litellm_provider_output_ordering(monkeypatch):
    """Vectors should be returned in the same order as input texts.

    The mock builds vectors as ``[len(text), len(text)+1, len(text)+2]`` per
    input, then the provider L2-normalizes them. Reconstruct the expected
    normalized vectors and assert positional match — this catches both
    ordering regressions and normalization regressions in one go.
    """
    _install_litellm_stub(monkeypatch)
    provider = LiteLLMEmbeddingProvider(dimensions=3, batch_size=2)
    texts = ["short", "a longer text here"]
    result = await provider.embed_documents(texts)

    def _expected(text: str) -> list[float]:
        base = float(len(text))
        raw = [base + float(d) for d in range(3)]
        norm = math.sqrt(sum(x * x for x in raw))
        return [x / norm for x in raw]

    assert result[0] == pytest.approx(_expected("short"))
    assert result[1] == pytest.approx(_expected("a longer text here"))


def test_factory_selects_litellm_provider():
    """Factory should select LiteLLMEmbeddingProvider for litellm config with default batch_size=64."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="openai/text-embedding-3-small",
    )
    provider = create_embedding_provider(config)
    assert isinstance(provider, LiteLLMEmbeddingProvider)
    assert provider.model_name == "openai/text-embedding-3-small"
    assert provider.batch_size == 64


def test_factory_forwards_explicit_litellm_batch_size():
    """Factory should forward explicit semantic_embedding_batch_size to LiteLLMEmbeddingProvider (#2156)."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="openai/text-embedding-3-small",
        semantic_embedding_batch_size=24,
    )
    provider = create_embedding_provider(config)
    assert isinstance(provider, LiteLLMEmbeddingProvider)
    assert provider.batch_size == 24


def test_factory_maps_default_model_for_litellm():
    """Factory should remap bge-small-en-v1.5 default to openai/text-embedding-3-small."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="bge-small-en-v1.5",
    )
    provider = create_embedding_provider(config)
    assert isinstance(provider, LiteLLMEmbeddingProvider)
    assert provider.model_name == "openai/text-embedding-3-small"


@pytest.mark.asyncio
async def test_factory_forwards_litellm_api_base(monkeypatch):
    """Factory should pass the configured custom endpoint to LiteLLM calls."""
    calls = _install_litellm_stub(monkeypatch)
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="openai/local-embedding-model",
        semantic_embedding_api_base="http://127.0.0.1:8080/v1",
        semantic_embedding_dimensions=3,
    )

    provider = create_embedding_provider(config)
    assert isinstance(provider, LiteLLMEmbeddingProvider)
    await provider.embed_query("test")

    assert calls[0]["api_base"] == "http://127.0.0.1:8080/v1"


@pytest.mark.asyncio
async def test_factory_forwards_litellm_api_key(monkeypatch):
    """Factory should pass configured LiteLLM API keys without requiring env vars."""
    calls = _install_litellm_stub(monkeypatch)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="openai/local-embedding-model",
        semantic_embedding_api_key="config-key",
        semantic_embedding_dimensions=3,
    )

    provider = create_embedding_provider(config)
    assert isinstance(provider, LiteLLMEmbeddingProvider)
    await provider.embed_query("test")

    assert calls[0]["api_key"] == "config-key"


@pytest.mark.asyncio
async def test_factory_omits_litellm_api_key_when_unset(monkeypatch):
    """Unset config should preserve LiteLLM's environment credential resolution."""
    calls = _install_litellm_stub(monkeypatch)
    monkeypatch.setenv("OPENAI_API_KEY", "env-key")
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="openai/text-embedding-3-small",
        semantic_embedding_dimensions=3,
    )

    provider = create_embedding_provider(config)
    assert isinstance(provider, LiteLLMEmbeddingProvider)
    await provider.embed_query("test")

    assert "api_key" not in calls[0]


def test_factory_cache_separates_litellm_api_bases_without_exposing_endpoint():
    """Endpoint routing should separate cached providers without leaking raw URLs."""
    shared_config = {
        "env": "test",
        "projects": {"test": "/tmp/basic-memory-test"},
        "default_project": "test",
        "semantic_embedding_provider": "litellm",
        "semantic_embedding_model": "openai/text-embedding-3-small",
    }
    first_config = BasicMemoryConfig(
        **shared_config,
        semantic_embedding_api_base="http://token@example.test/v1",
    )
    second_config = BasicMemoryConfig(
        **shared_config,
        semantic_embedding_api_base="http://other-token@example.test/v1",
    )
    first_provider = create_embedding_provider(first_config)
    second_provider = create_embedding_provider(second_config)

    assert first_provider is not second_provider
    first_cache_key = repr(embedding_provider_factory_module._provider_cache_key(first_config))
    assert "token@example.test" not in first_cache_key
    assert "api_base" not in first_cache_key


def test_factory_cache_separates_litellm_api_keys_without_exposing_secret():
    """Configured key routing should separate cached providers without leaking keys."""
    shared_config = {
        "env": "test",
        "projects": {"test": "/tmp/basic-memory-test"},
        "default_project": "test",
        "semantic_embedding_provider": "litellm",
        "semantic_embedding_model": "openai/text-embedding-3-small",
    }
    first_config = BasicMemoryConfig(
        **shared_config,
        semantic_embedding_api_key="first-secret-key",
    )
    second_config = BasicMemoryConfig(
        **shared_config,
        semantic_embedding_api_key="second-secret-key",
    )
    first_provider = create_embedding_provider(first_config)
    second_provider = create_embedding_provider(second_config)

    assert first_provider is not second_provider
    first_cache_key = repr(embedding_provider_factory_module._provider_cache_key(first_config))
    second_cache_key = repr(embedding_provider_factory_module._provider_cache_key(second_config))
    assert "first-secret-key" not in first_cache_key
    assert "second-secret-key" not in second_cache_key


def test_factory_forwards_litellm_document_and_query_input_types():
    """Factory should pass role-specific LiteLLM input_type config to the provider."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="nvidia_nim/nvidia/embed-qa-4",
        semantic_embedding_dimensions=1024,
        semantic_embedding_document_input_type="passage",
        semantic_embedding_query_input_type="query",
    )
    provider = create_embedding_provider(config)

    assert isinstance(provider, LiteLLMEmbeddingProvider)
    assert provider.dimensions == 1024
    assert provider.document_input_type == "passage"
    assert provider.query_input_type == "query"


def test_factory_forwards_litellm_dimension_forwarding_flag():
    """Factory should pass explicit LiteLLM dimension forwarding config to the provider."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="azure/basic-memory-embedding",
        semantic_embedding_dimensions=768,
        semantic_embedding_forward_dimensions=True,
    )
    provider = create_embedding_provider(config)

    assert isinstance(provider, LiteLLMEmbeddingProvider)
    assert provider.forward_dimensions is True


def test_factory_requires_litellm_dimensions_for_custom_models():
    """Custom LiteLLM models need explicit dimensions before vector tables are created."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_model="cohere/embed-english-v3.0",
    )

    with pytest.raises(ValueError, match="semantic_embedding_dimensions"):
        create_embedding_provider(config)


def test_factory_forwards_semantic_embedding_timeout():
    """Configured embedding timeout should reach the LiteLLM provider."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test": "/tmp/basic-memory-test"},
        default_project="test",
        semantic_embedding_provider="litellm",
        semantic_embedding_timeout=7.5,
    )

    provider = create_embedding_provider(config)

    assert isinstance(provider, LiteLLMEmbeddingProvider)
    assert provider._timeout == 7.5


def test_factory_cache_separates_semantic_embedding_timeouts():
    """Configs differing only in timeout need distinct provider instances."""
    shared_config = {
        "env": "test",
        "projects": {"test": "/tmp/basic-memory-test"},
        "default_project": "test",
        "semantic_embedding_provider": "litellm",
    }

    fast = create_embedding_provider(
        BasicMemoryConfig(**shared_config, semantic_embedding_timeout=5.0)
    )
    slow = create_embedding_provider(
        BasicMemoryConfig(**shared_config, semantic_embedding_timeout=45.0)
    )

    assert fast is not slow


def test_semantic_embedding_timeout_defaults_to_30_seconds():
    config = BasicMemoryConfig(env="test", projects={"test": "/tmp/basic-memory-test"})
    assert config.semantic_embedding_timeout == 30.0


@pytest.mark.parametrize("timeout", [0, -1.0])
def test_semantic_embedding_timeout_must_be_positive(timeout):
    with pytest.raises(ValidationError, match="semantic_embedding_timeout"):
        BasicMemoryConfig(
            env="test",
            projects={"test": "/tmp/basic-memory-test"},
            semantic_embedding_timeout=timeout,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["embed_query", "embed_documents"])
async def test_litellm_provider_classifies_refused_connection(
    closed_local_base_url: str, method: str
):
    """A refused connection to the embedding endpoint should become a typed transient error."""
    litellm = pytest.importorskip("litellm")
    # voyage/ routes through LiteLLM's own HTTP client, which makes one attempt;
    # openai/ routes go through the OpenAI SDK and retry with backoff first.
    provider = LiteLLMEmbeddingProvider(
        model_name="voyage/voyage-4-large",
        dimensions=3,
        api_key="test-key",
        api_base=closed_local_base_url,
        timeout=5.0,
    )

    with pytest.raises(SemanticEmbeddingTransientError, match="voyage/voyage-4-large") as caught:
        if method == "embed_query":
            await provider.embed_query("offline query")
        else:
            await provider.embed_documents(["offline document"])

    assert isinstance(caught.value.__cause__, litellm.APIConnectionError)


@pytest.mark.asyncio
@pytest.mark.parametrize("embedding_error_endpoint", [429, 500, 503], indirect=True)
async def test_litellm_provider_classifies_transient_status_codes(embedding_error_endpoint: str):
    """Rate limits and 5xx from a real endpoint should become a typed transient error."""
    pytest.importorskip("litellm")
    provider = LiteLLMEmbeddingProvider(
        dimensions=3, api_key="test-key", api_base=embedding_error_endpoint
    )

    with pytest.raises(SemanticEmbeddingTransientError, match="text-embedding-3-small"):
        await provider.embed_query("offline query")


@pytest.mark.asyncio
@pytest.mark.parametrize("embedding_error_endpoint", [400], indirect=True)
async def test_litellm_provider_passes_through_non_transient_errors(
    embedding_error_endpoint: str,
):
    """Permanent provider errors such as bad requests should not be marked retryable."""
    litellm = pytest.importorskip("litellm")
    provider = LiteLLMEmbeddingProvider(
        dimensions=3, api_key="test-key", api_base=embedding_error_endpoint
    )

    with pytest.raises(litellm.BadRequestError):
        await provider.embed_query("query")


def test_runtime_log_attrs():
    """runtime_log_attrs should return batch_size and concurrency."""
    provider = LiteLLMEmbeddingProvider(batch_size=32, request_concurrency=8)
    attrs = provider.runtime_log_attrs()
    assert attrs["provider_batch_size"] == 32
    assert attrs["request_concurrency"] == 8


@pytest.mark.asyncio
async def test_litellm_provider_l2_normalizes_output_vectors(monkeypatch):
    """Returned vectors must be unit-normalized regardless of backend output.

    sqlite_search_repository maps L2 distance to cosine similarity via
    ``1 - L²/2``, which is correct only for unit norm. Several backends
    routed through LiteLLM (Cohere, Vertex, Bedrock) do not return
    normalized vectors, so the provider must normalize at its boundary.
    """

    async def _aembedding(**kwargs):
        # Raw vector with norm ~3.74 — must be normalized to unit length.
        data = [
            SimpleNamespace(index=i, embedding=[1.0, 2.0, 3.0]) for i in range(len(kwargs["input"]))
        ]
        return SimpleNamespace(data=data)

    module = type(sys)("litellm")
    setattr(module, "aembedding", _aembedding)
    monkeypatch.setitem(sys.modules, "litellm", module)

    provider = LiteLLMEmbeddingProvider(dimensions=3)
    result = await provider.embed_documents(["some text"])

    assert len(result) == 1
    norm = math.sqrt(sum(x * x for x in result[0]))
    assert abs(norm - 1.0) < 1e-6, f"Expected unit norm, got {norm}"


@pytest.mark.asyncio
async def test_litellm_provider_zero_vector_does_not_raise(monkeypatch):
    """A zero vector from the backend must pass through without a division error."""

    async def _aembedding(**kwargs):
        data = [
            SimpleNamespace(index=i, embedding=[0.0, 0.0, 0.0]) for i in range(len(kwargs["input"]))
        ]
        return SimpleNamespace(data=data)

    module = type(sys)("litellm")
    setattr(module, "aembedding", _aembedding)
    monkeypatch.setitem(sys.modules, "litellm", module)

    provider = LiteLLMEmbeddingProvider(dimensions=3)
    result = await provider.embed_documents(["zero vector"])

    assert result == [[0.0, 0.0, 0.0]]


@pytest.mark.asyncio
async def test_litellm_provider_accepts_dict_response_items(monkeypatch):
    """LiteLLM providers may return embedding data as dict items."""

    async def _aembedding(**kwargs):
        data = [{"index": i, "embedding": [1.0, 0.0, 0.0]} for i in range(len(kwargs["input"]))]
        return SimpleNamespace(data=data)

    module = type(sys)("litellm")
    setattr(module, "aembedding", _aembedding)
    monkeypatch.setitem(sys.modules, "litellm", module)

    provider = LiteLLMEmbeddingProvider(dimensions=3)
    result = await provider.embed_documents(["first", "second"])

    assert result == [[1.0, 0.0, 0.0], [1.0, 0.0, 0.0]]


@pytest.mark.asyncio
async def test_litellm_provider_duplicate_index_raises_error(monkeypatch):
    """A backend returning duplicate indexes is malformed and must fail fast."""

    async def _aembedding(**kwargs):
        # Both items claim index 0 — ambiguous response.
        data = [
            SimpleNamespace(index=0, embedding=[1.0, 0.0, 0.0]),
            SimpleNamespace(index=0, embedding=[0.0, 1.0, 0.0]),
        ]
        return SimpleNamespace(data=data)

    module = type(sys)("litellm")
    setattr(module, "aembedding", _aembedding)
    monkeypatch.setitem(sys.modules, "litellm", module)

    provider = LiteLLMEmbeddingProvider(dimensions=3)
    with pytest.raises(RuntimeError, match="duplicate vector indexes"):
        await provider.embed_documents(["a", "b"])


def _install_litellm_rejection_stub(
    monkeypatch: pytest.MonkeyPatch,
    error_class: str,
    message: str,
) -> tuple[Any, list[dict[str, Any]]]:
    """Install a fake ``litellm`` module whose ``aembedding`` raises one error class.

    litellm ships as an optional extra (``pyproject [project.optional-dependencies].litellm``)
    that CI does not install, so the real classes are unavailable here and the existing
    ``importorskip('litellm')`` tests skip. The fake module exposes the names ``_embed``
    catches, with ``ContextWindowExceededError`` subclassing ``BadRequestError`` as the
    real SDK does, so the classification stays hermetic instead of mocked at the provider.
    """
    calls: list[dict[str, Any]] = []

    class BadRequestError(Exception):
        pass

    class ContextWindowExceededError(BadRequestError):
        pass

    classes: dict[str, type[Exception]] = {"BadRequestError": BadRequestError}
    classes["ContextWindowExceededError"] = ContextWindowExceededError
    for name in (
        "Timeout",
        "APIConnectionError",
        "RateLimitError",
        "BadGatewayError",
        "ServiceUnavailableError",
        "InternalServerError",
    ):
        classes[name] = type(name, (Exception,), {})

    async def aembedding(**kwargs: Any) -> Any:
        calls.append(kwargs)
        raise classes[error_class](message)

    module = ModuleType("litellm")
    for name, exception_class in classes.items():
        setattr(module, name, exception_class)
    setattr(module, "aembedding", aembedding)
    monkeypatch.setitem(sys.modules, "litellm", module)
    return module, calls


@pytest.mark.asyncio
async def test_litellm_provider_classifies_input_length_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A context-length rejection becomes the typed error the batch isolator splits."""
    litellm, calls = _install_litellm_rejection_stub(
        monkeypatch,
        "ContextWindowExceededError",
        "This model's maximum context length is 512 tokens",
    )
    provider = LiteLLMEmbeddingProvider(model_name="openai/text-embedding-3-small", dimensions=3)

    with pytest.raises(SemanticEmbeddingInputTooLongError, match="too long") as caught:
        await provider.embed_documents(["long document"])

    assert isinstance(caught.value.__cause__, litellm.ContextWindowExceededError)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_litellm_provider_does_not_treat_dimensions_rejection_as_overflow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `dimensions` 400 says "exceeds the maximum" but is not an input-length failure.

    Classifying it as an overflow would split and retry valid inputs and hide a real
    configuration error behind rows that stay pending.
    """
    litellm, calls = _install_litellm_rejection_stub(
        monkeypatch, "BadRequestError", "requested dimensions exceeds the maximum supported value"
    )
    provider = LiteLLMEmbeddingProvider(model_name="openai/text-embedding-3-small", dimensions=3)

    with pytest.raises(litellm.BadRequestError, match="exceeds the maximum supported value"):
        await provider.embed_documents(["document"])

    assert len(calls) == 1


@pytest.mark.asyncio
async def test_litellm_provider_re_raises_unrelated_bad_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bad request that is not about length must keep failing as the original error."""
    litellm, calls = _install_litellm_rejection_stub(
        monkeypatch, "BadRequestError", "Invalid value for 'dimensions'"
    )
    provider = LiteLLMEmbeddingProvider(model_name="openai/text-embedding-3-small", dimensions=3)

    with pytest.raises(litellm.BadRequestError, match="Invalid value"):
        await provider.embed_documents(["document"])

    assert len(calls) == 1
