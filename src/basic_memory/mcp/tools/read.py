"""bm_read: read a note or file.

A Markdown note comes back as its text, whole or sliced by section, line range or
token budget. Any other file comes back the way an MCP client can show it: text as
text, images as image content, other binaries as an embedded document.
"""

from pathlib import PurePosixPath
from typing import Annotated, Any
from urllib.parse import unquote

from fastmcp import Context
from fastmcp.utilities.types import File, Image
from mcp.types import EmbeddedResource, ImageContent
from pydantic import Field

from basic_memory.markdown.checklists import extract_checklists
from basic_memory.markdown.line_scanning import format_line_read
from basic_memory.markdown.note_fragments import split_heading_fragment
from basic_memory.markdown.sections import LineRange, NoteSliceError, slice_note_content
from basic_memory.mcp.clients import KnowledgeClient, ResourceClient
from basic_memory.mcp.file_content import (
    DocumentFile,
    DocumentTooLarge,
    FileContent,
    ImageFile,
    TextFile,
    UnsupportedImage,
    classify_file_response,
)
from basic_memory.mcp.note_reads import (
    ChecklistItemPayload,
    ChecklistReadPayload,
    format_checklist_read,
    format_note_metadata,
    read_note_json_by_external_id,
)
from basic_memory.mcp.note_targets import PathQualifier, open_project_target, resolve_note
from basic_memory.mcp.refusals import Refusal, api_refusals, refusal
from basic_memory.mcp.server import mcp
from basic_memory.mcp.tool_params import NoteIdentifier, OutputFormat, ProjectParam
from basic_memory.runtime.storage import runtime_file_path_is_markdown_note

StartLine = Annotated[
    int | None,
    Field(
        ge=1,
        description=(
            "First line of the range, counting the whole file, frontmatter included. "
            "Default: the first line."
        ),
    ),
]

EndLine = Annotated[
    int | None,
    Field(
        ge=1,
        description=(
            "Last line of the range, inclusive, in the same count as start_line. "
            "Default: the last line of the file."
        ),
    ),
]


