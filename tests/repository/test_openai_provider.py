"""Tests for OpenAIEmbeddingProvider and embedding provider factory."""

import asyncio
import builtins
import math
import sys
from types import SimpleNamespace

import openai
import pytest

from tests.repository.conftest import FakeEmbeddingEndpoint

from basic_memory.config import BasicMemoryConfig
import basic_memory.repository.embedding_provider_factory as embedding_provider_factory_module
from basic_memory.repository.embedding_provider_factory import (
    _provider_cache_key,
    configured_embedding_provider_identity,
    create_embedding_provider,
    reset_embedding_provider_cache,
)
from basic_memory.repository.embedding_provider import (
    embedding_provider_identity,
    unit_normalized,
)
from basic_memory.repository.fastembed_provider import FastEmbedEmbeddingProvider
from basic_memory.repository.openai_provider import OpenAIEmbeddingProvider
from basic_memory.repository.prefixing_provider import PrefixingEmbeddingProvider
from basic_memory.repository.semantic_errors import (
    SemanticDependenciesMissingError,
    SemanticEmbeddingInputTooLongError,
    SemanticEmbeddingTransientError,
)


class _StubEmbeddingsApi:
    def __init__(self):
        self.calls: list[tuple[str, list[str]]] = []

    async def create(self, *, model: str, input: list[str]):
        self.calls.append((model, input))
        vectors = []
        for index, value in enumerate(input):
            base = float(len(value))
            vectors.append(SimpleNamespace(index=index, embedding=[base, base + 1.0, base + 2.0]))
        return SimpleNamespace(data=vectors)


class _StubAsyncOpenAI:
    init_count = 0

    def __init__(self, *, api_key: str, base_url=None, timeout=30.0):
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout
        self.embeddings = _StubEmbeddingsApi()
        _StubAsyncOpenAI.init_count += 1


