"""Strict project selection on a pinned MCP server (#2215).

`bm mcp --project NAME` pins every call to one project, and by default a call
that names another project is applied to the pin silently: `bm_read(project=
'other')` returns the pinned project's note. `--strict-project`
(`BASIC_MEMORY_MCP_PROJECT_STRICT`) turns that substitution into a refusal
before any read or write.

These tests drive the real tools against the in-process app with the env pair
the CLI sets, and pin the three properties that make the mode trustworthy: a
different selector refuses, every spelling that provably names the pin keeps
working, and a refusal leaves nothing behind.
"""

import uuid

import pytest
import pytest_asyncio
from fastmcp.exceptions import ToolError

import basic_memory.mcp.project_context as project_context
from basic_memory.mcp.tools import (
    bm_context,
    bm_read,
    bm_schema_validate,
    bm_search,
    bm_write,
)
from basic_memory.project_constraint import (
    STRICT_PROJECT_ENV,
    PROJECT_CONSTRAINT_ENV,
    ProjectConstraintError,
    ambiguous_constraint_message,
    constrained_project,
    project_aliases,
    project_constraint_message,
    project_uuid,
    selector_names_bound_project,
    strict_project_selection,
)


@pytest.fixture
def pinned(test_project, monkeypatch):
    """Pin this server to the test project with strict selection on."""
    monkeypatch.setenv(PROJECT_CONSTRAINT_ENV, test_project.name)
    monkeypatch.setenv(STRICT_PROJECT_ENV, "true")
    return test_project


@pytest_asyncio.fixture
async def note(app, pinned):
    """One note in the pinned project, to prove a call still reads it."""
    await bm_write(identifier="notes/pin.md", content="# Pin\n", project=pinned.name)
    return "notes/pin.md"


# --- Refusals: the selector names another project ---


@pytest.mark.asyncio
async def test_read_refuses_another_projects_name(app, pinned, note):
    """The reproduction: on a default pinned server this read returns the pin's note."""
    with pytest.raises(ToolError) as refused:
        await bm_read(identifier=note, project="other")

    message = str(refused.value)
    assert message.startswith("INVALID_ARGUMENTS: ")
    assert f"pinned to project '{pinned.name}'" in message
    assert "cannot address 'other'" in message
    assert "without --strict-project" in message
    assert "omit project, or pass the pinned project" in message


@pytest.mark.asyncio
async def test_read_refuses_a_project_that_does_not_exist(app, pinned, note):
    """A refusal proves the selector, so it needs no lookup to answer."""
    with pytest.raises(ToolError, match="cannot address 'no-such-project'"):
        await bm_read(identifier=note, project="no-such-project")


@pytest.mark.asyncio
async def test_read_refuses_another_projects_id(app, pinned, note):
    """A UUID that is not the pin's external id is refused like any other spelling."""
    other_id = str(uuid.uuid4())

    with pytest.raises(ToolError, match=f"cannot address '{other_id}'"):
        await bm_read(identifier=note, project=other_id)


@pytest.mark.asyncio
async def test_write_refuses_and_leaves_no_note(app, pinned, note):
    """A refused write must not reach the pinned project under the other name."""
    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: "):
        await bm_write(identifier="notes/wrong.md", content="# wrong", project="other")

    with pytest.raises(ToolError, match="^NOT_FOUND: "):
        await bm_read(identifier="notes/wrong.md", project=pinned.name)


@pytest.mark.asyncio
async def test_search_refuses_another_project(app, pinned, note):
    with pytest.raises(ToolError, match="^INVALID_ARGUMENTS: "):
        await bm_search(query="pin", project="other")


@pytest.mark.asyncio
async def test_context_refuses_another_project(app, pinned, note):
    """bm_context defaults to JSON, so the refusal keeps that shape."""
    with pytest.raises(ToolError, match="INVALID_ARGUMENTS") as refused:
        await bm_context(identifier=note, project="other")

    assert f"pinned to project '{pinned.name}'" in str(refused.value)


@pytest.mark.asyncio
async def test_schema_validate_refuses_another_project(app, pinned):
    """The schema tools resolve through get_project_client, which refuses too."""
    with pytest.raises(ProjectConstraintError, match=f"pinned to project '{pinned.name}'"):
        await bm_schema_validate(project="other")


# --- Accepted: every spelling that proves the pin ---


