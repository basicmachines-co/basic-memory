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
    assert "score" not in observation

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
        {"mode": "semantic"},
        {"mode": "hybrid", "query": "  "},
        {"mode": "hybrid", "query": "cache", "cursor": "semantic|1"},
        {"mode": "hybrid", "query": "cache", "cursor": "hybrid|-1"},
        {"mode": "literal", "cursor": "hybrid|1"},
        {"mode": "semantic", "query": "cache", "cursor": "semantic|10001"},
        {"since": "garbage"},
    ],
)
def test_reject_bad_filters(fields):
    with pytest.raises(ValueError):
        ObservationQuery.model_validate(fields)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["semantic", "hybrid"])
async def test_ranked_observation_pages(client, test_project, monkeypatch, mode):
    """More similar but out-of-scope facts must not crowd out either eligible fact."""
    from basic_memory.mcp.tools import bm_write
    from basic_memory.repository.fastembed_provider import FastEmbedEmbeddingProvider

    async def embed_query(self, text):
        return [1.0] + [0.0] * (self.dimensions - 1)

    async def embed_documents(self, texts):
        # Give two paraphrases distinct, high similarity. All distractors score higher.
        vectors = []
        for text in texts:
            if "Switch instances" in text:
                x = 0.98
            elif "Reuse resources" in text:
                x = 0.94
            elif "keywordonly" in text:
                x = -1.0
            else:
                x = 1.0
            vectors.append([x, (1 - x * x) ** 0.5] + [0.0] * (self.dimensions - 2))
        return vectors

    monkeypatch.setattr(FastEmbedEmbeddingProvider, "embed_query", embed_query)
    monkeypatch.setattr(FastEmbedEmbeddingProvider, "embed_documents", embed_documents)
    project = test_project.name
    await bm_write(
        project=project,
        directory="other",
        title="Budget",
        content="- [decision] @effective:2025-01-01 savings #ops #team",
    )
    await bm_write(
        project=project,
        directory="work",
        title="Budget",
        content="""- [decision] @effective:2025-01-01 Switch instances #ops #team
- [decision] @effective:2025-01-01 Reuse resources #ops #team
- [decision] @effective:2025-01-01 savings #ops
- [decision] @effective:2030-01-01 savings #ops #team
- [task] @effective:2025-01-01 savings #ops #team
- [decision] keywordonly
""",
    )

    async def ranked(**options):
        result = await bm_observations(
            project=project,
            query="savings",
            mode=mode,
            categories=["decision"],
            tags=["ops", "team"],
            time_kind="effective",
            valid_at="2026-07-27",
            limit=1,
            output_format="json",
            **options,
        )
        assert isinstance(result, dict)
        return result

    first = await ranked(path="work", since="7d")
    [hit] = first["observations"]
    assert hit["content"].startswith("Switch instances")
    assert first["next_cursor"]
    second = await ranked(path="work", since="7d", cursor=first["next_cursor"])
    [other] = second["observations"]
    assert other["content"].startswith("Reuse resources")
    assert hit["score"] > other["score"]
    assert second["next_cursor"] is None
    note = hit["entity_external_id"]
    assert (await ranked(identifier=note))["observations"] == [hit]
    assert (await ranked(identifier=note, until=hit["created_at"]))["observations"] == []
    assert (await ranked(identifier=note, since=hit["created_at"]))["observations"] == [hit]
    text = await bm_observations(project=project, query="savings", mode=mode, identifier=note)
    assert "score=" in text and f"entity_external_id={note}" in text

    # Simulate reaching the deep-page guard without seeding 10,000 observations.
    monkeypatch.setattr(ObservationQuery, "max_rank_offset", 0)
    capped = await ranked(path="work")
    assert capped["next_cursor"] is None
    assert capped["truncated"] is True

    # A lexical match below the vector floor only survives in hybrid mode.
    lexical = await bm_observations(
        project=project, query="keywordonly", mode=mode, identifier=note
    )
    assert ("keywordonly" in lexical) == (mode == "hybrid")
