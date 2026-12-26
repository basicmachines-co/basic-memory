"""Tool contract tests for MCP tool signatures."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any, cast

import pytest
from fastmcp import Client

from basic_memory.mcp import tools
from basic_memory.mcp.server import mcp
from basic_memory.mcp.tools import bm_write
from basic_memory.schemas.v2.project_changes import ProjectChangesResponse


EXPECTED_TOOL_SIGNATURES: dict[str, list[str]] = {
    "bm_context": [
        "identifier",
        "depth",
        "since",
        "all_time",
        "max_related",
        "compact",
        "include_summaries",
        "page",
        "page_size",
        "output_format",
        "project",
    ],
    "bm_find": [
        "path",
        "name",
        "filters",
        "fields",
        "depth",
        "page",
        "page_size",
        "output_format",
        "project",
    ],
    "bm_graph": ["project"],
    "bm_list": ["path", "glob", "sort", "page", "page_size", "output_format", "project"],
    "bm_read": [
        "identifier",
        "section",
        "start_line",
        "end_line",
        "max_tokens",
        "include_frontmatter",
        "include_content",
        "checklists_only",
        "output_format",
        "project",
        "source_path",
    ],
    "bm_edit": [
        "identifier",
        "command",
        "content",
        "section",
        "find_text",
        "expected_replacements",
        "replace_subsections",
        "metadata",
        "expected_checksum",
        "output_format",
        "project",
    ],
    "bm_move": [
        "destination",
        "identifier",
        "path",
        "expected_checksum",
        "destination_project",
        "output_format",
        "project",
    ],
    "bm_delete": [
        "identifier",
        "path",
        "recursive",
        "expected_checksum",
        "output_format",
        "project",
    ],
    "bm_project_list": ["output_format"],
    "bm_project_create": ["name", "path", "set_default", "workspace", "output_format"],
    "bm_recent": [
        "project",
        "since",
        "items",
        "page",
        "page_size",
        "include_system",
        "output_format",
    ],
    "bm_project_delete": ["name", "delete_notes", "workspace", "output_format"],
    "bm_man": ["page", "query", "output_format"],
    "bm_observations": [
        "identifier",
        "path",
        "categories",
        "tags",
        "query",
        "mode",
        "since",
        "until",
        "valid_at",
        "valid_overlaps",
        "time_kind",
        "limit",
        "cursor",
        "output_format",
        "project",
    ],
    "bm_changes": ["after", "limit", "output_format", "project"],
    "bm_schema_validate": ["note_type", "identifier", "output_format", "project"],
    "bm_schema_infer": ["note_type", "threshold", "output_format", "project"],
    "bm_schema_diff": ["note_type", "output_format", "project"],
    "bm_write": [
        "content",
        "identifier",
        "title",
        "directory",
        "note_type",
        "tags",
        "metadata",
        "overwrite",
        "expected_checksum",
        "replace_frontmatter",
        "output_format",
        "project",
    ],
    "bm_search": [
        "query",
        "mode",
        "filters",
        "note_types",
        "items",
        "categories",
        "since",
        "lines",
        "max_matches",
        "identifier",
        "path",
        "compact",
        "valid_at",
        "valid_overlaps",
        "time_kind",
        "min_similarity",
        "projects",
        "all_projects",
        "page",
        "page_size",
        "output_format",
        "project",
    ],
}


# Directory review requirements differ by client, so keep the stricter shared contract:
# every tool must set annotations.title and explicit readOnlyHint, destructiveHint, and
# openWorldHint values.
EXPECTED_TOOL_ANNOTATIONS: dict[str, dict[str, bool]] = {
    "bm_observations": {"readOnlyHint": True, "destructiveHint": False},
    "bm_changes": {"readOnlyHint": True, "destructiveHint": False},
    "bm_context": {"readOnlyHint": True, "destructiveHint": False},
    "bm_find": {"readOnlyHint": True, "destructiveHint": False},
    "bm_graph": {"readOnlyHint": True, "destructiveHint": False},
    "bm_list": {"readOnlyHint": True, "destructiveHint": False},
    "bm_read": {"readOnlyHint": True, "destructiveHint": False},
    "bm_search": {"readOnlyHint": True, "destructiveHint": False},
    "bm_write": {"readOnlyHint": False, "destructiveHint": True},
    "bm_edit": {"readOnlyHint": False, "destructiveHint": True},
    "bm_move": {"readOnlyHint": False, "destructiveHint": True},
    "bm_delete": {"readOnlyHint": False, "destructiveHint": True},
    "bm_project_list": {"readOnlyHint": True, "destructiveHint": False},
    "bm_project_create": {"readOnlyHint": False, "destructiveHint": False},
    "bm_recent": {"readOnlyHint": True, "destructiveHint": False},
    "bm_schema_validate": {"readOnlyHint": True, "destructiveHint": False},
    "bm_schema_infer": {"readOnlyHint": True, "destructiveHint": False},
    "bm_schema_diff": {"readOnlyHint": True, "destructiveHint": False},
    "bm_man": {"readOnlyHint": True, "destructiveHint": False},
}

OPTIONAL_TOOL_ANNOTATIONS: dict[str, dict[str, bool]] = {
    # Listed only when enable_project_delete is on.
    "bm_project_delete": {"readOnlyHint": False, "destructiveHint": True},
}

EXPECTED_EDIT_NOTE_OPERATIONS = [
    "append",
    "prepend",
    "find_replace",
    "replace_section",
    "insert_before_section",
    "insert_after_section",
    "set_metadata",
]


TOOL_FUNCTIONS: dict[str, object] = {
    "bm_observations": tools.bm_observations,
    "bm_changes": tools.bm_changes,
    "bm_context": tools.bm_context,
    "bm_find": tools.bm_find,
    "bm_graph": tools.bm_graph,
    "bm_list": tools.bm_list,
    "bm_read": tools.bm_read,
    "bm_search": tools.bm_search,
    "bm_write": tools.bm_write,
    "bm_edit": tools.bm_edit,
    "bm_move": tools.bm_move,
    "bm_delete": tools.bm_delete,
    "bm_project_list": tools.bm_project_list,
    "bm_project_create": tools.bm_project_create,
    "bm_recent": tools.bm_recent,
    "bm_project_delete": tools.bm_project_delete,
    "bm_schema_validate": tools.bm_schema_validate,
    "bm_schema_infer": tools.bm_schema_infer,
    "bm_schema_diff": tools.bm_schema_diff,
    "bm_man": tools.bm_man,
}


def _signature_params(tool_obj: object) -> list[str]:
    params = []
    for param in inspect.signature(cast(Callable[..., Any], tool_obj)).parameters.values():
        if param.name == "context":
            continue
        params.append(param.name)
    return params


def test_mcp_tool_signatures_are_stable():
    assert set(TOOL_FUNCTIONS.keys()) == set(EXPECTED_TOOL_SIGNATURES.keys())

    for tool_name, tool_obj in TOOL_FUNCTIONS.items():
        assert _signature_params(tool_obj) == EXPECTED_TOOL_SIGNATURES[tool_name]


@pytest.mark.asyncio
async def test_mcp_tool_annotations_meet_directory_requirements():
    """Every tool's wire-level ToolAnnotations must satisfy app directory review.

    Directory validators read ToolAnnotations (not FastMCP's top-level title), so
    each tool needs annotations.title plus explicit readOnlyHint, destructiveHint,
    and openWorldHint values. openWorldHint is False across the board because every
    tool operates on the user's own knowledge base.
    """
    tool_list = await mcp.list_tools()
    tools_by_name = {tool.name: tool for tool in tool_list}

    required = {name for name in EXPECTED_TOOL_ANNOTATIONS if name.startswith("bm_")}
    optional = {"bm_project_delete"}
    registered = set(tools_by_name)
    missing = required - registered
    unexpected = registered - required - optional
    assert not missing, f"Tools missing from server: {sorted(missing)}"
    assert not unexpected, (
        f"Tools without annotation expectations: {sorted(unexpected)} — "
        "add them to EXPECTED_TOOL_ANNOTATIONS with directory-compliant annotations"
    )

    all_expected = {**EXPECTED_TOOL_ANNOTATIONS, **OPTIONAL_TOOL_ANNOTATIONS}
    for tool_name, tool in tools_by_name.items():
        expected = all_expected[tool_name]
        # Assert on the protocol-level payload the directory review actually sees.
        annotations = tool.to_mcp_tool().annotations
        assert annotations is not None, f"Tool '{tool_name}' has no annotations"
        assert annotations.title == tool.title, f"Tool '{tool_name}' has inconsistent titles"
        assert annotations.read_only_hint is expected["readOnlyHint"], (
            f"Tool '{tool_name}' readOnlyHint should be {expected['readOnlyHint']}"
        )
        assert annotations.destructive_hint is expected["destructiveHint"], (
            f"Tool '{tool_name}' destructiveHint should be {expected['destructiveHint']}"
        )
        assert annotations.open_world_hint is False, (
            f"Tool '{tool_name}' openWorldHint should be False"
        )


@pytest.mark.asyncio
async def test_edit_note_operation_schema_exposes_supported_operations():
    """The edit operation is a fixed choice set, not a free-form string."""
    tool_list = await mcp.list_tools()
    edit_note_tool = next(tool for tool in tool_list if tool.name == "bm_edit")

    input_schema = edit_note_tool.to_mcp_tool().input_schema
    operation_schema = input_schema["properties"]["command"]

    assert operation_schema["type"] == "string"
    assert operation_schema["enum"] == EXPECTED_EDIT_NOTE_OPERATIONS


@pytest.mark.asyncio
async def test_list_directory_sort_schema_exposes_supported_orders():
    """Directory sorting is a closed MCP choice set, not a free-form string."""
    tool_list = await mcp.list_tools()
    list_directory_tool = next(tool for tool in tool_list if tool.name == "bm_list")

    input_schema = list_directory_tool.to_mcp_tool().input_schema
    sort_schema = input_schema["properties"]["sort"]

    assert sort_schema["anyOf"][0] == {
        "enum": ["title_asc", "title_desc", "updated_asc", "updated_desc"],
        "type": "string",
    }


@pytest.mark.asyncio
async def test_mcp_tools_have_title_and_tags():
    """Every registered MCP tool must declare a human-readable title and at least one tag.

    This guards against regressions where a new tool is added without the Phase 1
    FastMCP metadata (title + tags) required by issue #826.
    """
    tool_list = await mcp.list_tools()
    for tool in tool_list:
        assert tool.title, f"Tool '{tool.name}' is missing a 'title' annotation"
        assert tool.tags, f"Tool '{tool.name}' is missing 'tags' annotation"


@pytest.mark.asyncio
async def test_project_and_path_descriptions_state_the_relative_path_rule():
    """The schemas model-facing callers read say one rule for a supplied
    project: give the path within it and never prepend the project name.

    This is the durable form of the acceptance criterion that the rendered
    tools/list descriptions must not contradict themselves.
    """
    tools_by_name = {tool.name: tool for tool in await mcp.list_tools()}
    checked = [
        "bm_read",
        "bm_write",
        "bm_list",
        "bm_find",
        "bm_move",
        "bm_delete",
        "bm_edit",
        "bm_context",
    ]

    for name in checked:
        description = tools_by_name[name].description or ""
        properties = tools_by_name[name].parameters.get("properties", {})
        project_text = (properties.get("project") or {}).get("description", "")
        assert "Do not prepend the project name or ID" in project_text, name
        assert "A leading folder is always a folder" in project_text, name
        for text in (description, project_text):
            assert "must agree" not in text, name


@pytest.mark.asyncio
async def test_search_and_context_descriptions_flag_non_assertion_observations():
    """The tools that return observations say which categories are unconfirmed.

    Clients that hide server instructions still show tool descriptions, so both
    surfaces carry the guidance.
    """
    tools_by_name = {tool.name: tool for tool in await mcp.list_tools()}

    for name in ("bm_search", "bm_context"):
        description = tools_by_name[name].description or ""
        assert "unconfirmed" in description, name
        for category in ("idea", "hypothesis", "question", "assumption", "open-loop"):
            assert category in description, (name, category)


@pytest.mark.asyncio
async def test_bm_search_description_explains_multi_project_prefix():
    """Clients that hide server instructions still learn to strip multi-project prefixes (#2435)."""
    tools_by_name = {tool.name: tool for tool in await mcp.list_tools()}
    description = tools_by_name["bm_search"].description or ""
    assert "Multi-project hits prefix `file_path`" in description
    assert "(or workspace/project for Cloud projects)" in description
    assert "remove that prefix when passing `project`" in description


# --- Model-facing schema prose ---

# The JSON results bm_read returns, which its description names instead of a schema.
BM_READ_JSON_KEYS = {"title", "permalink", "file_path", "content", "frontmatter", "checksum"}
BM_READ_SLICE_KEYS = BM_READ_JSON_KEYS | {
    "section",
    "start_line",
    "end_line",
    "total_lines",
    "has_more",
    "next_start_line",
    "next_end_line",
}
BM_READ_METADATA_KEYS = {"title", "permalink", "file_path", "checksum", "updated_at"}
BM_READ_CHECKLIST_KEYS = {
    "title",
    "permalink",
    "file_path",
    "checksum",
    "section",
    "total",
    "completed",
    "checklist_items",
}


def _input_descriptions(tool: Any) -> dict[str, str]:
    """Each input property's description, following a ``$ref`` into the schema's ``$defs``."""
    schema = tool.to_mcp_tool().input_schema
    definitions = schema.get("$defs") or {}
    descriptions: dict[str, str] = {}
    for name, prop in (schema.get("properties") or {}).items():
        reference = prop.get("$ref")
        if not prop.get("description") and reference:
            prop = definitions.get(reference.rsplit("/", 1)[-1]) or {}
        descriptions[name] = prop.get("description") or ""
    return descriptions


@pytest.mark.asyncio
async def test_every_tool_input_property_has_a_description():
    """A model reads the schema, not the source: every argument says what it takes."""
    for tool in await mcp.list_tools(run_middleware=False):
        undescribed = [name for name, text in _input_descriptions(tool).items() if not text.strip()]
        assert not undescribed, f"Tool '{tool.name}' has undescribed inputs: {undescribed}"


@pytest.mark.asyncio
async def test_tools_with_output_format_describe_both_formats():
    """Both formats return the same facts, and the description says so once for all tools."""
    described = []
    for tool in await mcp.list_tools(run_middleware=False):
        descriptions = _input_descriptions(tool)
        if "output_format" not in descriptions:
            continue
        described.append(tool.name)
        text = descriptions["output_format"]
        assert "`text`" in text, tool.name
        assert "`json`" in text, tool.name
        assert "structured content" in text, tool.name
        # bm_read's images and documents are a content block in either format, so the
        # shared promise is stated with that exception rather than around it.
        assert "not as structured content" in text, tool.name
    # bm_graph is the only tool that returns no result to choose a format for.
    assert len(described) == 18


@pytest.mark.asyncio
async def test_bm_changes_advertises_its_page_shape():
    """bm_changes returns a page, so its schema names the page fields, not `object`."""
    tool = next(t for t in await mcp.list_tools(run_middleware=False) if t.name == "bm_changes")
    schema = tool.to_mcp_tool().output_schema

    assert schema is not None
    assert schema["x-fastmcp-wrap-result"] is True
    # A refusal is still `{"result": "<message>"}`, so the string arm stays.
    assert {"type": "string"} in schema["properties"]["result"]["anyOf"]
    page = schema["$defs"]["ProjectChangesResponse"]
    assert {"head", "next_after", "has_more", "changes"} <= set(page["properties"])


@pytest.mark.asyncio
async def test_bm_changes_json_result_matches_the_advertised_schema(client, test_project):
    """The advertised page schema describes the payload the in-memory client receives."""
    await bm_write(identifier="changes/a.md", content="# A", project=test_project.name)

    async with Client(mcp) as mcp_client:
        result = await mcp_client.call_tool(
            "bm_changes", {"output_format": "json", "project": test_project.name}
        )

    structured = result.structured_content or {}
    page = ProjectChangesResponse.model_validate(structured["result"])
    assert page.head == page.next_after == 1
    assert page.has_more is False
    [change] = page.changes
    assert change.position == 1
    assert change.operation == "created"
    assert change.file_path == "changes/a.md"
    assert change.previous_file_path is None
    assert change.db_checksum


@pytest.mark.asyncio
async def test_bm_read_json_results_match_its_description(client, test_project):
    """bm_read advertises no output schema, so its description carries the JSON shape."""
    tool = next(t for t in await mcp.list_tools(run_middleware=False) if t.name == "bm_read")
    # An explicit schema would obligate structured content for images and documents too,
    # duplicating their bytes; the shape is documented in prose instead.
    assert tool.to_mcp_tool().output_schema is None
    # A note is not the only payload: a non-note file and a text-file slice return other
    # keys, and an image or document ignores the format. The prose names those too.
    description = tool.description or ""
    assert "content_type" in description
    assert "ignores output_format" in description

    await bm_write(identifier="reads/a.md", content="# A\n\ntext\n", project=test_project.name)
    call = {"identifier": "reads/a.md", "output_format": "json", "project": test_project.name}

    async with Client(mcp) as mcp_client:
        whole = await mcp_client.call_tool("bm_read", call)
        sliced = await mcp_client.call_tool("bm_read", {**call, "start_line": 1, "end_line": 2})
        metadata = await mcp_client.call_tool("bm_read", {**call, "include_content": False})
        checklists = await mcp_client.call_tool("bm_read", {**call, "checklists_only": True})

    assert set(whole.structured_content or {}) == BM_READ_JSON_KEYS
    assert set(sliced.structured_content or {}) == BM_READ_SLICE_KEYS
    assert set(metadata.structured_content or {}) == BM_READ_METADATA_KEYS
    assert set(checklists.structured_content or {}) == BM_READ_CHECKLIST_KEYS


@pytest.mark.asyncio
async def test_tool_titles_say_what_they_reach():
    """A title names the whole reach of the tool, in the metadata a directory reads."""
    tools_by_name = {tool.name: tool for tool in await mcp.list_tools(run_middleware=False)}

    for name, title in (
        ("bm_man", "Read manual"),
        ("bm_delete", "Delete note or folder"),
        ("bm_move", "Move note or folder"),
    ):
        tool = tools_by_name[name]
        assert tool.title == title, name
        annotations = tool.to_mcp_tool().annotations
        assert annotations is not None, name
        assert annotations.title == title, name