class _ConcurrentEmbeddingsApi:
    def __init__(self):
        self.calls: list[tuple[str, list[str]]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def create(self, *, model: str, input: list[str]):
        self.calls.append((model, input))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(0.05)
            vectors = []
            for index, value in enumerate(input):
                base = float(len(value))
                vectors.append(
                    SimpleNamespace(index=index, embedding=[base, base + 1.0, base + 2.0])
                )
            return SimpleNamespace(data=vectors)
        finally:
            self.in_flight -= 1


class _MalformedEmbeddingsApi:
    async def create(self, *, model: str, input: list[str]):
        return SimpleNamespace(data=[SimpleNamespace(index=0, embedding=[1.0, 2.0, 3.0])])


@pytest.fixture(autouse=True)
def _reset_embedding_provider_cache_fixture():
    reset_embedding_provider_cache()
    yield
    reset_embedding_provider_cache()


@pytest.mark.asyncio
async def test_openai_provider_lazy_loads_and_reuses_client(monkeypatch):
    """Provider should instantiate AsyncOpenAI lazily and reuse a single client."""
    module = type(sys)("openai")
    setattr(module, "AsyncOpenAI", _StubAsyncOpenAI)
    monkeypatch.setitem(sys.modules, "openai", module)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    _StubAsyncOpenAI.init_count = 0

    provider = OpenAIEmbeddingProvider(
        model_name="text-embedding-3-small", batch_size=2, dimensions=3
    )
    assert provider._client is None

    first = await provider.embed_query("auth query")
    second = await provider.embed_documents(["queue task", "relation sync"])

    assert _StubAsyncOpenAI.init_count == 1
    assert provider._client is not None
    assert len(first) == 3
    assert len(second) == 2
    assert len(second[0]) == 3


@pytest.mark.asyncio
async def test_openai_provider_returns_unit_vectors(monkeypatch):
    """OpenAI-compatible endpoints may return unnormalized vectors; search needs unit ones.

    Reported against Volcengine Ark in #1862; fix first proposed by @MbappeWU in #1869.
    """
    module = type(sys)("openai")
    setattr(module, "AsyncOpenAI", _StubAsyncOpenAI)
    monkeypatch.setitem(sys.modules, "openai", module)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    provider = OpenAIEmbeddingProvider(model_name="doubao-embedding", dimensions=3)

    vectors = await provider.embed_documents(["three", "eleven chars"])

    # The stub returns [n, n+1, n+2] for an n-character input: far from unit length.
    for vector in vectors:
        assert math.isclose(math.sqrt(sum(value * value for value in vector)), 1.0)
    assert vectors[0][0] < vectors[0][1] < vectors[0][2]


@pytest.mark.asyncio
async def test_openai_provider_dimension_mismatch_raises_error(monkeypatch):
    """Provider should fail fast when response dimensions differ from configured dimensions."""
    module = type(sys)("openai")
    setattr(module, "AsyncOpenAI", _StubAsyncOpenAI)
    monkeypatch.setitem(sys.modules, "openai", module)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    provider = OpenAIEmbeddingProvider(dimensions=2)
    with pytest.raises(RuntimeError, match="3-dimensional vectors"):
        await provider.embed_documents(["semantic note"])


@pytest.mark.asyncio
async def test_openai_provider_missing_dependency_raises_actionable_error(monkeypatch):
    """Missing openai package should raise SemanticDependenciesMissingError."""
    monkeypatch.delitem(sys.modules, "openai", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    original_import = builtins.__import__

    def _raising_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "openai":
            raise ImportError("openai not installed")
        return original_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _raising_import)

    provider = OpenAIEmbeddingProvider(model_name="text-embedding-3-small")
    with pytest.raises(SemanticDependenciesMissingError) as error:
        await provider.embed_query("test")

    assert "pip install -U basic-memory" in str(error.value)


@pytest.mark.asyncio
async def test_openai_provider_missing_api_key_raises_error(monkeypatch):
    """OPENAI_API_KEY is required unless api_key is passed explicitly."""
    module = type(sys)("openai")
    setattr(module, "AsyncOpenAI", _StubAsyncOpenAI)
    monkeypatch.setitem(sys.modules, "openai", module)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    provider = OpenAIEmbeddingProvider(model_name="text-embedding-3-small")
    with pytest.raises(SemanticDependenciesMissingError) as error:
        await provider.embed_query("test")

    assert "OPENAI_API_KEY" in str(error.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("embedding_error_endpoint", "sdk_error"),
    [
        (429, openai.RateLimitError),
        (500, openai.InternalServerError),
        (503, openai.InternalServerError),
    ],
    indirect=["embedding_error_endpoint"],
)
async def test_openai_provider_classifies_transient_errors(
    embedding_error_endpoint: str, sdk_error: type[openai.APIStatusError]
):
    """Rate limits and 5xx from a real endpoint should become a typed transient error."""
    provider = OpenAIEmbeddingProvider(
        model_name="text-embedding-3-small",
        dimensions=3,
        api_key="test-key",
        base_url=embedding_error_endpoint,
    )

    with pytest.raises(SemanticEmbeddingTransientError, match="text-embedding-3-small") as caught:
        await provider.embed_query("offline query")

    assert isinstance(caught.value.__cause__, sdk_error)


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"max_input_chars": 10}], indirect=True)
async def test_openai_provider_classifies_input_length_rejection(
    fake_embedding_endpoint: FakeEmbeddingEndpoint,
):
    """A real endpoint 400 about context length becomes the typed overflow error."""
    provider = OpenAIEmbeddingProvider(
        dimensions=4,
        api_key="test-key",
        base_url=fake_embedding_endpoint.base_url,
    )

    with pytest.raises(SemanticEmbeddingInputTooLongError, match="too long") as caught:
        await provider.embed_documents(["a document longer than ten characters"])

    assert isinstance(caught.value.__cause__, openai.BadRequestError)
    assert len(fake_embedding_endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("fake_embedding_endpoint", [{"mode": "bad_request"}], indirect=True)
async def test_openai_provider_re_raises_unrelated_bad_request(
    fake_embedding_endpoint: FakeEmbeddingEndpoint,
):
    """A 400 that is not about length must keep failing as the original SDK error."""
    provider = OpenAIEmbeddingProvider(
        dimensions=4,
        api_key="test-key",
        base_url=fake_embedding_endpoint.base_url,
    )

    with pytest.raises(openai.BadRequestError, match="Invalid value"):
        await provider.embed_documents(["document"])

    assert len(fake_embedding_endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("embedding_error_endpoint", [400], indirect=True)
async def test_openai_provider_passes_through_non_transient_errors(embedding_error_endpoint: str):
    """Permanent errors such as bad requests should not be marked retryable."""
    provider = OpenAIEmbeddingProvider(
        dimensions=3, api_key="test-key", base_url=embedding_error_endpoint
    )

    with pytest.raises(openai.BadRequestError):
        await provider.embed_query("query")


def test_embedding_provider_factory_selects_fastembed_by_default():
    """Factory should select fastembed when provider is configured as fastembed."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
    )
    provider = create_embedding_provider(config)
    assert isinstance(provider, FastEmbedEmbeddingProvider)


def test_embedding_provider_factory_selects_openai_and_applies_default_model():
    """Factory should map local default model to OpenAI default when provider is openai."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
        semantic_embedding_model="bge-small-en-v1.5",
    )
    provider = create_embedding_provider(config)
    assert isinstance(provider, OpenAIEmbeddingProvider)
    assert provider.model_name == "text-embedding-3-small"


def test_embedding_provider_factory_forwards_openai_api_configuration():
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
        semantic_embedding_api_base="https://embedding.example/v1",
        semantic_embedding_api_key="test-key",
        semantic_embedding_timeout=12.5,
    )

    provider = create_embedding_provider(config)

    assert isinstance(provider, OpenAIEmbeddingProvider)
    assert provider._base_url == "https://embedding.example/v1"
    assert provider._api_key == "test-key"
    assert provider._timeout == 12.5