@pytest.mark.asyncio
async def test_pinned_name_reads_the_note(app, pinned, note):
    result = await bm_read(identifier=note, project=pinned.name)

    assert isinstance(result, str)
    assert "# Pin" in result


@pytest.mark.asyncio
async def test_pinned_permalink_spelling_reads_the_note(app, test_project, note):
    """A permalink spelling of the pin is the same project, so it is accepted."""
    result = await bm_read(identifier=note, project=test_project.name.upper())

    assert isinstance(result, str)
    assert "# Pin" in result


@pytest.mark.asyncio
async def test_pinned_external_id_reads_the_note(app, pinned, note):
    result = await bm_read(identifier=note, project=pinned.external_id)

    assert isinstance(result, str)
    assert "# Pin" in result


@pytest.mark.asyncio
async def test_an_omitted_selector_makes_no_lookup(pinned, monkeypatch):
    """Leaving `project` out means the pin, and proves it without resolving anything."""

    async def explode(*args, **kwargs):
        raise AssertionError("strict mode must not resolve anything for an omitted selector")

    monkeypatch.setattr(project_context, "get_active_project", explode)

    await project_context.enforce_project_constraint(None)
    await project_context.enforce_project_constraint(None, project_id=None)


# --- The pin without the flag: today's behavior ---


@pytest.mark.asyncio
async def test_flag_off_applies_the_pin_silently(app, test_project, monkeypatch, note):
    """Without --strict-project, naming another project keeps reading the pin."""
    monkeypatch.setenv(PROJECT_CONSTRAINT_ENV, test_project.name)
    monkeypatch.delenv(STRICT_PROJECT_ENV, raising=False)

    result = await bm_read(identifier=note, project="other")

    assert isinstance(result, str)
    assert "# Pin" in result


# --- Pure module ---


def test_project_uuid_reads_every_spelling_of_one_id():
    value = uuid.uuid4()

    assert project_uuid(str(value)) == str(value)
    assert project_uuid(str(value).upper()) == str(value)
    assert project_uuid(f" {value.hex} ") == str(value)
    assert project_uuid("not-a-uuid") is None


def test_project_aliases_carry_both_permalink_forms():
    assert project_aliases("My Docs.md") == {"My Docs.md", "my-docs", "my-docs.md"}


def test_selector_names_bound_project_matches_by_name_permalink_and_id():
    names = {"My Docs"}
    permalinks = project_aliases("My Docs")
    external_ids = {"6f1a"}

    assert selector_names_bound_project(
        "My Docs", names=names, permalinks=permalinks, external_ids=external_ids
    )
    assert selector_names_bound_project(
        " my-docs ", names=names, permalinks=permalinks, external_ids=external_ids
    )
    assert selector_names_bound_project(
        "6f1a", names=names, permalinks=permalinks, external_ids=external_ids
    )
    assert not selector_names_bound_project(
        "other", names=names, permalinks=permalinks, external_ids=external_ids
    )
    assert not selector_names_bound_project(
        "   ", names=names, permalinks=permalinks, external_ids=external_ids
    )


def test_constraint_reads_the_environment(monkeypatch):
    monkeypatch.delenv(PROJECT_CONSTRAINT_ENV, raising=False)
    monkeypatch.delenv(STRICT_PROJECT_ENV, raising=False)
    assert constrained_project() is None
    assert strict_project_selection() is False

    # A blank pin is no pin, and the flag only reads its truthy spellings.
    monkeypatch.setenv(PROJECT_CONSTRAINT_ENV, "  ")
    monkeypatch.setenv(STRICT_PROJECT_ENV, "yes")
    assert constrained_project() is None
    assert strict_project_selection() is True

    monkeypatch.setenv(PROJECT_CONSTRAINT_ENV, " main ")
    monkeypatch.setenv(STRICT_PROJECT_ENV, "0")
    assert constrained_project() == "main"
    assert strict_project_selection() is False


def test_messages_name_the_pin_and_the_way_out():
    assert project_constraint_message("main", "other") == (
        "This MCP server is pinned to project 'main', so it cannot address 'other'. "
        "Omit `project` to use 'main', or pass project='main'. "
        "To address other projects, start the server without --strict-project."
    )
    assert ambiguous_constraint_message("main", "team/docs", ["docs", "team/docs"]) == (
        "'team/docs' names more than one addressable project ('docs', 'team/docs'), so it is "
        "not provably the pinned project 'main'. Omit `project` to use 'main', or pass "
        "project='main'."
    )
