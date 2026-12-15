"""Shared fixtures for repository-layer tests."""

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import cast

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

    Parametrize indirectly with the status code. The provider SDKs parse the real
    response and raise their own exception classes, so tests exercise the same
    classification path a hosted outage would.

    Constraint: the OpenAI SDK retries 429 and 5xx with backoff. The
    ``x-should-retry: false`` header turns that off so each test makes one request.
    """
    status: int = request.param
    body = b'{"error": {"message": "embedding endpoint failure", "type": "server_error"}}'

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


def _bucket_vector(text: str) -> list[float]:
    """Return a deterministic unit vector for the same word buckets the stubs use."""
    normalized = text.lower()
    if any(token in normalized for token in ["auth", "token", "session", "login"]):
        return [1.0, 0.0, 0.0, 0.0]
    if any(token in normalized for token in ["schema", "migration", "database", "sql"]):
        return [0.0, 1.0, 0.0, 0.0]
    if any(token in normalized for token in ["queue", "worker", "async", "task"]):
        return [0.0, 0.0, 1.0, 0.0]
    return [0.0, 0.0, 0.0, 1.0]


@dataclass
class FakeEmbeddingEndpoint:
    """A scripted OpenAI-compatible embeddings endpoint on localhost.

    It stands in for the LiteLLM OpenAI-compatible endpoint: same request bodies, same
    HTTP statuses, same error payload shape, so a provider's classification runs through
    a real SDK round trip instead of a mocked client. Every request's ``input`` list is
    recorded exactly as it arrived, which is how tests prove that a split request still
    carries the document prefix and that no input is retried needlessly.
    """

    base_url: str
    requests: list[list[str]]
    max_input_chars: int
    mode: str


@pytest_asyncio.fixture
async def fake_embedding_endpoint(
    request: pytest.FixtureRequest,
) -> AsyncIterator[FakeEmbeddingEndpoint]:
    """Serve scripted embedding responses and yield the endpoint's recording handle.

    Parametrize indirectly with a dict of ``max_input_chars`` and ``mode``:
    ``context_length`` (the default) rejects any input longer than the budget the way a
    real model does, ``bad_request`` returns an unrelated 400, ``dimensions`` returns the
    400 an OpenAI-compatible endpoint sends for an unsupported ``dimensions`` value,
    ``rate_limit`` returns a 429, and ``ok`` always embeds.

    Constraint: the OpenAI SDK retries 429 and 5xx with backoff, so every error response
    carries ``x-should-retry: false`` and each case stays a single request.
    """
    settings: dict[str, object] = getattr(request, "param", None) or {}
    max_input_chars = int(cast(int, settings.get("max_input_chars", 10_000)))
    mode = str(settings.get("mode", "context_length"))
    requests: list[list[str]] = []

    def json_response(status: int, payload: dict[str, object]) -> bytes:
        body = json.dumps(payload).encode()
        return (
            f"HTTP/1.1 {status} Status\r\n"
            "Content-Type: application/json\r\n"
            "x-should-retry: false\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode() + body

    async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        header_blob = await reader.readuntil(b"\r\n\r\n")
        content_length = 0
        for header_line in header_blob.decode("latin-1").split("\r\n"):
            if header_line.lower().startswith("content-length:"):
                content_length = int(header_line.split(":", 1)[1])
        payload = json.loads(await reader.readexactly(content_length)) if content_length else {}
        raw_inputs = payload.get("input", [])
        inputs = (
            [raw_inputs] if isinstance(raw_inputs, str) else [str(value) for value in raw_inputs]
        )
        requests.append(inputs)

        if mode == "rate_limit":
            response = json_response(
                429, {"error": {"message": "Rate limit reached", "type": "rate_limit_error"}}
            )
        elif mode == "bad_request":
            response = json_response(
                400,
                {
                    "error": {
                        "message": "Invalid value for 'encoding_format'",
                        "type": "invalid_request_error",
                        "code": "invalid_value",
                    }
                },
            )
        elif mode == "dimensions":
            response = json_response(
                400,
                {
                    "error": {
                        "message": "requested dimensions exceeds the maximum supported value",
                        "type": "invalid_request_error",
                        "code": "invalid_value",
                    }
                },
            )
        elif mode == "context_length" and any(len(text) > max_input_chars for text in inputs):
            response = json_response(
                400,
                {
                    "error": {
                        "message": "This model's maximum context length is 512 tokens",
                        "type": "invalid_request_error",
                        "code": "context_length_exceeded",
                    }
                },
            )
        else:
            response = json_response(
                200,
                {
                    "object": "list",
                    "model": "text-embedding-3-small",
                    "data": [
                        {
                            "object": "embedding",
                            "index": index,
                            "embedding": _bucket_vector(text),
                        }
                        for index, text in enumerate(inputs)
                    ],
                    "usage": {"prompt_tokens": 1, "total_tokens": 1},
                },
            )

        writer.write(response)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(respond, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        yield FakeEmbeddingEndpoint(
            base_url=f"http://127.0.0.1:{port}/v1",
            requests=requests,
            max_input_chars=max_input_chars,
            mode=mode,
        )