@pytest.mark.parametrize(
    ("api_base", "identity"),
    [
        (None, "text-embedding-3-small:1536"),
        ("https://api.openai.com/v1", "text-embedding-3-small:1536"),
        ("https://ark.example/api/v3", "text-embedding-3-small:1536:unit-normalized"),
    ],
)
def test_openai_identity_changes_only_for_custom_endpoints(api_base, identity, monkeypatch):
    """Custom endpoints may hold unnormalized vectors; a new identity re-embeds them (#1862).

    api.openai.com always returned unit vectors, so its stored vectors keep their identity.
    """
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
        semantic_embedding_api_base=api_base,
        semantic_embedding_api_key="test-key",
    )

    provider = create_embedding_provider(config)

    assert embedding_provider_identity(provider) == identity
    assert configured_embedding_provider_identity(config) == (f"OpenAIEmbeddingProvider:{identity}")


def test_openai_identity_follows_an_endpoint_set_by_environment(monkeypatch):
    """The SDK reads OPENAI_BASE_URL when no api_base is configured; so must the identity."""
    monkeypatch.setenv("OPENAI_BASE_URL", "https://ark.example/api/v3")
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
        semantic_embedding_api_key="test-key",
    )

    provider = create_embedding_provider(config)

    identity = "text-embedding-3-small:1536:unit-normalized"
    assert embedding_provider_identity(provider) == identity
    assert configured_embedding_provider_identity(config) == f"OpenAIEmbeddingProvider:{identity}"


def test_embedding_provider_factory_separates_openai_api_cache_keys():
    base = dict(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
        semantic_embedding_api_base="https://one.example/v1",
        semantic_embedding_api_key="test-key",
    )

    first = _provider_cache_key(BasicMemoryConfig(**base))
    second = _provider_cache_key(
        BasicMemoryConfig(**{**base, "semantic_embedding_api_base": "https://two.example/v1"})
    )
    third = _provider_cache_key(
        BasicMemoryConfig(**{**base, "semantic_embedding_api_key": "other-key"})
    )

    assert first != second
    assert first != third


