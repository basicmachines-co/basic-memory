"""Real Redis fixtures for read-cache integration tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Generator
from dataclasses import dataclass
from uuid import uuid4

import pytest
import pytest_asyncio
from redis.asyncio import Redis

from fastapi import FastAPI, Request

from basic_memory.deps.read_cache import get_read_cache
from basic_memory.read_cache.redis import RedisReadCache, create_redis_read_cache_client
from basic_memory.read_cache.routes import ReadCacheScope


@dataclass(frozen=True, slots=True)
class RedisCacheHarness:
    """One isolated Redis prefix and the client that owns it."""

    cache: RedisReadCache
    client: Redis
    namespace: str
    prefix: str


@pytest_asyncio.fixture
async def redis_cache(redis_url: str) -> AsyncGenerator[RedisCacheHarness]:
    """Yield an isolated cache over the suite's real Redis server."""
    prefix = f"bm:test:read:{uuid4().hex}"
    namespace = f"tenant-{uuid4().hex}"
    # Container scheduling can make the first async handshake exceed the
    # production cache's intentionally tight timeout. Behavioral timeout tests
    # construct their own 50ms clients, so keep this shared harness stable.
    client = create_redis_read_cache_client(redis_url, socket_timeout=1.0)
    cache = RedisReadCache(
        client=client,
        namespace=namespace,
        prefix=prefix,
    )
    try:
        await client.ping()
        yield RedisCacheHarness(
            cache=cache,
            client=client,
            namespace=namespace,
            prefix=prefix,
        )
    finally:
        keys = [key async for key in client.scan_iter(match=f"{prefix}:*")]
        if keys:
            await client.delete(*keys)
        await client.aclose()


@dataclass(frozen=True, slots=True)
class CachedApp:
    """The integration app serving reads from, and invalidating, one real Redis cache."""

    app: FastAPI
    cache: RedisReadCache


# Test-only header naming the caller, so per-user isolation is observable. A managed
# host derives the user from authentication instead.
TEST_USER_HEADER = "x-test-user"


@pytest.fixture
def cached_app(app: FastAPI, redis_cache: RedisCacheHarness) -> Generator[CachedApp]:
    """Serve cached reads from the real Redis harness and invalidate it on writes."""

    async def resolve_scope(request: Request) -> ReadCacheScope:
        return ReadCacheScope(
            cache=redis_cache.cache,
            user_key=request.headers.get(TEST_USER_HEADER, ""),
        )

    previous_resolver = getattr(app.state, "read_cache_scope_resolver", None)
    app.state.read_cache_scope_resolver = resolve_scope
    app.dependency_overrides[get_read_cache] = lambda: redis_cache.cache
    try:
        yield CachedApp(app=app, cache=redis_cache.cache)
    finally:
        app.state.read_cache_scope_resolver = previous_resolver
        app.dependency_overrides.pop(get_read_cache, None)
