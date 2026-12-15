"""Shared fixtures for repository-layer tests."""

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator, Callable

import pytest
import pytest_asyncio


@pytest.fixture
def pin_cpu_budget(monkeypatch: pytest.MonkeyPatch) -> Callable[[int], None]:
    """Return a helper that pins the CPU budget the embedding factory observes.

    ``_available_cpu_count`` prefers ``os.process_cpu_count`` and falls back to
    ``os.cpu_count``. Both are pinned to the same value, so callers assert on the
    resolved budget rather than on which API reported it.

    Constraint: ``os.process_cpu_count`` is new in Python 3.13 and
    ``monkeypatch.setattr`` refuses to set an attribute that does not exist, so
    3.12 needs ``raising=False``. Creating it there is deliberate - it keeps the
    preferred branch under test on every supported interpreter, and monkeypatch
    deletes an attribute it created during teardown, so ``os`` is restored either
    way. The genuine 3.12 fallback is covered separately by the tests that delete
    ``os.process_cpu_count``.
    """

    def pin(cpu_count: int) -> None:
        monkeypatch.setattr(os, "process_cpu_count", lambda: cpu_count, raising=False)
        monkeypatch.setattr(os, "cpu_count", lambda: cpu_count)

    return pin


@pytest_asyncio.fixture
async def embedding_error_endpoint(request: pytest.FixtureRequest) -> AsyncIterator[str]:
    """Serve one HTTP error status on localhost and yield an OpenAI-style base URL.

    Parametrize indirectly with a status code or a (status, message) pair.
    The SDKs parse the real response and raise their own exception classes.

    Constraint: the OpenAI SDK retries 429 and 5xx with backoff. The
    ``x-should-retry: false`` header turns that off so each test makes one request.
    """
    status, message = (
        request.param
        if isinstance(request.param, tuple)
        else (request.param, "embedding endpoint failure")
    )
    body = json.dumps({"error": {"message": message, "type": "server_error"}}).encode()

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(
            (
                f"HTTP/1.1 {status} Error\r\n"
                "Content-Type: application/json\r\n"
                "x-should-retry: false\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
            + body
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield f"http://127.0.0.1:{port}/v1"


@pytest.fixture
def closed_local_base_url() -> str:
    """Return a localhost base URL with no listener, so connections are refused."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return f"http://127.0.0.1:{port}/v1"