def test_embedding_provider_factory_rejects_unknown_provider():
    """Factory should fail fast for unsupported provider names."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="unknown-provider",
    )
    with pytest.raises(ValueError):
        create_embedding_provider(config)


def test_embedding_provider_factory_passes_custom_dimensions_to_fastembed():
    """Factory should forward semantic_embedding_dimensions to FastEmbed provider."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_dimensions=768,
    )
    provider = create_embedding_provider(config)
    assert isinstance(provider, FastEmbedEmbeddingProvider)
    assert provider.dimensions == 768


def test_embedding_provider_factory_passes_custom_dimensions_to_openai():
    """Factory should forward semantic_embedding_dimensions to OpenAI provider."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
        semantic_embedding_dimensions=3072,
    )
    provider = create_embedding_provider(config)
    assert isinstance(provider, OpenAIEmbeddingProvider)
    assert provider.dimensions == 3072


def test_embedding_provider_factory_uses_provider_defaults_when_dimensions_not_set():
    """Factory should use provider defaults (384/1536) when dimensions is None."""
    fastembed_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
    )
    fastembed_provider = create_embedding_provider(fastembed_config)
    assert isinstance(fastembed_provider, FastEmbedEmbeddingProvider)
    assert fastembed_provider.dimensions == 384
    assert fastembed_provider.batch_size == 2

    openai_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
    )
    openai_provider = create_embedding_provider(openai_config)
    assert isinstance(openai_provider, OpenAIEmbeddingProvider)
    assert openai_provider.dimensions == 1536
    assert openai_provider.batch_size == 64


def test_embedding_provider_factory_forwards_explicit_batch_size_override():
    """Explicit semantic_embedding_batch_size should override provider defaults (#2156)."""
    openai_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
        semantic_embedding_batch_size=16,
    )
    openai_provider = create_embedding_provider(openai_config)
    assert isinstance(openai_provider, OpenAIEmbeddingProvider)
    assert openai_provider.batch_size == 16

    fastembed_config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_batch_size=32,
    )
    fastembed_provider = create_embedding_provider(fastembed_config)
    assert isinstance(fastembed_provider, FastEmbedEmbeddingProvider)
    assert fastembed_provider.batch_size == 32


def test_embedding_provider_factory_forwards_fastembed_runtime_knobs():
    """Factory should forward FastEmbed runtime tuning config fields."""
    reset_embedding_provider_cache()
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_cache_dir="/tmp/fastembed-cache",
        semantic_embedding_threads=3,
        semantic_embedding_parallel=2,
    )
    provider = create_embedding_provider(config)
    assert isinstance(provider, FastEmbedEmbeddingProvider)
    assert provider.cache_dir == "/tmp/fastembed-cache"
    assert provider.threads == 3
    assert provider.parallel == 2


def test_embedding_provider_factory_uses_default_cache_dir_when_unset(config_home, monkeypatch):
    """Factory should pass the data-dir-relative default when cache_dir is None.

    Legacy configs that carry an explicit ``semantic_embedding_cache_dir: null``
    must still get a user-writable cache path rather than letting FastEmbed fall
    back to ``<tmp>/fastembed_cache``. See #741.
    """
    monkeypatch.delenv("BASIC_MEMORY_CONFIG_DIR", raising=False)
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    reset_embedding_provider_cache()

    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": str(config_home / "project")},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_cache_dir=None,
    )

    provider = create_embedding_provider(config)
    assert isinstance(provider, FastEmbedEmbeddingProvider)
    expected = str(config_home / ".basic-memory" / "fastembed_cache")
    assert provider.cache_dir == expected


