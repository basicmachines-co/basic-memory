"""The optional remote stage only challenges a weak local leader."""

import asyncio
import json
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from basic_memory.config import BasicMemoryConfig
from basic_memory.embedding_models import MULTILINGUAL_MINILM_MODEL
from basic_memory.repository.jev_rerank_provider import JevRerankProvider
from basic_memory.repository.rerank_provider_factory import create_rerank_provider
from basic_memory.repository.search_reader import Reranking
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.semantic_errors import (
    RerankProviderContractError,
    RerankTransientError,
)
from tests.repository.test_hybrid_fusion import (
    HYBRID_QUERY,
    FakeFts,
    FakeRow,
    OfflineSemanticSearch,
    fake_vector_retrieval,
    vector_leg,
)


def test_gateway_requires_opt_in_and_external_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYDANTIC_AI_GATEWAY_API_KEY", raising=False)
    assert (
        create_rerank_provider(BasicMemoryConfig(reranker_provider="jev", reranker_enabled=False))
        is None
    )
    with pytest.raises(ValueError, match="jev-latest"):
        BasicMemoryConfig(reranker_enabled=True, reranker_provider="jev", reranker_model="other")
    with pytest.raises(ValueError, match="Gateway route"):
        BasicMemoryConfig(
            reranker_enabled=True,
            reranker_provider="jev",
            reranker_model="jev-latest",
            reranker_api_key="wrong",
        )
    config = BasicMemoryConfig(
        reranker_enabled=True, reranker_provider="jev", reranker_model="jev-latest"
    )
    with pytest.raises(ValueError, match="PYDANTIC_AI_GATEWAY_API_KEY"):
        create_rerank_provider(config)
    monkeypatch.setenv("PYDANTIC_AI_GATEWAY_API_KEY", "private-test-key")
    provider = create_rerank_provider(config)
    assert isinstance(provider, JevRerankProvider)
    assert "private-test-key" not in repr(provider) + repr(provider.runtime_log_attrs())


def response(probability: float) -> httpx.Response:
    return httpx.Response(
        200, json={"answers": {"relevance": {"probabilities": {"direct": probability}}}}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("leader,expected", [(0.05, [2, 1]), (0.049, [1, 2])])
async def test_only_hybrid_sends_local_leader_first(leader: float, expected: list[int]) -> None:
    provider = JevRerankProvider("test", 2)
    vector = replace(fake_vector_retrieval(), embedding_model=MULTILINGUAL_MINILM_MODEL)
    search = OfflineSemanticSearch(
        AsyncMock(), ProjectScope.single(1), FakeFts(), vector, Reranking(provider, 2, 2000)
    )
    rows = [
        FakeRow(id=1, title="Other", score=0.9),
        FakeRow(id=2, title="モデル選択", score=0.8, matched_chunk_text="文" * 2000),
        FakeRow(id=3, score=0.7),
    ]
    query = replace(HYBRID_QUERY, search_text="モデル選択")
    with (
        patch.object(search, "_vector_window", vector_leg(rows)),
        patch.object(
            httpx.AsyncClient, "post", side_effect=[response(leader), response(0.5)]
        ) as post,
    ):
        await search.vector_only(query, limit=1, offset=0)
        await search.hybrid(replace(query, search_text="東京"), limit=1, offset=0)
        post.assert_not_called()
        page = await search.hybrid(query, limit=2, offset=0)
    assert [row.id for row in page] == expected
    assert post.call_count == (1 if leader >= 0.05 else 2)
    payload = post.call_args_list[0].kwargs["json"]
    assert payload["model"] == "jev-latest"
    assert json.loads(payload["state"]) == {
        "title": "モデル選択",
        "query": "モデル選択",
        "passage": "文" * 1800,
    }


@pytest.mark.asyncio
async def test_single_hit_and_no_direct_answer() -> None:
    provider = JevRerankProvider("test", 1)
    assert await provider.rerank("query", ["one"]) == [0]
    with patch.object(httpx.AsyncClient, "post", side_effect=[response(0), response(0.49)]):
        assert await provider.rerank("query", ["one", "two"]) == [0, 0.49]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,error",
    [
        (httpx.Response(403, text="secret"), RerankProviderContractError),
        (response(1.1), RerankProviderContractError),
        (httpx.Response(429), RerankTransientError),
        (httpx.ConnectError("secret"), RerankTransientError),
    ],
)
async def test_failure_in_second_batch_is_sanitized(
    failure: httpx.Response | Exception, error: type[Exception]
) -> None:
    provider = JevRerankProvider("test", 1)
    with (
        patch.object(httpx.AsyncClient, "post", side_effect=[response(0), failure]),
        pytest.raises(error) as caught,
    ):
        await provider.rerank("query", ["one", "two"])
    assert "secret" not in str(caught.value)


@pytest.mark.asyncio
async def test_deadline_covers_the_entire_pass() -> None:
    provider = JevRerankProvider("test", 0.01)

    async def delayed(*args: object, **kwargs: object) -> None:
        await asyncio.sleep(2)

    with (
        patch.object(httpx.AsyncClient, "post", side_effect=delayed),
        pytest.raises(RerankTransientError, match="timed out"),
    ):
        await provider.rerank("query", ["one", "two"])


@pytest.mark.asyncio
async def test_gateway_transport_respects_longer_configured_timeout() -> None:
    provider = JevRerankProvider("test", 30)
    with patch.object(httpx.AsyncClient, "send", autospec=True, return_value=response(0.9)) as send:
        await provider.rerank("query", ["one", "two"])
    request = send.call_args.args[1]
    assert request.extensions["timeout"]["read"] == 30
