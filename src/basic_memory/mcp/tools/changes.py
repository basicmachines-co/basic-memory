"""bm_changes: read a project's change journal after a position (#2244).

Every accepted change to a Markdown note takes the next position in its project's
journal. note.changed events carry that position; a client that sees a jump, or a
truncated event stream, reads what it missed here and continues from `next_after`.
"""

import json
from typing import Annotated

from fastmcp import Context
from pydantic import Field

from basic_memory.mcp.clients import ProjectClient
from basic_memory.mcp.note_targets import open_project_target
from basic_memory.mcp.refusals import refusal
from basic_memory.mcp.server import mcp
from basic_memory.mcp.tool_params import OutputFormat, ProjectParam
from basic_memory.schemas.v2.project_changes import (
    CursorAheadOfHeadDetail,
    ProjectChange,
    ProjectChangesResponse,
)

MAX_CHANGES_PAGE = 1000


@mcp.tool(
    name="bm_changes",
    title="List changes",
    description=(
        "List a project's note changes (created, updated, moved, deleted) after a journal "
        "position, oldest first. Positions rise by one per change. Pass after=0 for the "
        "whole journal, or the last position you saw (from a note.changed event or an "
        "earlier call) to catch up; continue from next_after while has_more is true. Each "
        "change carries position, operation, file_path, previous_file_path (a move), "
        "db_checksum, source, author (the signed-in person's display label) and user_id; "
        "the page carries head, the position every change "
        "is committed up to, next_after, has_more, and after."
    ),
    tags={"navigation", "notes"},
    annotations={
        "title": "List changes",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def bm_changes(
    after: Annotated[
        int, Field(ge=0, description="Return changes after this position. 0 reads from the start.")
    ] = 0,
    limit: Annotated[
        int, Field(ge=1, le=MAX_CHANGES_PAGE, description="Most changes to return.")
    ] = 200,
    output_format: OutputFormat = "text",
    *,
    project: ProjectParam,
    context: Context | None = None,
) -> str | ProjectChangesResponse:
    """Read one page of the project's change journal."""
    async with open_project_target("/", project, context, output_format=output_format) as target:
        page = await ProjectClient(target.client).list_changes(
            target.project.external_id, after=after, limit=limit
        )

    # Trigger: the position is past the journal's head.
    # Why: it came from a journal that no longer exists, such as one restored from a
    #   backup, so nothing after it can be read.
    # Outcome: a refusal that names the head to restart from.
    if isinstance(page, CursorAheadOfHeadDetail):
        raise refusal(
            "INVALID_ARGUMENTS",
            f"Position {after} is past the journal's head ({page.head}); the journal it "
            "came from no longer exists. Reload what you hold of the project.",
            try_instead=f"bm_changes(after={page.head}, project={project!r})",
            output_format=output_format,
        )

    # Paths are qualified like the request, so each one round-trips to bm_read.
    changes = [
        change.model_copy(
            update={
                "file_path": target.paths.path(change.file_path),
                "previous_file_path": (
                    None
                    if change.previous_file_path is None
                    else target.paths.path(change.previous_file_path)
                ),
            }
        )
        for change in page.changes
    ]
    # The JSON result is the page's own dump, so an in-process caller reads a plain dict;
    # the return annotation names the model, which is what the advertised output schema
    # describes.
    if output_format == "json":
        return page.model_copy(update={"changes": changes}).model_dump(mode="json")
    return _format_text(changes, head=page.head, next_after=page.next_after, more=page.has_more)


def _format_text(changes: list[ProjectChange], *, head: int, next_after: int, more: bool) -> str:
    """One line per change, then where to continue."""
    lines = [f"head: {head}", f"next_after: {next_after}", f"has_more: {str(more).lower()}"]
    for change in changes:
        moved = (
            f" (from {change.previous_file_path})" if change.previous_file_path is not None else ""
        )
        user = f" user={change.user_id}" if change.user_id is not None else ""
        # A label can hold spaces, so it is quoted to stay one value on the line. Names
        # stay Unicode: only quoting is escaped, never the text itself.
        author = (
            f" author={json.dumps(change.author, ensure_ascii=False)}"
            if change.author is not None
            else ""
        )
        lines.append(
            f"{change.position} {change.operation} {change.file_path}{moved} "
            f"checksum={change.db_checksum} source={change.source}{author}{user}"
        )
    if not changes:
        lines.append("No changes after this position.")
    return "\n".join(lines)
