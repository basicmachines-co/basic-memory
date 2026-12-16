"""Metadata-only reads when the indexed note has no recoverable body."""

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.models import Entity, Observation


@pytest.mark.asyncio
async def test_missing_note_content_does_not_expose_the_graph(
    client: AsyncClient,
    v2_project_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    sample_entity: Entity,
) -> None:
    async with db.scoped_session(session_maker) as session:
        session.add(
            Observation(
                project_id=sample_entity.project_id,
                entity_id=sample_entity.id,
                content="Only the full read should return this observation",
            )
        )

    url = f"{v2_project_url}/knowledge/entities/{sample_entity.external_id}"
    full = await client.get(url)
    assert full.status_code == 200
    assert len(full.json()["observations"]) == 1

    response = await client.get(url, params={"include_content": "false"})
    assert response.status_code == 200
    metadata = response.json()
    assert metadata["title"] == sample_entity.title
    assert metadata["db_checksum"] is None
    assert metadata["content"] is None
    assert metadata["observations"] == []
    assert metadata["relations"] == []


@pytest.mark.asyncio
async def test_unknown_entity_has_no_metadata(client: AsyncClient, v2_project_url: str) -> None:
    missing_id = "00000000-0000-0000-0000-000000000000"
    response = await client.get(
        f"{v2_project_url}/knowledge/entities/{missing_id}", params={"include_content": "false"}
    )
    assert response.status_code == 404
