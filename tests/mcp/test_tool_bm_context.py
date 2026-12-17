"""bm_context: graph context from a note or pattern, routed like every bm_* tool (#1830).

These run the real ASGI stack through the shared `client` fixture.
"""

import json
from datetime import UTC, datetime
from typing import Any

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from basic_memory.indexing.batch_indexer import BatchIndexer
from basic_memory.mcp.server import mcp
from basic_memory.mcp.tools import bm_context, bm_move, bm_read, bm_write
from basic_memory.mcp.tools.context import (
    _compact_context_labels,
    _format_context_markdown,
    _format_entity_block,
)
from basic_memory.schemas.memory import (
    MAX_CONTEXT_DEPTH,
    ContextResult,
    EntitySummary,
    GraphContext,
    MemoryMetadata,
    ObservationSummary,
    RelationSummary,
)


async def _seed(project_name: str) -> None:
    await bm_write(
        title="Node A",
        directory="graph",
        content="# Node A\n\n- [fact] A starts the chain\n\n- links_to [[Node B]]",
        project=project_name,
    )
    await bm_write(
        title="Node B",
        directory="graph",
        content="# Node B\n\n- [fact] B is in the middle\n\n- links_to [[Node A]]",
        project=project_name,
    )


async def context_json(**arguments: Any) -> dict[str, Any]:
    result = await bm_context(**arguments)
    assert isinstance(result, dict)
    return result


@pytest.mark.asyncio
async def test_json_by_default_with_related_notes(client, test_project):
    await _seed(test_project.name)

    graph = await context_json(identifier="graph/node-a", project=test_project.name)

    (result,) = graph["results"]
    assert result["primary_result"]["title"] == "Node A"
    related_titles = {row.get("title") for row in result["related_results"]}
    assert "Node B" in related_titles


@pytest.mark.asyncio
async def test_explicit_project_keeps_the_identifier_a_path(client, test_project, caplog):
    # #1814: the first segment ("graph") was resolved as a project, logging a
    # client error on every call.
    await _seed(test_project.name)

    graph = await context_json(identifier="memory://graph/node-a", project=test_project.name)

    assert graph["results"][0]["primary_result"]["title"] == "Node A"
    assert "Project not found: 'graph'" not in caplog.text


@pytest.mark.asyncio
async def test_pattern_and_compact_text(client, test_project):
    await _seed(test_project.name)

    # #1812: a project-relative pattern, though permalinks here carry the project prefix.
    text = await bm_context(
        identifier="graph/*",
        compact=True,
        output_format="text",
        project=test_project.name,
    )

    assert isinstance(text, str)
    assert "Node A" in text and "Node B" in text


@pytest.mark.asyncio
async def test_compact_json_drops_bodies(client, test_project):
    await _seed(test_project.name)

    graph = await context_json(identifier="graph/node-a", compact=True, project=test_project.name)

    primary = graph["results"][0]["primary_result"]
    assert "content" not in primary
    assert "observations" not in graph["results"][0]


@pytest.mark.asyncio
async def test_an_identifier_cannot_reach_outside_the_project(client, test_project):
    """Identifiers resolve inside the project: a '../' spelling finds a project note."""
    await _seed(test_project.name)

    graph = await context_json(identifier="../graph/node-a", project=test_project.name)

    paths = [result["primary_result"]["file_path"] for result in graph["results"]]
    assert paths == ["graph/Node A.md"]


@pytest.mark.asyncio
async def test_context_paths_are_relative_to_the_project(client, test_project):
    """Every path in the graph can be passed back to bm_read unchanged."""
    await _seed(test_project.name)

    graph = await context_json(identifier="graph/node-a", project=test_project.name)

    (result,) = graph["results"]
    paths = [result["primary_result"]["file_path"]]
    paths += [row["file_path"] for row in result["observations"]]
    paths += [row["file_path"] for row in result["related_results"]]
    assert paths and all(path.startswith("graph/") for path in paths)


