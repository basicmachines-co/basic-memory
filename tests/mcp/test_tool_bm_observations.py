"""Exercise recorded time and the authored temporal axis through MCP and QUERY."""

from datetime import UTC, datetime

import pytest
from basic_memory.mcp.tools import bm_observations, bm_read
from basic_memory.schemas import Entity as EntitySchema
from basic_memory.schemas.observations import ObservationQuery

BODY = """- [decision] @effective[2026-06-10,2026-07-27) Use Redis #storage
- [decision] @effective[2026-07-27,) Use Memcached #storage
- [decision] Keep a backup
- [task] @due:2026-07-27 Rotate keys
"""


@pytest.mark.asyncio
async def test_read_source_note_from_observation(client, test_project, entity_service):
    note, _ = await entity_service.create_or_update_entity(
        EntitySchema(title="Cache", note_type="note", directory="decisions", content=BODY)
    )
    project = test_project.name
    page = await bm_observations(project=project, query="Redis", output_format="json")
    assert isinstance(page, dict)
    [observation] = page["observations"]
    identifier = observation["entity_external_id"]
    assert identifier == note.external_id

    text = await bm_observations(project=project, query="Redis")
    assert isinstance(text, str)
    assert f"entity_external_id={identifier}" in text
    context = await bm_read(identifier=identifier, project=project)
    assert "Keep a backup" in context


@pytest.mark.asyncio
async def test_observation_timeline(client, test_project, entity_service):
    async def save(body):
        entity, _ = await entity_service.create_or_update_entity(
            EntitySchema(title="Cache", note_type="note", directory="decisions", content=body)
        )
        return entity

    note = await save(BODY)

    async def read(**filters):
        result = await bm_observations(project=test_project.name, output_format="json", **filters)
        assert isinstance(result, dict)
        return result["observations"]

    early = await read(identifier=note.external_id, valid_at="2026-07-26")
    assert len(early) == 1 and "Redis" in early[0]["content"]
    assert early[0]["temporal"][0]["source_text"] == "@effective[2026-06-10,2026-07-27)"
    assert early[0]["inferred"]
    assert (
        datetime.fromisoformat(early[0]["created_at"]).astimezone().date()
        == note.created_at.astimezone().date()
    )
    late = await read(
        path="decisions", valid_at="2026-07-27", time_kind="effective", tags=["storage"]
    )
    assert len(late) == 1 and "Memcached" in late[0]["content"]
    assert late[0]["temporal"][0]["valid_during"]["upper"] is None
    assert len(await read(valid_overlaps="[2026-07-26,2026-07-28)", categories=["decision"])) == 2
    assert len(await read(valid_at="2026-07-27", time_kind="due")) == 1
    assert not await read(valid_at="2026-07-27T00:00:00Z")
    assert not await read(path="other")
    assert not await read(until="2000-01-01", valid_at="2026-07-26")
    assert len(await read(since="7d", valid_at="2026-07-26")) == 1
    page = await bm_observations(project=test_project.name, output_format="json", limit=2)
    assert isinstance(page, dict) and page["next_cursor"]
    rest = await read(cursor=page["next_cursor"])
    assert len({f["content"] for f in page["observations"] + rest}) == 4
    updated = BODY.replace("2026-06-10", "2026-05-01") + "- [decision] Add disk\n"
    await save(updated)
    [same] = await read(valid_at="2026-05-12")
    assert same["created_at"] == early[0]["created_at"]
    [added] = await read(query="Add disk")
    assert not added["inferred"]
    assert datetime.fromisoformat(added["created_at"]) <= datetime.now(UTC)
    await save(updated.replace("Add disk", "Change disk"))
    assert not await read(query="Add disk")
    assert "Change disk" in await bm_observations(project=test_project.name, query="Change disk")


@pytest.mark.parametrize(
    "fields",
    [
        {"valid_at": "2026-07-27", "valid_overlaps": "[2025-01-01,)"},
        {"valid_at": ""},
        {"time_kind": "foo"},
        {"cursor": "bad"},
        {"since": "garbage"},
    ],
)
def test_reject_bad_filters(fields):
    with pytest.raises(ValueError):
        ObservationQuery.model_validate(fields)
