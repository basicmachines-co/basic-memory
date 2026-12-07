"""MCP Events over stdio: real `basic-memory mcp` processes emit note.changed (#2244).

Each server runs as a subprocess, as a local editor integration would start it, with no
auth provider. With the default in-memory log a process serves only its own emits. With
`mcp_events_redis_url` set, every process shares one log: an event emitted by the
process that wrote the note reaches a push stream held open on another process, and a
cursor taken before a restart still reads what was emitted while the reader was gone.
"""

import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp_events import EventsClientExtension, poll_events_mcp, subscribe_events

from basic_memory.mcp.events import NOTE_CHANGED

ARGUMENTS = {"project": "main"}


def server(tmp_path: Path, **env: str) -> Client[Any]:
    """A client for a fresh `basic-memory mcp` process over one shared home."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    transport = StdioTransport(
        command=sys.executable,
        args=["-m", "basic_memory.cli.main", "mcp", "--transport", "stdio"],
        env={
            "HOME": str(home),
            "BASIC_MEMORY_HOME": str(home / "basic-memory"),
            "BASIC_MEMORY_CONFIG_DIR": str(tmp_path / "config"),
            "BASIC_MEMORY_AUTO_UPDATE": "false",
            **env,
        },
    )
    return Client(transport, extensions=[EventsClientExtension()])


async def write(client: Client[Any], identifier: str) -> None:
    await client.call_tool(
        "bm_write", {"identifier": identifier, "content": f"# {identifier}", **ARGUMENTS}
    )


async def first_pushed(client: Client[Any], cursor: str | None, received: list[Any]) -> None:
    """Hold a push stream from `cursor` until one event arrives."""
    async for event in subscribe_events(
        client, NOTE_CHANGED, ARGUMENTS, cursor=cursor, delivery="push"
    ):
        received.append(event)
        return


async def poll_until(client: Client[Any], cursor: str | None, count: int) -> tuple[list[Any], Any]:
    """Poll from `cursor` until `count` events arrive; return them and the first result."""
    events: list[Any] = []
    first = None
    while len(events) < count:
        result = await poll_events_mcp(client, NOTE_CHANGED, ARGUMENTS, cursor=cursor)
        first = first or result
        events.extend(result.events)
        cursor = result.cursor
        if len(events) < count:
            await anyio.sleep(0.05)
    return events, first


@pytest.mark.asyncio
async def test_stdio_server_pushes_and_polls_note_changed(tmp_path: Path) -> None:
    received: list[Any] = []

    with anyio.fail_after(60):
        async with server(tmp_path, BASIC_MEMORY_MCP_EVENTS_POLL_INTERVAL_MS="1000") as client:
            start = await poll_events_mcp(client, NOTE_CHANGED, ARGUMENTS)
            async with anyio.create_task_group() as tg:
                tg.start_soon(first_pushed, client, start.cursor, received)
                await write(client, "notes/stdio.md")
            polled, _ = await poll_until(client, start.cursor, 1)

    [pushed] = received
    assert pushed.data["file_path"] == "notes/stdio.md"
    assert pushed.data["operation"] == "created"
    assert [event.event_id for event in polled] == [pushed.event_id]
    assert start.next_poll_ms == 1000


# --- Shared Redis log ---


@pytest.mark.asyncio
async def test_a_write_in_one_process_is_pushed_by_another(tmp_path: Path, redis_url: str):
    redis = {"BASIC_MEMORY_MCP_EVENTS_REDIS_URL": redis_url}
    received: list[Any] = []

    with anyio.fail_after(90):
        async with server(tmp_path, **redis) as subscriber:
            start = await poll_events_mcp(subscriber, NOTE_CHANGED, ARGUMENTS)
            async with anyio.create_task_group() as tg:
                tg.start_soon(first_pushed, subscriber, start.cursor, received)
                # The writer is a second process: its emit reaches the subscriber's
                # process only through Redis.
                async with server(tmp_path, **redis) as writer:
                    await write(writer, "notes/elsewhere.md")

    [pushed] = received
    assert pushed.data["file_path"] == "notes/elsewhere.md"
    assert pushed.event_id == f"{pushed.data['project_id']}:{pushed.data['position']}"


@pytest.mark.asyncio
async def test_a_cursor_resumes_across_a_restart(tmp_path: Path, redis_url: str):
    redis = {"BASIC_MEMORY_MCP_EVENTS_REDIS_URL": redis_url}

    with anyio.fail_after(120):
        async with server(tmp_path, **redis) as before:
            cursor = (await poll_events_mcp(before, NOTE_CHANGED, ARGUMENTS)).cursor

        # Nothing is subscribed while a writer process comes and goes.
        async with server(tmp_path, **redis) as writer:
            await write(writer, "notes/missed.md")

        async with server(tmp_path, **redis) as after:
            [missed], first = await poll_until(after, cursor, 1)

    assert missed.data["file_path"] == "notes/missed.md"
    # A Redis stream id from before the restart still names a place in the log.
    assert first.truncated is False
