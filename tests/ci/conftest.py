"""Recorded HTTP responses for the `bm ci` tests.

`RecordedServer` serves fixed responses on localhost, so the GitHub API client and
the model provider run their real HTTP code against a base URL override, the same
way a Sprite reaches them through a gateway.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override

import pytest

FIXTURES = Path(__file__).parent / "fixtures"
GITHUB_FIXTURES = FIXTURES / "github"
RECORDED_REPO = "basicmachines-co/basic-memory"
RECORDED_PR = 2260
RECORDED_RUN = 48180813603


@dataclass(frozen=True)
class RecordedRequest:
    method: str
    path: str
    headers: dict[str, str]  # lowercased names
    body: bytes


@dataclass
class RecordedServer:
    """Routes are `METHOD path?query` -> JSON body; anything else answers 404."""

    routes: dict[str, bytes]
    url: str = ""
    requests: list[RecordedRequest] = field(default_factory=list)


def _handler(server: RecordedServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            server.requests.append(
                RecordedRequest(
                    self.command,
                    self.path,
                    {name.lower(): value for name, value in self.headers.items()},
                    body,
                )
            )
            payload = server.routes.get(f"{self.command} {self.path}")
            status = 200 if payload is not None else 404
            payload = payload if payload is not None else b'{"message": "Not Found"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _answer
        do_POST = _answer

        @override
        def log_message(self, format: str, *args: object) -> None:
            return

    return Handler


@pytest.fixture
def recorded_server() -> Iterator[RecordedServer]:
    server = RecordedServer(routes={})
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _handler(server))
    server.url = f"http://127.0.0.1:{httpd.server_address[1]}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


@pytest.fixture
def recorded_github(recorded_server: RecordedServer) -> RecordedServer:
    """GitHub API responses recorded from basic-memory PR #2260 and a Tests run."""
    pulls = f"/repos/{RECORDED_REPO}/pulls/{RECORDED_PR}"
    page = "?per_page=100&page=1"
    recorded_server.routes.update(
        {
            f"GET {pulls}": (GITHUB_FIXTURES / "pull.json").read_bytes(),
            f"GET {pulls}/files{page}": (GITHUB_FIXTURES / "pull-files.json").read_bytes(),
            f"GET {pulls}/commits{page}": (GITHUB_FIXTURES / "pull-commits.json").read_bytes(),
            f"GET /repos/{RECORDED_REPO}/actions/runs/{RECORDED_RUN}": (
                GITHUB_FIXTURES / "workflow-run.json"
            ).read_bytes(),
            **{
                f"GET /repos/{RECORDED_REPO}/issues/{number}": (
                    GITHUB_FIXTURES / f"issue-{number}.json"
                ).read_bytes()
                for number in (2256, 2258, 2259)
            },
        }
    )
    return recorded_server


def anthropic_json_response(output: dict[str, object]) -> bytes:
    """An Anthropic Messages API response carrying structured output as one text block."""
    return json.dumps(
        {
            "id": "msg_01",
            "type": "message",
            "role": "assistant",
            "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": json.dumps(output)}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 100, "output_tokens": 50},
        }
    ).encode()
