"""A note.changed event goes out only after the write's cached reads are retired (#2248).

A subscriber that reads a note the moment its event arrives must get the revision the
event names, not an older one the read cache still holds.
"""

from __future__ import annotations

from typing import Any, Protocol

import anyio
import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from basic_memory.index.note_content_materialization import drain_pending_materializations
from basic_memory.models import Project
from basic_memory.read_cache.redis import RedisReadCache
from basic_memory.runtime.note_change_feed import open_note_change_feed

pytestmark = pytest.mark.redis


class CachedApp(Protocol):
    """Structural type for the cached_app fixture."""

    app: FastAPI
    cache: RedisReadCache


@pytest.mark.asyncio
async def test_a_read_on_the_event_returns_the_revision_it_names(
    cached_app: CachedApp, client: AsyncClient, test_project: Project
) -> None:
    project_url = f"/v2/projects/{test_project.external_id}"
    created = await client.post(
        f"{project_url}/knowledge/entities",
        json={"title": "Followed", "directory": "board", "content": "# Followed\n\nRevision A."},
    )
    assert created.status_code == 202, created.text
    await drain_pending_materializations()
    note_url = f"{project_url}/knowledge/entities/{created.json()['external_id']}"

    # Warm the cache with revision A.
    for _ in range(2):
        warm = await client.get(note_url)
    assert warm.headers["x-redis-cache"] == "HIT"
    assert "Revision A." in warm.json()["content"]

    read_on_event: dict[str, Any] = {}
    async with open_note_change_feed() as batches, batches, anyio.create_task_group() as tg:

        async def read_when_the_event_arrives() -> None:
            batch = await batches.receive()
            # Read before anything else runs, as a subscriber reacting to the event.
            read_on_event["db_checksum"] = batch[-1].db_checksum
            read_on_event["note"] = (await client.get(note_url)).json()

        tg.start_soon(read_when_the_event_arrives)
        written = await client.patch(
            note_url, json={"operation": "append", "content": "\n\nRevision B."}
        )
        assert written.status_code == 202, written.text

    assert "Revision B." in read_on_event["note"]["content"]
    assert read_on_event["note"]["db_checksum"] == read_on_event["db_checksum"]
