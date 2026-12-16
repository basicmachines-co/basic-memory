"""bm_search: ranked search, folder and note scopes, matching lines, refusals (#1830).

These run the real ASGI stack through the shared `client` fixture. Most tests pin
mode="text" so ranking does not depend on the embedding model.
"""

from datetime import datetime, timezone
from typing import Any

import pytest
from fastmcp.exceptions import ToolError
from sqlalchemy import text as sql_text

from basic_memory import db

from basic_memory.index.local_project import LocalProjectIndexRunner
from basic_memory.mcp.tools import bm_observations, bm_read, bm_search, bm_write
from basic_memory.mcp.tools.ranked_search import _query_terms


async def search_text(**arguments: Any) -> str:
    result = await bm_search(**arguments)
    assert isinstance(result, str)
    return result


async def search_json(**arguments: Any) -> dict[str, Any]:
    result = await bm_search(output_format="json", **arguments)
    assert isinstance(result, dict)
    return result


async def _seed(project_name: str) -> None:
    await bm_write(
        title="Deploy Plan",
        directory="tasks",
        content=(
            "# Deploy Plan\n\nWe deploy on Fridays.\n\nRollback is manual.\n\n"
            "## Observations\n- [decision] deploy with blue-green #ops"
        ),
        metadata={"status": "active"},
        project=project_name,
    )
    await bm_write(
        title="Deploy History",
        directory="notes",
        content="# Deploy History\n\nThe last deploy was quiet.",
        metadata={"status": "done"},
        project=project_name,
    )


# --- Ranked search ---


@pytest.mark.asyncio
async def test_text_search_lists_ranked_hits(client, test_project):
    await _seed(test_project.name)

    payload = await search_json(query="deploy", mode="text", project=test_project.name)
    text = await search_text(query="deploy", mode="text", project=test_project.name)

    assert {row["title"] for row in payload["results"]} == {"Deploy Plan", "Deploy History"}
    assert text.startswith(f"Results for 'deploy' in project '{test_project.name}':")
    assert "- tasks/Deploy Plan.md | Deploy Plan | score " in text


@pytest.mark.asyncio
async def test_default_mode_finds_the_note(client, test_project):
    await _seed(test_project.name)

    payload = await search_json(query="rollback", project=test_project.name)

    assert "Deploy Plan" in {row["title"] for row in payload["results"]}


@pytest.mark.asyncio
async def test_path_limits_the_search_to_a_folder(client, test_project):
    await _seed(test_project.name)

    payload = await search_json(
        query="deploy", mode="text", path="tasks", project=test_project.name
    )

    assert [row["title"] for row in payload["results"]] == ["Deploy Plan"]


@pytest.mark.asyncio
async def test_search_path_is_relative_to_the_project(client, test_project):
    """A search restricted to a folder inside the project answers in
    project-relative paths."""
    await _seed(test_project.name)

    payload = await search_json(
        query="deploy",
        mode="text",
        path="tasks",
        project=test_project.name,
    )

    assert payload["results"][0]["file_path"] == "tasks/Deploy Plan.md"


@pytest.mark.asyncio
async def test_filters_alone_search_frontmatter(client, test_project):
    await _seed(test_project.name)

    payload = await search_json(filters={"status": "done"}, project=test_project.name)

    assert [row["title"] for row in payload["results"]] == ["Deploy History"]


@pytest.mark.asyncio
async def test_unranked_hits_show_no_score(client, test_project):
    """Filters or a permalink pattern alone rank nothing, so every score is zero."""
    await _seed(test_project.name)

    by_filter = await search_text(filters={"status": "done"}, project=test_project.name)
    by_blank_query = await search_text(
        query="   ", filters={"status": "done"}, project=test_project.name
    )
    by_pattern = await search_text(query="tasks/*", mode="permalink", project=test_project.name)

    assert "- notes/Deploy History.md | Deploy History" in by_filter
    assert "- tasks/Deploy Plan.md | Deploy Plan" in by_pattern
    assert "- notes/Deploy History.md | Deploy History" in by_blank_query
    assert "score" not in by_filter + by_blank_query + by_pattern