@pytest.mark.asyncio
async def test_context_text_names_the_same_relative_paths(client, test_project):
    await _seed(test_project.name)

    text = await bm_context(
        identifier="graph/node-a", output_format="text", project=test_project.name
    )

    assert isinstance(text, str)
    assert "path: graph/Node A.md" in text
    assert "[[Node B]] (graph/Node B.md)" in text


@pytest.mark.asyncio
async def test_text_output_names_the_next_page(client, test_project):
    """A pattern with more matches than a page says how to fetch the next one."""
    await _seed(test_project.name)

    text = await bm_context(
        identifier="graph/*", page_size=1, output_format="text", project=test_project.name
    )

    assert isinstance(text, str)
    assert "More results available. Call bm_context(identifier='graph/*'" in text
    assert "page=2, page_size=1)" in text


@pytest.mark.asyncio
async def test_malformed_locator_is_actionable_input_feedback(client, test_project):
    """The production-shaped locator must not surface as an opaque server failure (#1879)."""
    locator = "workspace/project/https://example.invalid/notes"

    async with Client(mcp) as mcp_client:
        with pytest.raises(ToolError) as exc_info:
            await mcp_client.call_tool(
                "bm_context",
                {"identifier": locator, "project": test_project.name},
            )

    message = str(exc_info.value)
    assert "protocol scheme" in message
    assert "Internal server error" not in message


# --- Graph shape (ported from the pre-1.0 build_context tests) ---


@pytest.mark.asyncio
async def test_basic_context_fields(client, test_graph, test_project):
    """JSON output carries the primary note, its relations, and the metadata."""
    result = await context_json(identifier="memory://test/root", project=test_project.name)

    assert len(result["results"]) == 1
    primary = result["results"][0]["primary_result"]
    assert primary["permalink"] == f"{test_project.name}/test/root"
    assert len(result["results"][0]["related_results"]) > 0

    meta = result["metadata"]
    assert meta["uri"] == f"{test_project.name}/test/root"
    assert meta["depth"] == 1
    assert meta["timeframe"] is not None
    assert meta["primary_count"] == 1
    # COMPAT(v0.18): generated_at and total_results restored for old clients
    assert "generated_at" in meta
    assert "total_results" in meta

    assert "entity_id" in primary
    assert "created_at" in primary

    for obs in result["results"][0]["observations"]:
        for field in (
            "observation_id",
            "entity_id",
            "file_path",
            "created_at",
            "permalink",
            "category",
            "content",
        ):
            assert field in obs

    for related in result["results"][0]["related_results"]:
        if related["type"] == "entity":
            fields = ("title", "file_path", "created_at", "entity_id")
        else:
            fields = ("relation_type", "title", "file_path", "created_at", "relation_id")
        for field in fields:
            assert field in related


@pytest.mark.asyncio
async def test_pattern_matches_many_notes(client, test_graph, test_project):
    result = await context_json(identifier="memory://test/*", project=test_project.name)

    assert len(result["results"]) > 1
    assert all(
        f"{test_project.name}/test/" in item["primary_result"]["permalink"]
        for item in result["results"]
    )
    assert result["metadata"]["depth"] == 1


@pytest.mark.asyncio
async def test_external_id_keeps_workspace_canonical_path(app, test_project):
    """An external-id route keeps the ContextVar workspace prefix in memory URL lookups."""
    from basic_memory.workspace_context import workspace_permalink_context

    with workspace_permalink_context(workspace_slug="team-paul", workspace_type="organization"):
        await bm_write(
            project=test_project.external_id,
            title="Workspace Build Context Note",
            directory="tests",
            content="Build context should find this workspace note",
        )

        result = await context_json(
            identifier="memory://tests/*", since="30d", project=test_project.external_id
        )

    assert len(result["results"]) == 1
    primary = result["results"][0]["primary_result"]
    assert primary["permalink"] == (
        f"team-paul/{test_project.name}/tests/workspace-build-context-note"
    )
    assert primary["content"] == "Build context should find this workspace note"


