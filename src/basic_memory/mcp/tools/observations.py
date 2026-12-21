"""Read the observation timeline for a project, folder or note."""

from typing import Annotated

from fastmcp import Context
from pydantic import Field, ValidationError

from basic_memory.mcp.clients.search import SearchClient
from basic_memory.mcp.note_targets import open_project_target, resolve_note
from basic_memory.mcp.observation_categories import NON_ASSERTION_GUIDANCE
from basic_memory.mcp.refusals import refusal
from basic_memory.mcp.server import mcp
from basic_memory.mcp.tool_params import OutputFormat, ProjectParam
from basic_memory.schemas.observations import ObservationMode, ObservationPage, ObservationQuery


@mcp.tool(
    name="bm_observations",
    title="List observations",
    tags={"navigation", "notes"},
    description=(
        "List current observations newest recorded first. For relevance, pass query with mode=semantic or hybrid. "
        "Use categories=['decision'], since='7d' for recently recorded decisions. "
        "Use valid_at='2026-07-27' or valid_overlaps='[2026-06-01,2026-08-01)' with time_kind='effective' "
        "for when a decision applies. Authored time and recorded time filter independently. "
        "Undated observations do not match authored time filters. Inferred dates use the note creation time. "
        "For context, pass entity_external_id from text or JSON as identifier to bm_read in the same project. "
        "Pass next_cursor as cursor with the same filters for more. "
        f"{NON_ASSERTION_GUIDANCE}"
    ),
    annotations={
        "title": "List observations",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def bm_observations(
    identifier: Annotated[
        str | None, Field(description="One note by external UUID, path, title or permalink.")
    ] = None,
    path: Annotated[
        str | None,
        Field(description="Folder and descendants, relative to project. Omit identifier."),
    ] = None,
    categories: Annotated[
        list[str] | None, Field(description="Match any exact observation category.")
    ] = None,
    tags: Annotated[
        list[str] | None, Field(description="Require all of these observation tags.")
    ] = None,
    query: Annotated[
        str | None, Field(description="Substring in literal mode, search terms in ranked modes.")
    ] = None,
    mode: Annotated[
        ObservationMode,
        Field(
            description="Literal keeps newest first. Semantic ranks by meaning. Hybrid combines text and meaning. Ranked modes require query and semantic search."
        ),
    ] = "literal",
    since: Annotated[
        str | None, Field(description="Inclusive recorded time, ISO date/time or 7d, 24h, 2w.")
    ] = None,
    until: Annotated[
        str | None, Field(description="Exclusive recorded time. Dates start at midnight UTC.")
    ] = None,
    valid_at: Annotated[
        str | None, Field(description="Authored range must contain this date or RFC 3339 instant.")
    ] = None,
    valid_overlaps: Annotated[
        str | None,
        Field(description="Authored range must overlap this range, e.g. [2026-06-01,2026-07-01)."),
    ] = None,
    time_kind: Annotated[
        str | None, Field(description="effective, valid, occurred, due or mentioned.")
    ] = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum facts per page.")] = 50,
    cursor: Annotated[
        str | None, Field(description="Continue with next_cursor from the previous page.")
    ] = None,
    output_format: OutputFormat = "text",
    *,
    project: ProjectParam,
    context: Context | None = None,
) -> str | ObservationPage:
    """Read a page from one routed project."""
    try:
        filters = ObservationQuery.model_validate(
            dict(
                identifier=identifier,
                path=path,
                categories=categories,
                tags=tags,
                query=query,
                mode=mode,
                since=since,
                until=until,
                valid_at=valid_at,
                valid_overlaps=valid_overlaps,
                time_kind=time_kind,
                limit=limit,
                cursor=cursor,
            )
        )
    except ValidationError as exc:
        raise refusal(
            "INVALID_ARGUMENTS", exc.errors()[0]["msg"], output_format=output_format
        ) from exc
    async with open_project_target(
        identifier or path or "/",
        project,
        context,
        kind="identifier" if identifier is not None else "path",
        output_format=output_format,
    ) as target:
        if identifier is not None:
            note = await resolve_note(target, identifier, output_format=output_format)
            filters.identifier = note.external_id
        elif path:
            filters.path = target.route.path
        page = await SearchClient(target.client, target.project.external_id).observations(filters)
        for item in page.observations:
            item.file_path = target.paths.path(item.file_path)
    if output_format == "json":
        return page.model_dump(mode="json")
    lines = []
    for item in page.observations:
        qualifier = " ".join(t.source_text for t in item.temporal)
        inferred = " (inferred)" if item.inferred else ""
        content = f"{qualifier} {item.content}" if qualifier else item.content
        score = f"score={item.score:.4f} " if item.score is not None else ""
        lines.append(
            f"{score}{item.created_at.isoformat()}{inferred} [{item.category}] {content} "
            f"— {item.file_path} entity_external_id={item.entity_external_id}"
        )
    if not lines:
        lines.append("No matching observations.")
    if page.semantic_index_current_as_of is not None:
        lines.append(
            f"Semantic results current as of {page.semantic_index_current_as_of.isoformat()}. "
            "Observations waiting for embeddings may be missing. Use literal mode to check current text."
        )
    if page.truncated:
        lines.append("More ranked matches exist. Narrow the filters to continue.")
    if page.next_cursor:
        lines.append(f"next_cursor: {page.next_cursor}")
    return "\n".join(lines)