@pytest.mark.asyncio
async def test_tag_shorthand_is_echoed_as_typed(client, test_project):
    """A tag: token becomes a filter, but the heading repeats the caller's query."""
    await bm_write(
        title="Runbook",
        directory="ops",
        content="# Runbook\n\nRestart the worker.",
        tags=["ops"],
        project=test_project.name,
    )

    found = await search_text(query="tag:ops", project=test_project.name)
    missing = await search_text(query="tag:nothing-tagged", project=test_project.name)

    assert found.startswith(f"Results for 'tag:ops' in project '{test_project.name}':")
    assert missing == f"No results for 'tag:nothing-tagged' in project '{test_project.name}'."


@pytest.mark.asyncio
async def test_items_and_categories_return_observations(client, test_project):
    await _seed(test_project.name)

    payload = await search_json(
        query="blue-green", mode="text", items=["observation"], project=test_project.name
    )

    assert payload["results"][0]["type"] == "observation"


@pytest.mark.asyncio
async def test_no_matches(client, test_project):
    await _seed(test_project.name)

    text = await search_text(query="zxqv", mode="text", project=test_project.name)

    assert text == f"No results for 'zxqv' in project '{test_project.name}'."


@pytest.mark.asyncio
async def test_project_relative_permalink_pattern(client, test_project):
    # #1812: permalinks carry the project prefix here, and 'tasks/*' still matches.
    await _seed(test_project.name)

    payload = await search_json(query="tasks/*", mode="permalink", project=test_project.name)

    assert [row["title"] for row in payload["results"]] == ["Deploy Plan"]


# --- Matching lines ---


@pytest.mark.asyncio
async def test_lines_return_matching_windows(client, test_project):
    await _seed(test_project.name)

    payload = await search_json(
        query="rollback", mode="text", lines=0, path="tasks", project=test_project.name
    )
    text = await search_text(
        query="rollback", mode="text", lines=0, path="tasks", project=test_project.name
    )

    (row,) = payload["results"]
    assert row["match_count"] == 1
    assert row["windows"][0]["content"] == "Rollback is manual."
    assert ": Rollback is manual." in text


@pytest.mark.asyncio
async def test_lines_match_any_query_term(client, test_project):
    await _seed(test_project.name)

    payload = await search_json(
        query="Fridays OR manual", mode="text", lines=0, path="tasks", project=test_project.name
    )

    (row,) = payload["results"]
    assert row["match_count"] == 2


# --- One note ---


@pytest.mark.asyncio
async def test_identifier_searches_one_note(client, test_project):
    await _seed(test_project.name)

    row = await search_json(
        query="deploy", identifier="tasks/Deploy Plan.md", lines=1, project=test_project.name
    )

    assert row["file_path"] == "tasks/Deploy Plan.md"
    assert row["match_count"] >= 2
    assert row["windows"]


@pytest.mark.asyncio
async def test_identifier_no_matches_is_explicit_and_keeps_json_identity(client, test_project):
    await _seed(test_project.name)

    text = await search_text(
        query="zebra", identifier="tasks/Deploy Plan.md", project=test_project.name
    )
    row = await search_json(
        query="zebra", identifier="tasks/Deploy Plan.md", project=test_project.name
    )

    assert "No matching lines" in text
    assert "tasks/Deploy Plan.md" in text
    assert "to continue" not in text
    assert row["file_path"] == "tasks/Deploy Plan.md"
    assert row["match_count"] == 0
    assert row["windows"] == []


@pytest.mark.asyncio
async def test_identifier_that_names_a_non_note_file(
    client, test_project, test_files, project_repository, session_maker
):
    runner = LocalProjectIndexRunner(
        project_repository=project_repository, session_maker=session_maker
    )
    await runner.index_project(test_project.id, force_full=True)

    with pytest.raises(ToolError, match="^UNSUPPORTED: .*not a Markdown note"):
        await bm_search(query="x", identifier=test_files["image"].name, project=test_project.name)


@pytest.mark.asyncio
async def test_identifier_that_names_no_note(client, test_project):
    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_search(query="deploy", identifier="tasks/Nope.md", project=test_project.name)


@pytest.mark.asyncio
async def test_identifier_ignores_ranking_and_paging_arguments(client, test_project):
    """One note has no ranking or pages; models send defaults for them, so they run."""
    await _seed(test_project.name)
    arguments: dict[str, Any] = {
        "query": "rollback",
        "identifier": "tasks/Deploy Plan.md",
        "mode": "hybrid",
        "min_similarity": 0.5,
        "compact": True,
        "page": 2,
        "page_size": 20,
        "lines": 0,
        "project": test_project.name,
    }

    text = await search_text(**arguments)
    row = await search_json(**arguments)

    assert ": Rollback is manual." in text
    assert text.endswith(
        "Ignored for a one-note search: mode, min_similarity, compact, page, page_size."
    )
    assert row["match_count"] == 1
    assert row["ignored_arguments"] == ["mode", "min_similarity", "compact", "page", "page_size"]