@pytest.mark.asyncio
async def test_wider_window_never_returns_fewer_related(client, test_graph, test_project):
    recent = await context_json(
        identifier="memory://test/root", since="1d", project=test_project.name
    )
    older = await context_json(
        identifier="memory://test/root", since="30d", project=test_project.name
    )

    def related_count(graph: dict[str, Any]) -> int:
        return sum(len(item["related_results"]) for item in graph["results"])

    assert related_count(older) >= related_count(recent)


@pytest.mark.asyncio
async def test_missing_note_is_an_empty_graph(client, test_project):
    result = await context_json(
        identifier="memory://test/does-not-exist", project=test_project.name
    )

    assert result["results"] == []
    assert result["metadata"]["primary_count"] == 0
    assert result["metadata"]["related_count"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("since", ["7d", "yesterday", "0d"])
async def test_since_accepts_relative_and_natural_language(client, test_graph, test_project, since):
    result = await context_json(
        identifier="memory://specs/test", since=since, project=test_project.name
    )

    assert "results" in result


@pytest.mark.asyncio
async def test_since_rejects_nonsense_through_mcp(client, test_project):
    async with Client(mcp) as mcp_client:
        with pytest.raises(ToolError):
            await mcp_client.call_tool(
                "bm_context",
                {
                    "identifier": "memory://specs/test",
                    "since": "invalid",
                    "project": test_project.name,
                },
            )


@pytest.mark.asyncio
async def test_string_depth_is_coerced_through_mcp(client, test_graph, test_project):
    async with Client(mcp) as mcp_client:
        result = await mcp_client.call_tool(
            "bm_context",
            {"identifier": "memory://test/root", "depth": "2", "project": test_project.name},
        )

    graph = json.loads(result.content[0].text)
    assert graph["metadata"]["depth"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("depth", [MAX_CONTEXT_DEPTH + 1, str(MAX_CONTEXT_DEPTH + 1), -1, "deep"])
async def test_depth_outside_bounds_is_refused_through_mcp(client, test_project, depth):
    """Deep traversals fail at the tool boundary with the bound the API enforces."""
    async with Client(mcp) as mcp_client:
        with pytest.raises(ToolError):
            await mcp_client.call_tool(
                "bm_context",
                {"identifier": "memory://test/root", "depth": depth, "project": test_project.name},
            )


@pytest.mark.asyncio
async def test_max_depth_is_inclusive(client, test_graph, test_project):
    """The maximum depth reaches the API without a 422."""
    result = await context_json(
        identifier="memory://test/root", depth=MAX_CONTEXT_DEPTH, project=test_project.name
    )

    assert result["metadata"]["depth"] == MAX_CONTEXT_DEPTH


@pytest.mark.asyncio
async def test_text_output_for_one_note(client, test_graph, test_project):
    text = await bm_context(
        identifier="memory://test/root", output_format="text", project=test_project.name
    )

    assert isinstance(text, str)
    assert "# Context: Root" in text
    assert "1 primary" in text
    assert f"project: {test_project.name}" in text


@pytest.mark.asyncio
async def test_compact_skips_observations(client, test_graph, test_project):
    """Compact asks the server not to load observations and lists none (#1571)."""
    full = await context_json(identifier="memory://test/root", project=test_project.name)
    compact = await context_json(
        identifier="memory://test/root", compact=True, project=test_project.name
    )

    assert [obs["content"] for obs in full["results"][0]["observations"]] == [
        "Root note 1",
        "Root tech note",
    ]
    assert full["metadata"]["total_observations"] > 0

    # The server counted no observations, so the tool sent include_observations=False,
    # and compact JSON drops the list entirely.
    assert compact["metadata"]["total_observations"] == 0
    assert "observations" not in compact["results"][0]
    assert "content" not in compact["results"][0]["primary_result"]
    assert (
        compact["results"][0]["primary_result"]["permalink"]
        == full["results"][0]["primary_result"]["permalink"]
    )
    assert len(compact["results"][0]["related_results"]) == len(
        full["results"][0]["related_results"]
    )


@pytest.mark.asyncio
async def test_text_output_for_a_pattern(client, test_graph, test_project):
    """Many results take the URI as the title and separate the note blocks."""
    text = await bm_context(
        identifier="memory://test/*", output_format="text", project=test_project.name
    )

    assert isinstance(text, str)
    assert "# Context: " in text
    assert "# Context: Root\n" not in text
    assert "\n\n---\n\n" in text
    assert "primary" in text


@pytest.mark.asyncio
async def test_text_output_for_a_missing_note(client, test_project):
    text = await bm_context(
        identifier="memory://test/does-not-exist", output_format="text", project=test_project.name
    )

    assert isinstance(text, str)
    assert "No results found" in text
    assert test_project.name in text


def test_unresolved_relations_render_by_name():
    """Unresolved forward references render their target text, not [[None]] (#955)."""
    now = datetime.now(UTC)
    page = EntitySummary(
        external_id="entity-1",
        entity_id=1,
        title="write-note(3)",
        permalink="man3/write-note-3",
        content="# write-note(3)",
        file_path="man3/write-note-3.md",
        created_at=now,
    )
    unresolved = RelationSummary(
        title="see_also: edit-note(3)",
        file_path="man3/write-note-3.md",
        permalink="man3/write-note-3/see-also/edit-note-3",
        relation_type="see_also",
        from_entity="write-note(3)",
        from_entity_external_id="entity-1",
        to_entity=None,
        to_name="edit-note(3)",
        created_at=now,
    )
    resolved = RelationSummary(
        title="see_also: bm-note(5)",
        file_path="man3/write-note-3.md",
        permalink="man3/write-note-3/see-also/bm-note-5",
        relation_type="see_also",
        from_entity="write-note(3)",
        from_entity_external_id="entity-1",
        to_entity="bm-note(5)",
        to_name="bm-note(5)",
        created_at=now,
    )
    block = _format_entity_block(
        ContextResult(primary_result=page, observations=[], related_results=[unresolved, resolved])
    )

    assert "- see_also [[edit-note(3)]]" in block
    assert "- see_also [[bm-note(5)]]" in block
    assert "[[None]]" not in block


def test_compact_observation_labels_use_the_owning_file():
    """Content-derived observation labels must not reintroduce omitted prose."""
    observation = ObservationSummary(
        observation_id=12,
        entity_external_id="source-uuid",
        title="fact: Private source prose",
        file_path="notes/Source.md",
        permalink="notes/source/observations/fact/private-source-prose",
        category="fact",
        content="Private source prose",
        created_at=datetime.now(UTC),
    )
    graph = GraphContext(
        results=[ContextResult(primary_result=observation, related_results=[observation])],
        metadata=MemoryMetadata(depth=1),
    )

    compact = _compact_context_labels(graph)

    for item in [compact.results[0].primary_result, *compact.results[0].related_results]:
        assert isinstance(item, ObservationSummary)
        assert item.title == "fact"
        assert item.permalink == "notes/Source.md"
        assert item.entity_external_id == "source-uuid"
        assert item.observation_id == 12
    text = _format_context_markdown(compact, "project", compact=True)
    assert "notes/Source.md" in text
    assert "private" not in text.lower()
    # The input graph is not mutated.
    assert graph.results[0].primary_result.title == "fact: Private source prose"


@pytest.mark.asyncio
async def test_text_names_the_source_of_incoming_relations(client, test_project):
    """An incoming relation names its source instead of reading as a self-link (#1717)."""
    await bm_write(
        project=test_project.name,
        title="Bean Origins",
        directory="coffee",
        content="# Bean Origins\n\n- informs [[Brewing Notes]]\n",
    )
    await bm_write(
        project=test_project.name,
        title="Brewing Notes",
        directory="coffee",
        content="# Brewing Notes\n\n- relates_to [[Bean Origins]]\n",
    )

    text = await bm_context(
        identifier="memory://coffee/bean-origins", output_format="text", project=test_project.name
    )

    assert isinstance(text, str)
    # Owned by the primary note: unchanged, bare form.
    assert "- informs [[Brewing Notes]]" in text
    # Incoming: the source is named, so it no longer reads as Bean Origins -> itself.
    assert "- [[Brewing Notes]] relates_to [[Bean Origins]]" in text
    assert "\n- relates_to [[Bean Origins]]" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "identifier_template",
    [
        "memory://s/2026/09/ses_AbCdEfGhIj",
        "memory://{project}/s/2026/09/ses_AbCdEfGhIj",
        "s/2026/09/ses_AbCdEfGhIj",
    ],
)
async def test_finds_explicit_non_slug_permalink(client, test_project, identifier_template):
    """A verbatim frontmatter permalink resolves through every spelling (#1549)."""
    permalink = "s/2026/09/ses_AbCdEfGhIj"
    await bm_write(
        project=test_project.name,
        title="index",
        directory="s/2026/09/sessions",
        content=f"---\npermalink: {permalink}\n---\n\n# T\n\nBody.\n",
    )
    identifier = identifier_template.format(project=test_project.name)

    result = await context_json(identifier=identifier, project=test_project.name)
    assert result["metadata"]["primary_count"] == 1
    assert result["results"][0]["primary_result"]["permalink"] == permalink

    note = await bm_read(identifier=identifier, project=test_project.name, output_format="json")
    assert isinstance(note, dict)
    assert note["permalink"] == permalink


@pytest.mark.asyncio
async def test_miss_returns_nothing(client, test_project):
    """A memory:// URL is an address; a miss must not become a fuzzy guess (#1626)."""
    for title in ("Search Spec", "Cache Layer Design"):
        await bm_write(
            project=test_project.name,
            title=title,
            directory="specs",
            content=f"# {title}\n\nNotes about {title.lower()}.\n\n- relates_to [[Search Spec]]\n",
        )

    for identifier in (
        "memory://zzq-nonexistent",
        f"memory://{test_project.name}/zzq-nonexistent",
    ):
        result = await context_json(identifier=identifier, project=test_project.name)
        assert result["metadata"]["primary_count"] == 0, identifier
        assert result["results"] == []

    titled = await context_json(identifier="memory://Cache Layer Design", project=test_project.name)
    assert [r["primary_result"]["title"] for r in titled["results"]] == ["Cache Layer Design"]


@pytest.mark.asyncio
async def test_refuses_ambiguous_title(client, test_project):
    """A title naming two notes is refused, as bm_read refuses it, not guessed."""
    for directory in ("coffee", "archive"):
        await bm_write(
            project=test_project.name,
            title="Bean Origins",
            directory=directory,
            content=f"# Bean Origins\n\nThe {directory} copy.\n",
        )

    with pytest.raises(ToolError, match="Ambiguous identifier 'Bean Origins'"):
        await bm_context(identifier="memory://Bean Origins", project=test_project.name)

    exact = await context_json(
        identifier="memory://archive/bean-origins", project=test_project.name
    )
    assert [r["primary_result"]["file_path"] for r in exact["results"]] == [
        "archive/Bean Origins.md"
    ]


@pytest.mark.asyncio
async def test_timestamps_all_carry_an_offset(client, test_graph, test_project):
    """Primary and related results report created_at in one shape, offset included."""
    result = await context_json(identifier="memory://test/root", project=test_project.name)

    item = result["results"][0]
    timestamps = [item["primary_result"]["created_at"]] + [
        related["created_at"] for related in item["related_results"]
    ]
    assert len(timestamps) > 1
    for timestamp in timestamps:
        assert datetime.fromisoformat(timestamp).tzinfo is not None, timestamp


@pytest.mark.asyncio
async def test_a_folder_named_like_the_project_is_still_a_folder(client, test_project):
    """A pattern inside the project gains the project prefix once, as a path would (#2293 review).

    Permalinks here carry the project prefix, so 'main/graph/*' in project 'main' must
    search 'main/main/graph/*' -- the nested 'main/graph' folder -- and not the
    root-level 'graph' folder.
    """
    project = test_project.name
    await bm_write(title="Root", directory="graph", content="# Root\n", project=project)
    await bm_write(
        title="Nested",
        directory=f"{project}/graph",
        content="# Nested\n",
        project=project,
    )

    graph = await context_json(identifier=f"{project}/graph/*", project=project)

    assert [result["primary_result"]["file_path"] for result in graph["results"]] == [
        f"{project}/graph/Nested.md"
    ]

    text = await bm_context(identifier=f"{project}/graph/*", output_format="text", project=project)
    assert isinstance(text, str)
    assert f"path: {project}/graph/Nested.md" in text
    assert "Root" not in text


# --- relations_pending: an unwired incoming link is not "no backlinks" (#2206) ---


class HeldResolution:
    """Publish a relation generation but hold the resolution pass.

    The #2206 window: a move republishes the note's relations, setting each
    ``relation.to_id`` to NULL, and the inline resolution that fills them back in
    runs right after. Holding that pass reproduces the gap deterministically,
    with no sleeps; ``settle`` then runs the real resolution for the held notes.
    """

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.holding = False
        self.held: list[tuple[BatchIndexer, list[int]]] = []
        original = BatchIndexer.resolve_relation_targets
        self._original = original

        async def resolve_relation_targets(indexer, entity_ids):
            if self.holding:
                self.held.append((indexer, list(entity_ids)))
                return 0, 0
            return await original(indexer, entity_ids)

        monkeypatch.setattr(BatchIndexer, "resolve_relation_targets", resolve_relation_targets)

    async def settle(self) -> None:
        self.holding = False
        held, self.held = self.held, []
        for indexer, entity_ids in held:
            await self._original(indexer, entity_ids)


def _incoming_titles(graph: dict[str, Any]) -> set[str]:
    return {
        row["title"] for row in graph["results"][0]["related_results"] if row["type"] == "entity"
    }


@pytest.mark.asyncio
async def test_a_move_that_leaves_an_incoming_link_unresolved_reports_pending(
    client, test_project, monkeypatch
):
    """The plan must say "still settling" instead of showing zero backlinks.

    Uses the #500 fixture: both notes pin a stable permalink in frontmatter and the
    task links the plan by that permalink, so the link survives the move and the
    only thing that changes is whether resolution has run.
    """
    held = HeldResolution(monkeypatch)
    project = test_project.name
    plan_permalink = f"{project}/plans/fixture"
    task_permalink = f"{project}/tasks/fixture"

    plan = await bm_write(
        identifier="plans/Fixture.md",
        content=(
            "---\n"
            "title: Fixture Plan\n"
            f"permalink: {plan_permalink}\n"
            "---\n\n"
            "# Fixture Plan\n\nWhat we intend to build.\n"
        ),
        output_format="json",
        project=project,
    )
    task = await bm_write(
        identifier="tasks/active/Fixture.md",
        content=(
            "---\n"
            "title: Fixture Task\n"
            f"permalink: {task_permalink}\n"
            "---\n\n"
            f"# Fixture Task\n\n- depends_on [[{plan_permalink}]]\n"
        ),
        output_format="json",
        project=project,
    )
    assert isinstance(plan, dict) and isinstance(task, dict)
    # The fixture only reproduces #2206 if the target note keeps its pinned permalink,
    # because that is the text the task's relation names.
    assert plan["permalink"] == plan_permalink

    # Negative control, pre-publication: the settled link is a visible backlink.
    settled = await context_json(identifier=plan_permalink, depth=1, project=project)
    assert _incoming_titles(settled) == {"Fixture Task"}
    assert settled["relations_pending"] is False

    # --- The move publishes the note's relations before resolution catches up ---
    held.holding = True
    moved = await bm_move(
        identifier="tasks/active/Fixture.md",
        destination="tasks/completed/Fixture.md",
        expected_checksum=task["checksum"],
        output_format="json",
        project=project,
    )
    assert isinstance(moved, dict)
    assert held.held, "the move did not reach relation resolution"

    pending = await context_json(identifier=plan_permalink, depth=1, project=project)
    assert pending["metadata"]["primary_count"] == 1
    assert pending["results"][0]["primary_result"]["permalink"] == plan_permalink
    assert _incoming_titles(pending) == set()
    assert pending["relations_pending"] is True

    # Compact JSON carries the flag and still omits note bodies.
    compact = await context_json(identifier=plan_permalink, depth=1, compact=True, project=project)
    assert compact["relations_pending"] is True
    assert "content" not in compact["results"][0]["primary_result"]

    # Text output says what to do about it.
    text = await bm_context(
        identifier=plan_permalink, depth=1, output_format="text", project=project
    )
    assert isinstance(text, str)
    assert "Graph still settling" in text
    assert "before concluding anything about incoming links" in text

    # --- Resolution catches up: the backlink appears and the flag clears ---
    await held.settle()

    resolved = await context_json(identifier=plan_permalink, depth=1, project=project)
    assert _incoming_titles(resolved) == {"Fixture Task"}
    assert resolved["relations_pending"] is False


@pytest.mark.asyncio
async def test_dangling_links_and_notes_without_relations_never_report_pending(
    client, test_project
):
    """Only a link some pass could drain counts: broken links do not stick."""
    project = test_project.name

    await bm_write(
        identifier="notes/Broken Link.md",
        content="# Broken Link\n\n- mentions [[No Such Note]]\n",
        project=project,
    )
    await bm_write(
        identifier="notes/Lonely.md", content="# Lonely\n\nNo links at all.\n", project=project
    )

    broken = await context_json(identifier="notes/Broken Link.md", project=project)
    assert broken["relations_pending"] is False
    lonely = await context_json(identifier="notes/Lonely.md", project=project)
    assert lonely["relations_pending"] is False


# --- Author-written summaries (#663) ---

PLANNED_SUMMARY = "Launch checklist owner and cutover date."
CHILD_SUMMARY = "Child note summary, one line."


async def _seed_summaries(project: str) -> None:
    """Planned and Child carry a summary; Bare and Blank have none worth showing."""
    await bm_write(
        identifier="summaries/planned.md",
        title="Planned",
        content="# Planned\n\nWhat we intend to build.\n\n- relates_to [[Child]]\n",
        metadata={"summary": PLANNED_SUMMARY},
        project=project,
    )
    await bm_write(
        identifier="summaries/child.md",
        title="Child",
        content="# Child\n\nA related note with its own summary.\n\n- relates_to [[Planned]]\n",
        metadata={"summary": CHILD_SUMMARY},
        project=project,
    )
    await bm_write(
        identifier="summaries/bare.md",
        title="Bare",
        content="# Bare\n\nNo summary anywhere.\n",
        project=project,
    )
    await bm_write(
        identifier="summaries/blank.md",
        title="Blank",
        content="---\nsummary: '   '\n---\n\n# Blank\n\nA blank summary says nothing.\n",
        project=project,
    )


@pytest.mark.asyncio
async def test_default_context_never_carries_a_summary_key(client, test_project):
    """Without the flag the JSON keeps today's keys, even for notes that have one."""
    await _seed_summaries(test_project.name)

    graph = await context_json(identifier="summaries/*", project=test_project.name)
    assert graph["results"], "the seed notes must be found"

    # Absent, not null: dropping the key is what keeps today's payloads unchanged, so
    # this must fail if a `summary: null` ever slips into the default response.
    for result in graph["results"]:
        assert "summary" not in result["primary_result"], result["primary_result"]
        for item in result["related_results"]:
            assert "summary" not in item, item

    # The same notes do carry one when asked, so the absence above is the flag's doing.
    asked = await context_json(
        identifier="summaries/*", include_summaries=True, project=test_project.name
    )
    assert any(result["primary_result"]["summary"] for result in asked["results"])


@pytest.mark.asyncio
async def test_include_summaries_adds_it_on_primary_and_related_notes(client, test_project):
    """The author's text appears on the note it belongs to, primary or related."""
    await _seed_summaries(test_project.name)

    graph = await context_json(
        identifier="summaries/planned.md",
        include_summaries=True,
        project=test_project.name,
    )

    (result,) = graph["results"]
    assert result["primary_result"]["title"] == "Planned"
    assert result["primary_result"]["summary"] == PLANNED_SUMMARY

    related_notes = {
        row["title"]: row.get("summary")
        for row in result["related_results"]
        if row["type"] == "entity"
    }
    assert related_notes == {"Child": CHILD_SUMMARY}
    # The RelationSummary in the same list carries no summary of its own.
    assert all(
        "summary" not in row for row in result["related_results"] if row["type"] == "relation"
    )


@pytest.mark.asyncio
async def test_summaries_fall_back_for_blank_and_non_string_values(client, test_project):
    """A blank or non-string summary leaves the note as it reads today."""
    await _seed_summaries(test_project.name)
    await bm_write(
        identifier="summaries/listing.md",
        title="Listing",
        content="---\nsummary:\n  - not\n  - a\n  - summary\n---\n\n# Listing\n\nA list is not a summary.\n",
        project=test_project.name,
    )

    graph = await context_json(
        identifier="summaries/*", include_summaries=True, project=test_project.name
    )

    by_title = {
        result["primary_result"]["title"]: result["primary_result"] for result in graph["results"]
    }
    assert by_title["Planned"]["summary"] == PLANNED_SUMMARY
    for title in ("Bare", "Blank", "Listing"):
        assert "summary" not in by_title[title], title


@pytest.mark.asyncio
async def test_compact_with_summaries_still_omits_bodies_and_observations(client, test_project):
    """Compact discovery stays shape-only: summaries in, prose out."""
    await _seed_summaries(test_project.name)

    graph = await context_json(
        identifier="summaries/planned.md",
        compact=True,
        include_summaries=True,
        project=test_project.name,
    )

    result = graph["results"][0]
    assert result["primary_result"]["summary"] == PLANNED_SUMMARY
    assert "content" not in result["primary_result"]
    assert "observations" not in result
    # No note body or observation text rides along, in any spelling.
    payload = json.dumps(graph)
    for prose in (
        "What we intend to build.",
        "A related note with its own summary.",
        "No summary anywhere.",
    ):
        assert prose not in payload


@pytest.mark.asyncio
async def test_text_output_labels_the_summary_and_the_next_page_keeps_it(client, test_project):
    """Text names the summary under the note, and a continuation call keeps the flag."""
    await _seed_summaries(test_project.name)

    text = await bm_context(
        identifier="summaries/planned.md",
        output_format="text",
        include_summaries=True,
        project=test_project.name,
    )

    assert isinstance(text, str)
    assert f"summary: {PLANNED_SUMMARY}" in text
    assert f"[[Child]] (summaries/child.md) — summary: {CHILD_SUMMARY}" in text

    paged = await bm_context(
        identifier="summaries/*",
        page_size=1,
        output_format="text",
        include_summaries=True,
        project=test_project.name,
    )

    assert isinstance(paged, str)
    assert "More results available. Call bm_context(" in paged
    assert "include_summaries=True" in paged