def test_embedding_provider_factory_cache_key_reflects_resolved_cache_dir(
    config_home, tmp_path, monkeypatch
):
    """Changing FASTEMBED_CACHE_PATH must yield a distinct cached provider.

    The provider cache key uses the *resolved* cache dir rather than the raw
    (nullable) config field, so env-driven path changes invalidate the cache
    instead of silently returning a stale provider pointing at the old path.
    """
    monkeypatch.delenv("BASIC_MEMORY_CONFIG_DIR", raising=False)
    monkeypatch.delenv("FASTEMBED_CACHE_PATH", raising=False)
    reset_embedding_provider_cache()

    base_kwargs = dict(
        env="test",
        projects={"test-project": str(config_home / "project")},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_cache_dir=None,
    )

    provider_a = create_embedding_provider(BasicMemoryConfig(**base_kwargs))
    assert isinstance(provider_a, FastEmbedEmbeddingProvider)

    monkeypatch.setenv("FASTEMBED_CACHE_PATH", str(tmp_path / "alt-cache"))
    provider_b = create_embedding_provider(BasicMemoryConfig(**base_kwargs))

    assert isinstance(provider_b, FastEmbedEmbeddingProvider)
    assert provider_b is not provider_a
    assert provider_a.cache_dir == str(config_home / ".basic-memory" / "fastembed_cache")
    assert provider_b.cache_dir == str(tmp_path / "alt-cache")


def test_fastembed_provider_reports_runtime_log_attrs():
    """FastEmbed should expose the resolved runtime knobs for batch startup logs."""
    provider = FastEmbedEmbeddingProvider(batch_size=128, threads=4, parallel=2)

    assert provider.runtime_log_attrs() == {
        "provider_batch_size": 128,
        "threads": 4,
        "configured_parallel": 2,
        "effective_parallel": 2,
    }


def test_openai_provider_reports_runtime_log_attrs():
    """OpenAI provider should expose API batch fan-out settings for startup logs."""
    provider = OpenAIEmbeddingProvider(batch_size=32, request_concurrency=6)

    assert provider.runtime_log_attrs() == {
        "provider_batch_size": 32,
        "request_concurrency": 6,
    }


def test_embedding_provider_factory_auto_tunes_fastembed_runtime_knobs_from_cpu_budget(
    pin_cpu_budget,
):
    """Unset FastEmbed runtime knobs should resolve from available CPU budget."""
    pin_cpu_budget(8)

    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=None,
        semantic_embedding_parallel=None,
    )

    provider = create_embedding_provider(config)

    assert isinstance(provider, FastEmbedEmbeddingProvider)
    assert provider.threads == 6
    assert provider.parallel == 1


def test_embedding_provider_factory_auto_tuning_caps_large_cpu_budgets(pin_cpu_budget):
    """Large workers should still leave some headroom and stop at the thread cap."""
    pin_cpu_budget(16)

    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=None,
        semantic_embedding_parallel=None,
    )

    provider = create_embedding_provider(config)

    assert isinstance(provider, FastEmbedEmbeddingProvider)
    assert provider.threads == 8
    assert provider.parallel == 1


def test_embedding_provider_factory_auto_tuning_stays_conservative_on_small_cpu_budget(
    pin_cpu_budget,
):
    """Small workers should not get an oversized FastEmbed runtime footprint."""
    pin_cpu_budget(2)

    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=None,
        semantic_embedding_parallel=None,
    )

    provider = create_embedding_provider(config)

    assert isinstance(provider, FastEmbedEmbeddingProvider)
    assert provider.threads == 2
    assert provider.parallel == 1


def test_embedding_provider_factory_auto_tunes_without_process_cpu_count(monkeypatch):
    """Auto-tuning must land on the same knobs when only os.cpu_count() exists.

    ``os.process_cpu_count`` is new in Python 3.13, so on 3.12 the factory always
    takes the ``os.cpu_count()`` fallback. Deleting the attribute reproduces that
    runtime on newer interpreters, where the branch is otherwise unreachable, and
    asserts 3.12 resolves the identical 8-CPU budget as the preferred API does.
    """
    monkeypatch.delattr(embedding_provider_factory_module.os, "process_cpu_count", raising=False)
    monkeypatch.setattr(embedding_provider_factory_module.os, "cpu_count", lambda: 8)

    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=None,
        semantic_embedding_parallel=None,
    )

    provider = create_embedding_provider(config)

    assert isinstance(provider, FastEmbedEmbeddingProvider)
    assert provider.threads == 6
    assert provider.parallel == 1