@pytest.mark.asyncio
async def test_identifier_without_ignored_arguments_says_nothing_about_them(client, test_project):
    await _seed(test_project.name)

    text = await search_text(
        query="rollback", identifier="tasks/Deploy Plan.md", project=test_project.name
    )
    row = await search_json(
        query="rollback", identifier="tasks/Deploy Plan.md", project=test_project.name
    )

    assert "Ignored" not in text
    assert "ignored_arguments" not in row


# --- Query terms ---


@pytest.mark.parametrize(
    ("query", "terms"),
    [
        ("auth flow", ["auth", "flow"]),
        ('"auth flow" token', ["auth flow", "token"]),
        ("(coffee OR tea) NOT -decaf", ["coffee", "tea", "decaf"]),
        ("tag:ops deploy", ["deploy"]),
        ("tag:ops", ["tag:ops"]),
    ],
)
def test_query_terms(query, terms):
    assert _query_terms(query) == terms


# --- Refusals ---


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"query": "x", "identifier": "a.md", "path": "notes"}, "`identifier` and `path` each"),
        ({"query": "x", "path": "notes", "all_projects": True}, "`path` and `all_projects` each"),
        ({"query": "memory://a/b", "all_projects": True}, "memory:// query and `all_projects`"),
        ({"query": "memory://a/b", "projects": ["a"]}, "memory:// query and `projects`"),
        ({"query": "x", "projects": []}, "`projects` is empty"),
        (
            {"query": "x", "all_projects": True, "page": 11, "page_size": 100},
            "at most result 1000; page 11 of 100 ends at 1100",
        ),
        ({"query": "x", "projects": ["a", "b"]}, "Give one"),
        ({"query": "x", "projects": ["a"], "all_projects": True}, "`projects` and `all_projects`"),
        ({"query": "x", "lines": 1, "compact": True}, "give one"),
        ({"lines": 1}, "need a `query`"),
        ({"query": "a\nb", "lines": 1}, "single-line query"),
        (
            {"query": "x", "valid_at": "2026-01-01", "valid_overlaps": "[2026-01-01,)"},
            "either valid_at",
        ),
        ({"query": "x", "valid_at": "not-a-date"}, "Invalid valid-time filter"),
        ({}, "Nothing to search for"),
        (
            {"query": "x", "identifier": "a.md", "filters": {"status": "active"}},
            "filters cannot apply",
        ),
        (
            {"query": "x", "identifier": "a.md", "note_types": ["task"], "since": "1d"},
            "note_types, since cannot apply",
        ),
        (
            {"query": "x", "identifier": "a.md", "mode": "text", "items": ["observation"]},
            "; items cannot apply",
        ),
    ],
)
async def test_invalid_arguments(client, test_project, arguments, message):
    with pytest.raises(ToolError, match=f"^INVALID_ARGUMENTS: .*{message}"):
        await bm_search(project=test_project.name, **arguments)


@pytest.mark.asyncio
async def test_text_results_continue_with_a_bm_search_call(client, test_project):
    await _seed(test_project.name)

    text = await search_text(query="deploy", mode="text", page_size=1, project=test_project.name)

    assert (
        f"Call bm_search(query='deploy', mode='text', project='{test_project.name}', "
        "page=2, page_size=1) to continue."
    ) in text


@pytest.mark.asyncio
async def test_identifier_text_shows_the_note_lines(client, test_project):
    await _seed(test_project.name)

    text = await search_text(
        query="rollback", identifier="tasks/Deploy Plan.md", project=test_project.name
    )

    assert ": Rollback is manual." in text
    assert "to continue" not in text


@pytest.mark.asyncio
async def test_lines_for_several_observations_of_one_note(client, test_project):
    """Observation hits share their note's id; the content batch reads it once."""
    await bm_write(
        title="Runbook",
        directory="ops",
        content="# Runbook\n\n- [step] deploy the canary\n- [step] deploy the fleet",
        project=test_project.name,
    )

    payload = await search_json(
        query="deploy",
        mode="text",
        items=["observation"],
        lines=0,
        path="ops",
        project=test_project.name,
    )

    assert len(payload["results"]) == 2
    assert all(row["file_path"] == "ops/Runbook.md" for row in payload["results"])