@mcp.tool(
    name="bm_read",
    title="Read note",
    description=(
        "Read a Basic Memory note or file by path, permalink, memory:// URL or exact title. "
        "Slice a long note with `section` (a heading), `start_line`/`end_line` or "
        "`max_tokens`; line numbers count the whole file, frontmatter included. A text "
        "file such as .txt takes start_line/end_line too. "
        "`include_content=false` returns only the metadata and the checksum that "
        "bm_write and bm_edit take as expected_checksum. `checklists_only=true` reads the "
        "note's Markdown checklists (task lists) instead of its text. Images come back as "
        "images and other binary files as documents. A missing note is an error: find "
        "notes with "
        "bm_search. `output_format='json'` returns title, permalink, file_path, content, "
        "frontmatter and checksum for a note; a slice adds section, start_line, end_line, "
        "total_lines, has_more, next_start_line and next_end_line (a token-budget cut "
        "adds continue_line); include_content=false returns only title, permalink, "
        "file_path, checksum and updated_at. A file that is not a note returns title, "
        "file_path, content_type, content and checksum instead; a text file's line slice "
        "returns title, file_path, content_type, content, start_line, end_line, "
        "total_lines, has_more, next_start_line and next_end_line, with no checksum. An "
        "image or document ignores output_format: it comes back as the file itself, with "
        "file_path and checksum in the content block's _meta. checklists_only=true returns "
        "title, permalink, file_path, checksum, section, total, completed and "
        "checklist_items, and no note body; each item has line, depth, checked, marker, "
        "text and headings (a whole-note read, or the section given). An identifier may "
        "carry a heading instead of `section`: `identifier='meetings/Weekly#Budget Discussion'`, "
        "or `memory://main/meetings/Weekly#Budget%20Discussion`, reads that section by the "
        "same rules, nested subsections included."
    ),
    tags={"notes"},
    annotations={
        "title": "Read note",
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
)
async def bm_read(
    identifier: NoteIdentifier,
    section: Annotated[
        str | None,
        Field(
            description=(
                'A heading to read: "Decisions", "Auth/Decisions" for a heading under '
                '"Auth", or "Decisions[1]" for the second "Decisions" heading.'
            )
        ),
    ] = None,
    start_line: StartLine = None,
    end_line: EndLine = None,
    max_tokens: Annotated[
        int | None,
        Field(
            ge=1,
            description=(
                "Approximate token budget. Longer content is cut at a section or paragraph "
                "boundary, and the result says which line to continue from."
            ),
        ),
    ] = None,
    include_frontmatter: Annotated[
        bool, Field(description="Include the YAML frontmatter in a whole-note read.")
    ] = True,
    include_content: Annotated[
        bool,
        Field(description="False returns only title, paths, checksum and updated_at."),
    ] = True,
    checklists_only: Annotated[
        bool,
        Field(
            description=(
                "Read the note's Markdown checklists (task lists) on demand: every "
                "checklist item with its heading path, nesting depth and 1-based line "
                "number. Default False, so a normal read is unchanged."
            )
        ),
    ] = False,
    output_format: OutputFormat = "text",
    *,
    project: ProjectParam,
    source_path: Annotated[
        str | None,
        Field(
            min_length=1,
            description="Project-relative path of the note containing this wiki link. Prefer matches near that note.",
        ),
    ] = None,
    context: Context | None = None,
    # The return stays this union on purpose: the ImageContent and EmbeddedResource arms
    # suppress FastMCP's output schema. An explicit schema would obligate structured
    # content for every result, duplicating image and document bytes; the JSON shapes are
    # named in the description instead.
) -> str | dict[str, Any] | ImageContent | EmbeddedResource:
    """Read one note or file."""
    note_target, heading = split_heading_fragment(identifier)
    is_memory_url = identifier.strip().startswith("memory://")
    if heading is not None and is_memory_url:
        # A URL fragment is a URL component, so its spelling is percent-encoded.
        heading = unquote(heading)

    # Trigger: the identifier carries a `#Heading` fragment (#135).
    # Why: `identifier` names the section the way `section` does, but a note may
    #      genuinely be named with a `#` ('C# Notes'). A `memory://` URL is also an
    #      accepted path spelling ('memory://notes/C# Notes.md'), and a file path can
    #      contain `#`, so the literal spelling is asked first and wins for every
    #      spelling: the two spellings of one note must agree.
    # Outcome: `applies` decides whether the fragment is the section to read.
    applies = heading is not None and not await _names_a_note_literally(
        identifier, project, context, source_path, output_format
    )
    if applies and section is not None and section.strip() != heading:
        raise refusal(
            "INVALID_ARGUMENTS",
            f"'{identifier}' carries the heading '{heading}' and section names "
            f"'{section}'. Name the section once.",
            try_instead=f"bm_read(identifier={note_target!r}, section={heading!r})",
            output_format=output_format,
        )
    effective_section = section if section is not None else (heading if applies else None)

    # --- Argument combinations ---
    line_range = start_line is not None or end_line is not None
    sliced = effective_section is not None or line_range or max_tokens is not None
    if effective_section is not None and line_range:
        raise refusal(
            "INVALID_ARGUMENTS",
            "section cannot be combined with start_line/end_line.",
            try_instead="read the section, then use the start_line/end_line it returns",
            output_format=output_format,
        )
    if start_line is not None and end_line is not None and end_line < start_line:
        raise refusal(
            "INVALID_ARGUMENTS",
            f"end_line ({end_line}) is before start_line ({start_line}).",
            output_format=output_format,
        )
    if not include_content and sliced:
        raise refusal(
            "INVALID_ARGUMENTS",
            "include_content=false cannot be combined with section, lines or max_tokens.",
            output_format=output_format,
        )

    # Trigger: checklists_only asked together with an option that narrows the body a
    #   read returns.
    # Why: a line range or a token cut would report only the checklist items inside
    #   the window, so total/completed would be a partial count that reads as a whole
    #   one; include_content=false ships no body at all.
    # Outcome: refused, so the counts are always the whole note or one whole section.
    if checklists_only and not include_content:
        raise refusal(
            "INVALID_ARGUMENTS",
            "checklists_only cannot be combined with include_content=false.",
            try_instead="read the checklists, or read the metadata only",
            output_format=output_format,
        )
    if checklists_only and line_range:
        raise refusal(
            "INVALID_ARGUMENTS",
            "checklists_only cannot be combined with start_line/end_line.",
            try_instead="drop the line range, or scope the read with section",
            output_format=output_format,
        )
    if checklists_only and max_tokens is not None:
        raise refusal(
            "INVALID_ARGUMENTS",
            "checklists_only cannot be combined with max_tokens.",
            try_instead="drop max_tokens, or scope the read with section",
            output_format=output_format,
        )

    async with open_project_target(
        note_target if applies else identifier,
        project,
        context,
        kind="identifier",
        output_format=output_format,
    ) as target:
        # The refusal names what the caller asked for, fragment and all.
        note = await resolve_note(
            target, identifier, source_path=source_path, output_format=output_format
        )
        knowledge_client = KnowledgeClient(target.client, target.project.external_id)

        # --- Metadata only ---
        # Trigger: the caller asked for metadata only (the default for
        #   include_content=false). Why: the five projected fields carry no note
        #   body or graph, so the body must not be transferred (#7009). Outcome:
        #   one metadata-only entity read.
        if not include_content:
            entity = await knowledge_client.get_entity(note.external_id, include_content=False)
            is_note = runtime_file_path_is_markdown_note(entity.file_path)
            metadata = target.paths.note(
                {
                    "title": entity.title,
                    "permalink": entity.permalink,
                    "file_path": entity.file_path,
                    "checksum": entity.db_checksum if is_note else entity.checksum,
                    "updated_at": entity.updated_at.isoformat(),
                }
            )
            return metadata if output_format == "json" else format_note_metadata(metadata)

        resource_client = ResourceClient(target.client, target.project.external_id)

        # --- Files that are not Markdown notes ---
        # Trigger: the resolved file is an image, PDF, JSON, plain text or other
        #   non-note file.
        # Why: sections and token budgets are defined over Markdown headings and
        #   paragraphs, but lines are not: a long .txt source (a book being
        #   analyzed) is read a range at a time, like a note.
        # Outcome: a text file honors start_line/end_line; any other slice, or
        #   a line range on a binary file, is refused; otherwise the file comes
        #   back whole, in the form the client can display.
        if not runtime_file_path_is_markdown_note(note.file_path):
            if checklists_only:
                raise refusal(
                    "UNSUPPORTED",
                    f"'{note.file_path}' is not a Markdown note; checklists apply to notes only.",
                    try_instead=f"bm_read(identifier={identifier!r}, project={project!r})",
                    output_format=output_format,
                )
            if effective_section is not None or max_tokens is not None:
                raise refusal(
                    "UNSUPPORTED",
                    f"'{note.file_path}' is not a Markdown note; section and max_tokens "
                    "apply only to notes.",
                    try_instead="read a range with start_line/end_line, or the whole file",
                    output_format=output_format,
                )
            # An indexed file whose bytes are gone is the API's 404; it reaches a
            # JSON caller as a NOT_FOUND refusal rather than as plain text.
            with api_refusals(output_format):
                response = await resource_client.read(note.external_id)
            content = classify_file_response(response)
            if line_range:
                if not isinstance(content, TextFile):
                    raise refusal(
                        "UNSUPPORTED",
                        f"'{note.file_path}' is not a text file; start_line and end_line "
                        "apply only to notes and text files.",
                        try_instead=f"bm_read(identifier={identifier!r}, project={project!r})",
                        output_format=output_format,
                    )
                return _text_file_lines(
                    content,
                    note.file_path,
                    note.title,
                    LineRange(start=start_line or 1, end=end_line),
                    output_format,
                    target.paths,
                )
            presented = _present_file(content, note.file_path, note.title, output_format)
            if isinstance(presented, str):
                return presented
            # Trigger: a JSON read, or an image or document in either format.
            # Why: callers verify the bytes they got against the stored checksum, the
            #   same one a metadata-only read returns.
            # Outcome: JSON gets `checksum` beside `file_path`; an image or document
            #   carries both in the content block's `_meta`, so clients can still
            #   display it.
            entity = await knowledge_client.get_entity(note.external_id)
            if isinstance(presented, dict):
                return target.paths.note({**presented, "checksum": entity.checksum})
            meta = target.paths.note({"file_path": note.file_path, "checksum": entity.checksum})
            return presented.model_copy(update={"meta": meta})

        # --- Markdown notes ---
        # Trigger: the caller asked for the note's checklists rather than its text.
        # Why: a checklist read needs the body once, scoped by the same server-side
        #   section selector every other read uses, so there is no second anchor
        #   parser and no stored state to keep in sync.
        # Outcome: totals and items come back and the note body never does; every
        #   other read path below stays byte-identical and parses no Markdown.
        if checklists_only:
            checklist_payload = await read_note_json_by_external_id(
                knowledge_client=knowledge_client,
                resource_client=resource_client,
                entity_external_id=note.external_id,
                include_frontmatter=True,
                section=effective_section,
            )
            items = extract_checklists(
                checklist_payload["content"], first_line=checklist_payload.get("start_line", 1)
            )
            checklist_items: list[ChecklistItemPayload] = [
                {
                    "line": item.line,
                    "depth": item.depth,
                    "checked": item.checked,
                    "marker": item.marker,
                    "text": item.text,
                    "headings": list(item.headings),
                }
                for item in items
            ]
            checklists: ChecklistReadPayload = {
                "title": checklist_payload["title"],
                "permalink": checklist_payload["permalink"],
                "file_path": checklist_payload["file_path"],
                "checksum": checklist_payload["checksum"],
                "section": checklist_payload.get("section"),
                "total": len(items),
                "completed": sum(1 for item in items if item.checked),
                "checklist_items": checklist_items,
            }
            if output_format == "json":
                return target.paths.note(dict(checklists))
            return format_checklist_read(checklists)

        lines = f"{start_line or 1}-{'' if end_line is None else end_line}" if line_range else None
        payload: dict[str, Any] = dict(
            await read_note_json_by_external_id(
                knowledge_client=knowledge_client,
                resource_client=resource_client,
                entity_external_id=note.external_id,
                include_frontmatter=include_frontmatter,
                section=effective_section,
                lines=lines,
                max_tokens=max_tokens,
            )
        )

    if not sliced:
        return target.paths.note(payload) if output_format == "json" else payload["content"]

    first, last, total = payload["start_line"], payload["end_line"], payload["total_lines"]
    if output_format == "json":
        return target.paths.note({**payload, **_continuation(first, last, total)})
    # Trigger: max_tokens cut the content.
    # Why: the cut content ends with an ellipsis marker, so its lines no longer match
    #      the coordinates one for one and cannot be numbered.
    # Outcome: the coordinates go in the header and the content follows unnumbered.
    if payload.get("truncated"):
        return (
            f"Lines {first}-{last} of {total} (document, including frontmatter), cut at the "
            f"token budget\n{payload['content']}\n\n"
            f"(Continue with start_line={payload['continue_line']}.)"
        )
    return format_line_read(
        payload["content"],
        start_line=first,
        end_line=last,
        total_lines=total,
        includes_frontmatter=True,
    )


async def _names_a_note_literally(
    identifier: str,
    project: str | None,
    context: Context | None,
    source_path: str | None,
    output_format: OutputFormat,
) -> bool:
    """Whether the whole identifier spells a note's own name, not `Note#Heading`.

    A note may genuinely be named with a `#` (`C# Notes`), and every accepted spelling
    of it -- title, path, and a `memory://` URL, which is a path spelling too -- can
    carry one, so the literal spelling is asked first for all of them. Any other answer
    than NOT_FOUND is the caller's real one -- an ambiguous title, a project that does
    not exist -- and re-raises rather than turning into a retry as the note part.
    """
    try:
        async with open_project_target(
            identifier, project, context, kind="identifier", output_format=output_format
        ) as target:
            await resolve_note(
                target, identifier, source_path=source_path, output_format=output_format
            )
    except Refusal as refused:
        if refused.code == "NOT_FOUND":
            return False
        raise
    return True


def _continuation(first: int, last: int, total: int) -> dict[str, Any]:
    """Where a slice ends relative to the document, and the next range of its width."""
    if last >= total:
        return {"has_more": False, "next_start_line": None, "next_end_line": None}
    width = last - first + 1
    return {
        "has_more": True,
        "next_start_line": last + 1,
        "next_end_line": min(total, last + width),
    }


def _text_file_lines(
    text_file: TextFile,
    file_path: str,
    title: str,
    lines: LineRange,
    output_format: OutputFormat,
    paths: PathQualifier,
) -> str | dict[str, Any]:
    """One line range of a text file, with the coordinates a note slice carries."""
    sliced = slice_note_content(text_file.text, lines=lines)
    if isinstance(sliced, NoteSliceError):
        raise refusal("INVALID_ARGUMENTS", sliced.message, output_format=output_format)
    first, last, total = sliced.start_line, sliced.end_line, sliced.total_lines
    if output_format == "json":
        return paths.note(
            {
                "title": title,
                "file_path": file_path,
                "content_type": text_file.content_type,
                "content": sliced.content,
                "start_line": first,
                "end_line": last,
                "total_lines": total,
                **_continuation(first, last, total),
            }
        )
    return format_line_read(
        sliced.content,
        start_line=first,
        end_line=last,
        total_lines=total,
        includes_frontmatter=False,
    )


def _present_file(
    content: FileContent,
    file_path: str,
    title: str,
    output_format: OutputFormat,
) -> str | dict[str, Any] | ImageContent | EmbeddedResource:
    """Return a non-note file in the form an MCP client can display."""
    match content:
        case TextFile(text=text, content_type=content_type):
            if output_format == "json":
                return {
                    "title": title,
                    "file_path": file_path,
                    "content_type": content_type,
                    "content": text,
                }
            return text
        case ImageFile(jpeg=jpeg):
            return Image(data=jpeg, format="jpeg").to_image_content()
        case DocumentFile(data=data, content_type=content_type):
            document = File(data=data, name=PurePosixPath(file_path).name)
            return document.to_resource_content(mime_type=content_type)
        case UnsupportedImage():
            raise refusal(
                "UNSUPPORTED",
                f"'{file_path}' is an image in a format that cannot be shown; only PNG, "
                "JPEG and WebP are displayed.",
                output_format=output_format,
            )
        case DocumentTooLarge(size=size):  # pragma: no cover
            raise refusal(
                "UNSUPPORTED",
                f"'{file_path}' is {size} bytes, above the inline limit.",
                output_format=output_format,
            )