def test_embedding_provider_factory_leaves_knobs_unset_when_cpu_budget_is_unknown(monkeypatch):
    """An unreported CPU budget must leave FastEmbed on its own runtime defaults."""
    monkeypatch.delattr(embedding_provider_factory_module.os, "process_cpu_count", raising=False)
    monkeypatch.setattr(embedding_provider_factory_module.os, "cpu_count", lambda: None)

    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=None,
        semantic_embedding_parallel=None,
    )

    provider = create_embedding_provider(config)

    assert isinstance(provider, FastEmbedEmbeddingProvider)
    assert provider.threads is None
    assert provider.parallel is None


def test_embedding_provider_factory_reuses_provider_for_same_cache_key():
    """Factory should reuse the same provider instance for identical config values."""
    config_a = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=2,
    )
    config_b = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=2,
    )

    provider_a = create_embedding_provider(config_a)
    provider_b = create_embedding_provider(config_b)

    assert provider_a is provider_b


def test_embedding_provider_factory_reuses_auto_tuned_provider_for_same_cpu_budget(pin_cpu_budget):
    """Auto-tuned FastEmbed providers should still reuse the process cache."""
    pin_cpu_budget(8)

    config_a = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=None,
        semantic_embedding_parallel=None,
    )
    config_b = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=None,
        semantic_embedding_parallel=None,
    )

    provider_a = create_embedding_provider(config_a)
    provider_b = create_embedding_provider(config_b)

    assert provider_a is provider_b


@pytest.mark.asyncio
async def test_openai_provider_runs_batches_concurrently_and_preserves_output_order(monkeypatch):
    """Concurrent request fan-out should keep batch order stable."""

    shared_api = _ConcurrentEmbeddingsApi()

    class _ConcurrentAsyncOpenAI:
        def __init__(self, *, api_key: str, base_url=None, timeout=30.0):
            self.embeddings = shared_api

    module = type(sys)("openai")
    setattr(module, "AsyncOpenAI", _ConcurrentAsyncOpenAI)
    monkeypatch.setitem(sys.modules, "openai", module)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    provider = OpenAIEmbeddingProvider(
        model_name="text-embedding-3-small",
        batch_size=2,
        request_concurrency=2,
        dimensions=3,
    )

    vectors = await provider.embed_documents(["a", "bbbb", "ccc", "dd"])

    assert shared_api.max_in_flight >= 2
    assert vectors == [
        unit_normalized([1.0, 2.0, 3.0]),
        unit_normalized([4.0, 5.0, 6.0]),
        unit_normalized([3.0, 4.0, 5.0]),
        unit_normalized([2.0, 3.0, 4.0]),
    ]


@pytest.mark.asyncio
async def test_openai_provider_fails_fast_on_malformed_concurrent_batch(monkeypatch):
    """Missing batch indexes should still raise even when requests run concurrently."""

    class _MalformedAsyncOpenAI:
        def __init__(self, *, api_key: str, base_url=None, timeout=30.0):
            self.embeddings = _MalformedEmbeddingsApi()

    module = type(sys)("openai")
    setattr(module, "AsyncOpenAI", _MalformedAsyncOpenAI)
    monkeypatch.setitem(sys.modules, "openai", module)
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    provider = OpenAIEmbeddingProvider(batch_size=2, request_concurrency=2, dimensions=3)
    with pytest.raises(RuntimeError, match="missing expected vector index"):
        await provider.embed_documents(["one", "two", "three", "four"])


def test_embedding_provider_factory_creates_new_provider_for_different_cache_key():
    """Factory should create distinct providers when model-identity fields differ."""
    config_a = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_model="bge-small-en-v1.5",
    )
    config_b = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_model="some-other-model",
    )

    provider_a = create_embedding_provider(config_a)
    provider_b = create_embedding_provider(config_b)

    assert provider_a is not provider_b