@pytest.mark.asyncio
async def test_empty_search_across_projects_is_refused(client, test_project):
    """Searching several projects for nothing refuses, like one project does."""
    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: Nothing to search for"):
        await bm_search(all_projects=True)
    with pytest.raises(ToolError, match='"error": "INVALID_ARGUMENTS"'):
        await bm_search(projects=[test_project.name], output_format="json")


@pytest.mark.asyncio
async def test_unindexed_projects_keep_the_json_shape(client, test_project):
    """A miss across never-indexed projects is guidance, not an empty success."""
    payload = await search_json(query="zxqv", mode="text", all_projects=True)

    assert payload["results"] == []
    assert payload["guidance"].startswith("# Project Index Required")
    assert test_project.name in payload["guidance"]


@pytest.mark.asyncio
async def test_a_project_qualified_memory_url_routes_the_search(client, test_project):
    """'memory://<project>/...' searches the project it names, as a read would."""
    await _seed(test_project.name)

    payload = await search_json(
        query=f"memory://{test_project.permalink}/tasks/*", project=test_project.name
    )

    assert [row["title"] for row in payload["results"]] == ["Deploy Plan"]


@pytest.mark.asyncio
async def test_a_memory_url_with_a_folder_path_is_refused(client, test_project):
    """The URL names its own project; a folder could name another, so give one."""
    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: `path` and a memory:// query"):
        await bm_search(query=f"memory://{test_project.permalink}/tasks/*", path="tasks")


@pytest.mark.asyncio
async def test_results_across_projects_carry_routable_paths(client, test_project):
    """Each hit's path names its project, so bm_read can follow it in any session."""
    await _seed(test_project.name)

    payload = await search_json(query="rollback", mode="text", all_projects=True)
    text = await search_text(query="rollback", mode="text", all_projects=True)

    paths = [row["file_path"] for row in payload["results"]]
    qualified = f"{test_project.permalink}/tasks/Deploy Plan.md"
    assert qualified in paths
    assert text.startswith("Results for 'rollback' in all projects:")
    # A supplied project makes the whole path inside it, so the caller drops the
    # project prefix the cross-project address carries (#2293).
    note = await bm_read(
        paths[0].removeprefix(f"{test_project.permalink}/"), project=test_project.name
    )
    assert isinstance(note, str)
    with pytest.raises(ToolError, match="^NOT_FOUND:"):
        await bm_read(qualified, project=test_project.name)


@pytest.mark.asyncio
async def test_lines_across_projects_reads_each_project(client, test_project, second_project):
    """`lines` with several projects scans each hit in the project it came from."""
    await _seed(test_project.name)
    await bm_write(
        title="Drill Schedule",
        directory="ops",
        content="# Drill Schedule\n\nPractice the rollback monthly.",
        project=second_project.name,
    )

    payload = await search_json(
        query="rollback",
        mode="text",
        lines=0,
        projects=[test_project.name, second_project.name],
    )
    text = await search_text(query="rollback", mode="text", lines=0, all_projects=True)

    lines_by_path = {
        row["file_path"]: [window["content"] for window in row["windows"]]
        for row in payload["results"]
    }
    assert lines_by_path == {
        f"{test_project.permalink}/tasks/Deploy Plan.md": ["Rollback is manual."],
        f"{second_project.permalink}/ops/Drill Schedule.md": ["Practice the rollback monthly."],
    }
    assert payload["total_is_exact"] is False
    assert ": Practice the rollback monthly." in text
    assert ": Rollback is manual." in text


@pytest.mark.asyncio
async def test_max_matches_needs_a_line_scan(client, test_project):
    """Ranked results have no matching lines, so a max_matches bound cannot apply."""
    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: `max_matches` bounds"):
        await bm_search(query="deploy", max_matches=1, project=test_project.name)


@pytest.mark.asyncio
async def test_search_needs_an_explicit_scope(client, test_project):
    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: Search needs an explicit scope"):
        await bm_search(query="deploy")


@pytest.mark.asyncio
async def test_lines_text_points_at_further_matches(client, test_project):
    """A note with more matching lines than max_matches says where the next one is."""
    await _seed(test_project.name)

    text = await search_text(
        query="deploy", mode="text", lines=0, max_matches=1, path="tasks", project=test_project.name
    )

    assert "(more matches from line " in text


