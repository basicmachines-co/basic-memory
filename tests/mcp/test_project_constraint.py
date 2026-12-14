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
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio
from fastmcp.exceptions import ToolError

import basic_memory.mcp.async_client as async_client
import basic_memory.mcp.project_context as project_context
from basic_memory.config import ProjectEntry, ProjectMode
from basic_memory.mcp.tools import (
    bm_context,
    bm_read,
    bm_schema_validate,
    bm_search,
    bm_write,
)
from basic_memory.schemas.cloud import WorkspaceInfo
from basic_memory.schemas.project_info import ProjectItem
from tests.mcp.conftest import ContextState, ctx
from basic_memory.project_constraint import (
    STRICT_PROJECT_ENV,
    PROJECT_CONSTRAINT_ENV,
    ProjectConstraintError,
    ambiguous_constraint_message,
    claimant_is_the_pin,
    constrained_project,
    describes_same_project,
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
    # The recovery advice tells the caller what actually works: the pin's own
    # name, and a different pin for a different project.
    assert f"Pass project='{pinned.name}' to use the pinned project" in message
    # `project` is required by this tool, so omission is not offered as a way out.
    assert "leaving `project` out" not in message
    assert "`bm mcp --project <that project>`" in message
    assert "without `--project`" in message
    assert "Removing --strict-project alone keeps using the pin" in message
    assert "omit project" not in message.lower()
    assert "without --strict-project" not in message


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


@pytest.mark.asyncio
async def test_case_variant_pin_accepts_its_own_spellings(app, test_project, note, monkeypatch):
    """A pin written MAIN is the project main, so its name in any case and its id all read."""
    monkeypatch.setenv(PROJECT_CONSTRAINT_ENV, test_project.name.upper())
    monkeypatch.setenv(STRICT_PROJECT_ENV, "true")

    for spelling in (
        test_project.name.upper(),
        test_project.name,
        test_project.external_id,
        test_project.external_id.upper(),
    ):
        result = await bm_read(identifier=note, project=spelling)
        assert "# Pin" in result

    with pytest.raises(ToolError, match="cannot address 'other'"):
        await bm_read(identifier=note, project="other")

    other_id = str(uuid.uuid4())
    with pytest.raises(ToolError, match=f"cannot address '{other_id}'"):
        await bm_read(identifier=note, project=other_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("default_project", [None, "test-project"])
async def test_a_configured_cloud_pin_resolves_its_identity_through_its_own_route(
    config_manager, monkeypatch, tmp_path, default_project
):
    """The pin's UUID is proven by the pin's cloud route, never by a bare client.

    A bare client would ask a local API that has never heard of the cloud
    project, so the first lookup has to carry the pin's configured workspace —
    with or without a local default project to fall back on.
    """
    config = config_manager.load_config()
    config.projects["cloud-pin"] = ProjectEntry(
        path=str(tmp_path / "cloud-pin"),
        mode=ProjectMode.CLOUD,
        workspace_id="team-tenant",
    )
    config.default_project = default_project
    config_manager.save_config(config)
    monkeypatch.setenv(PROJECT_CONSTRAINT_ENV, "cloud-pin")
    monkeypatch.setenv(STRICT_PROJECT_ENV, "true")
    pinned_id = "6f1a1c0e-0000-4000-8000-000000000001"
    routes: list[dict[str, str]] = []

    @asynccontextmanager
    async def fake_get_client(*args, **kwargs):
        routes.append(kwargs)
        yield object()

    async def fake_workspace_metadata(tenant_id, context=None):
        assert tenant_id == "team-tenant"
        return WorkspaceInfo(
            tenant_id="team-tenant",
            workspace_type="organization",
            slug="team",
            name="Team",
            role="editor",
            is_default=False,
        )

    async def fake_get_active_project(client, project=None, context=None, headers=None):
        return ProjectItem(id=1, name="cloud-pin", external_id=pinned_id, path="/app/cloud-pin")

    monkeypatch.setattr(async_client, "get_client", fake_get_client)
    monkeypatch.setattr(
        project_context, "_workspace_metadata_by_tenant_id", fake_workspace_metadata
    )
    monkeypatch.setattr(project_context, "get_active_project", fake_get_active_project)

    context = ContextState()
    await project_context.enforce_project_constraint(pinned_id, context=ctx(context))
    # The first request is the pin's own: no unqualified call may precede it.
    assert routes[0] == {"project_name": "cloud-pin", "workspace": "team-tenant"}
    assert all(kwargs for kwargs in routes)
    assert routes == [{"project_name": "cloud-pin", "workspace": "team-tenant"}]

    # The identity is resolved once per session: the pin's own id needs no second
    # lookup, and another project's id is still refused.
    await project_context.enforce_project_constraint(pinned_id, context=ctx(context))
    assert len(routes) == 1

    with pytest.raises(ProjectConstraintError, match="cannot address"):
        await project_context.enforce_project_constraint(str(uuid.uuid4()), context=ctx(context))
    assert len(routes) == 1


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
        "Pass project='main' to use the pinned project. "
        "To reach another project, start the server pinned to it "
        "(`bm mcp --project <that project>`) or without `--project`. "
        "Removing --strict-project alone keeps using the pin."
    )
    assert project_constraint_message("main", "other", external_id="6f1a") == (
        "This MCP server is pinned to project 'main', so it cannot address 'other'. "
        "Pass project='main' or '6f1a' to use the pinned project. "
        "To reach another project, start the server pinned to it "
        "(`bm mcp --project <that project>`) or without `--project`. "
        "Removing --strict-project alone keeps using the pin."
    )
    assert ambiguous_constraint_message("main", "team/docs", ["docs", "team/docs"]) == (
        "'team/docs' names more than one addressable project ('docs', 'team/docs'), so it is "
        "not provably the pinned project 'main'. "
        "Pass project='main' to use the pinned project. "
        "To reach another project, start the server pinned to it "
        "(`bm mcp --project <that project>`) or without `--project`. "
        "Removing --strict-project alone keeps using the pin."
    )


def test_describes_same_project_folds_case_but_never_permalink():
    assert describes_same_project("main", "MAIN")
    assert describes_same_project(" Main ", "main")
    assert not describes_same_project("my-docs", "My Docs")
    assert not describes_same_project("other", "main")


def test_claimant_is_the_pin_proves_case_and_permalink_spellings():
    # A case variant of the pin's name is the pin.
    assert claimant_is_the_pin("MAIN", "main", "MAIN")
    # A claimant whose own name is not the selector is a permalink answer: the
    # only project reachable by that permalink, and the pin answers to it too.
    assert claimant_is_the_pin("my-docs", "My Docs", "my-docs")
    # A claimant named exactly like the selector is another project's name (#2215).
    assert not claimant_is_the_pin("my-docs", "my-docs", "My Docs")
    assert not claimant_is_the_pin("other", "other", "main")