def test_embedding_provider_factory_wraps_provider_when_prefixes_are_configured():
    """Factory should apply literal prefixes independently of provider backend."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_document_prefix="title: none | text: ",
        semantic_embedding_query_prefix="task: search result | query: ",
    )

    provider = create_embedding_provider(config)

    assert isinstance(provider, PrefixingEmbeddingProvider)
    assert isinstance(provider.provider, FastEmbedEmbeddingProvider)
    assert provider.document_prefix == "title: none | text: "
    assert provider.query_prefix == "task: search result | query: "


def test_embedding_provider_factory_reuses_provider_for_same_prefixes():
    """Prefix fields participate in the process-local provider cache key."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_document_prefix="doc: ",
        semantic_embedding_query_prefix="query: ",
    )

    provider_a = create_embedding_provider(config)
    provider_b = create_embedding_provider(config)

    assert provider_a is provider_b


def test_embedding_provider_factory_separates_cache_for_different_prefixes():
    """Changing literal prefixes should not reuse a stale cached provider."""
    shared_config = {
        "env": "test",
        "projects": {"test-project": "/tmp/basic-memory-test"},
        "default_project": "test-project",
        "semantic_embedding_provider": "fastembed",
        "semantic_embedding_query_prefix": "query: ",
    }
    first_config = BasicMemoryConfig(
        **shared_config,
        semantic_embedding_document_prefix="doc: ",
    )
    second_config = BasicMemoryConfig(
        **shared_config,
        semantic_embedding_document_prefix="document: ",
    )

    first_provider = create_embedding_provider(first_config)
    second_provider = create_embedding_provider(second_config)

    assert first_provider is not second_provider


def test_embedding_provider_factory_reuses_provider_when_only_thread_knobs_differ():
    """Thread/parallel knobs tune ONNX execution, not model identity (#872).

    A different CPU-derived thread count must not invalidate the process-wide
    provider cache and reload the model. Two configs that differ only in the
    FastEmbed thread/parallel knobs must return the exact same provider instance.
    """
    config_a = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=2,
        semantic_embedding_parallel=1,
    )
    config_b = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=4,
        semantic_embedding_parallel=2,
    )

    provider_a = create_embedding_provider(config_a)
    provider_b = create_embedding_provider(config_b)

    assert provider_a is provider_b


def test_embedding_provider_factory_reuses_provider_when_cpu_budget_drifts(pin_cpu_budget):
    """A drifting CPU budget between calls must not reload the model (#872).

    Simulates a container/cgroup where the auto-tuned thread count changes between
    two calls. Before the fix, this produced a fresh cache key and reloaded the
    ~2.3GB ONNX model; now the cached singleton is reused.
    """
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
        semantic_embedding_threads=None,
        semantic_embedding_parallel=None,
    )

    pin_cpu_budget(8)
    provider_first = create_embedding_provider(config)

    # CPU budget shrinks (e.g. cgroup throttling) → auto-tuned thread count changes.
    pin_cpu_budget(4)
    provider_second = create_embedding_provider(config)

    assert provider_first is provider_second


def test_embedding_provider_factory_forwards_openai_request_concurrency():
    """Factory should forward provider request concurrency for API-backed batching."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="openai",
        semantic_embedding_request_concurrency=6,
    )

    provider = create_embedding_provider(config)
    assert isinstance(provider, OpenAIEmbeddingProvider)
    assert provider.request_concurrency == 6


def test_embedding_provider_factory_reset_clears_cache():
    """Cache reset helper should force provider recreation for the same config."""
    config = BasicMemoryConfig(
        env="test",
        projects={"test-project": "/tmp/basic-memory-test"},
        default_project="test-project",
        semantic_embedding_provider="fastembed",
    )

    provider_first = create_embedding_provider(config)
    reset_embedding_provider_cache()
    provider_second = create_embedding_provider(config)

    assert provider_first is not provider_second