@pytest.mark.asyncio
async def test_semantic_text_results_show_the_matched_excerpt(client, test_project):
    await _seed(test_project.name)

    text = await search_text(
        query="rollback is manual", mode="semantic", min_similarity=0.0, project=test_project.name
    )

    assert "- tasks/Deploy Plan.md | Deploy Plan | score " in text
    assert "\n    " in text


@pytest.mark.asyncio
async def test_lines_skip_hits_without_markdown(
    client, test_project, test_files, project_repository, session_maker
):
    """A ranked hit that is not a Markdown note has no lines to match, so it is left out."""
    runner = LocalProjectIndexRunner(
        project_repository=project_repository, session_maker=session_maker
    )
    await runner.index_project(test_project.id, force_full=True)
    image_name = test_files["image"].stem

    ranked = await search_json(query=image_name, mode="text", project=test_project.name)
    with_lines = await search_json(
        query=image_name, mode="text", lines=0, project=test_project.name
    )

    assert ranked["results"], "the image must be a ranked hit for this test to mean anything"
    assert with_lines["results"] == []


# --- Semantic freshness ---


async def _hold_every_embedding(session_maker) -> datetime:
    """Edit every note the way a held vector pass leaves it; return the edit time.

    With no note current, the answer is the oldest note behind, so a fixed edit time
    gives a fixed timestamp to assert in the text output.
    """
    edited_at = datetime(2026, 3, 4, 5, 6, tzinfo=timezone.utc)
    async with db.scoped_session(session_maker) as session:
        await session.execute(
            sql_text("UPDATE entity SET checksum = 'held', updated_at = :at"),
            {"at": edited_at.astimezone()},
        )
    return edited_at


@pytest.mark.asyncio
async def test_current_embeddings_add_no_freshness_note(client, test_project):
    await _seed(test_project.name)

    payload = await search_json(query="deploy", project=test_project.name)
    text = await search_text(query="deploy", project=test_project.name)

    assert "semantic_index_current_as_of" not in payload
    assert "Semantic results current as of" not in text


@pytest.mark.asyncio
async def test_held_embeddings_say_how_current_semantic_results_are(
    client, test_project, session_maker
):
    await _seed(test_project.name)
    edited_at = await _hold_every_embedding(session_maker)

    payload = await search_json(query="deploy", project=test_project.name)
    text = await search_text(query="deploy", project=test_project.name)

    assert datetime.fromisoformat(payload["semantic_index_current_as_of"]) == edited_at
    assert "Semantic results current as of 2026-03-04 05:06 UTC." in text


@pytest.mark.asyncio
async def test_all_projects_search_carries_the_freshness(client, test_project, session_maker):
    await _seed(test_project.name)
    edited_at = await _hold_every_embedding(session_maker)

    payload = await search_json(query="deploy", mode="text", all_projects=True)
    text = await search_text(query="deploy", mode="text", all_projects=True)

    assert datetime.fromisoformat(payload["semantic_index_current_as_of"]) == edited_at
    assert "Semantic results current as of 2026-03-04 05:06 UTC." in text


@pytest.mark.asyncio
async def test_empty_ranked_observation_page_reports_embedding_lag(
    client, test_project, session_maker
):
    project = test_project.name
    await _seed(project)
    edited_at = await _hold_every_embedding(session_maker)
    result = await bm_observations(
        project=project,
        query="deploy",
        categories=["missing"],
        mode="semantic",
        output_format="json",
    )
    assert isinstance(result, dict)
    assert result["observations"] == []
    assert datetime.fromisoformat(result["semantic_index_current_as_of"]) == edited_at
    text = await bm_observations(
        project=project, query="deploy", categories=["missing"], mode="hybrid"
    )
    assert "No matching observations." in text
    assert "Semantic results current as of" in text
    literal = await bm_observations(project=project, query="deploy", output_format="json")
    assert "semantic_index_current_as_of" not in literal


@pytest.mark.asyncio
async def test_literal_observations_work_without_sqlite_vec(
    client, test_project, monkeypatch, db_backend
):
    if db_backend != "sqlite":
        pytest.skip("SQLite-only runtime check")
    from basic_memory.repository import semantic_runtime

    project = test_project.name
    await _seed(project)
    monkeypatch.setattr(semantic_runtime, "sqlite_vector_runtime_available", lambda: False)
    with pytest.raises(ToolError, match="Semantic search is unavailable"):
        await bm_observations(project=project, query="deploy", mode="semantic")
    assert "blue-green" in await bm_observations(project=project, query="deploy")
