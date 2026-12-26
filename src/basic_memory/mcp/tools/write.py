"""bm_write: create or replace a note.

A note is addressed one of two ways:

- by path (`identifier="notes/plan.md"`): the file lands exactly there, and its title
  comes from the content's frontmatter, then `title`, then the file name;
- by `title` + `directory`: the file name is derived from the title.

bm_write is the only tool that creates notes. The API resolves the folder against the
folders that already exist, so `plans/` beside an existing `Plans/` writes into
`Plans/`; the result reports the path actually written.
"""

import dataclasses
from pathlib import PurePosixPath
from typing import Annotated, Any, assert_never

from fastmcp import Context
from fastmcp.exceptions import ToolError
from httpx import HTTPStatusError
from loguru import logger
from pydantic import AliasChoices, BeforeValidator, Field
from sqlalchemy.exc import SQLAlchemyError

from basic_memory.config import ConfigManager
from basic_memory.file_utils import ParseError, has_frontmatter, parse_frontmatter
from basic_memory.mcp.async_client import local_project_path
from basic_memory.mcp.clients import KnowledgeClient, SearchClient
from basic_memory.mcp.note_targets import ProjectTarget, open_project_target
from basic_memory.mcp.note_writes import NoteChange
from basic_memory.mcp.refusals import note_change_failure, refusal, revision_conflict
from basic_memory.mcp.server import WRITES_TAG, mcp
from basic_memory.mcp.similar_notes import (
    SimilarNote,
    find_similar_notes,
    format_similar_notes_section,
    probe_declined_by_server,
)
from basic_memory.mcp.tool_params import OutputFormat, ProjectParam
from basic_memory.mcp.workspace_project_index import get_cached_active_workspace
from basic_memory.runtime.storage import RUNTIME_MARKDOWN_FILE_SUFFIXES
from basic_memory.schemas.base import Entity, NoteType
from basic_memory.schemas.memory import memory_url_path
from basic_memory.schemas.v2.entity import EntityResponseV2
from basic_memory.schemas.v2.note_write import (
    NoteAlreadyExists,
    NoteCreated,
    NoteLocked,
    NoteRevisionConflict,
    NoteTargetMoved,
    NoteUpdated,
    NoteUnchanged,
)
from basic_memory.utils import (
    coerce_dict,
    nfc_path,
    own_project_remainder,
    parse_tags,
    validate_project_path,
)
from basic_memory.workspace_context import current_workspace_permalink_context

MARKDOWN_SUFFIX = ".md"


@dataclasses.dataclass(frozen=True, slots=True)
class NotePlacement:
    """Where a write puts the note: a directory, and a file name or None to derive one."""

    directory: str
    file_name: str | None
    title: str


@mcp.tool(
    name="bm_write",
    title="Write note",
    description=(
        "Create or replace a Basic Memory note. Give a file path as `identifier` "
        "('notes/plan.md'), or `title` plus `directory`. With a path the file lands exactly "
        "there and the title comes from the content's frontmatter, then `title`, then the "
        "file name. Without overwrite, identical Markdown returns unchanged. Other existing notes "
        "require `overwrite=true`. After a timeout, read back before retrying. Pass "
        "`expected_checksum` (from bm_read) to replace only the revision you read; a "
        "server with require_note_checksum refuses to replace an existing note without "
        "one (CHECKSUM_REQUIRED), while a new note never needs one. Overwrite "
        "replaces the body; frontmatter keys the note already has are kept unless the new "
        "content or arguments set them, or `replace_frontmatter=true` drops them. To change "
        "part of a note after reading it, use bm_edit(identifier='notes/plan.md', "
        "command='find_replace', find_text='Draft', content='Ready', "
        "expected_checksum=checksum, project='main'). Content may "
        "hold frontmatter, observations "
        "('- [category] fact #tag') and relations ('- relation_type [[Other Note]]'). "
        "A schema with settings.enforce_on_write: true refuses a write that would leave "
        "the note invalid (INVALID_ARGUMENTS), and then nothing is written. That includes a "
        "missing required heading (settings.sections). A locked note must be unlocked by a "
        "person in the Basic Memory web app first, in a save that changes nothing else; the "
        "repair cannot ride along with the unlock. "
        "`output_format='json'` returns action, title, permalink, file_path and checksum, "
        "for a new note the similar_notes it found, and existing_unprefixed_path when a "
        "new note under a folder named like the project matches an existing note without "
        "that prefix."
    ),
    tags={"notes", WRITES_TAG},
    annotations={
        "title": "Write note",
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
)
async def bm_write(
    content: Annotated[
        str,
        Field(
            description=(
                "The note's Markdown; it may start with frontmatter. On overwrite, frontmatter "
                "keys the note already has are kept unless this content sets them or "
                "`replace_frontmatter` is true."
            )
        ),
    ],
    identifier: Annotated[
        str | None,
        Field(
            min_length=1,
            # `file_path` is the spelling of Claude Code's built-in Write tool (C12).
            validation_alias=AliasChoices("identifier", "file_path"),
            description=(
                "File path for the note inside `project`, e.g. 'notes/plan.md'; '.md' is "
                "added when missing. A leading folder is always a folder, even one named "
                "like the project. Use instead of title + directory."
            ),
        ),
    ] = None,
    title: Annotated[
        str | None,
        Field(
            min_length=1,
            description=(
                "Note title. With `directory`, it also names the file. With `identifier`, it "
                "is used when the content has no frontmatter title."
            ),
        ),
    ] = None,
    directory: Annotated[
        str | None,
        Field(
            validation_alias=AliasChoices("directory", "folder", "dir"),
            description="Folder for a note addressed by title, e.g. 'meetings'; '/' is the root.",
        ),
    ] = None,
    # NoteType's own validation, so an empty or overlong type is refused as an argument.
    note_type: Annotated[
        NoteType, Field(description="Frontmatter `type:`. A `type:` in the content wins.")
    ] = "note",
    tags: Annotated[
        list[str] | str | None, Field(description="Tags, as a list or 'a,b,c'.")
    ] = None,
    metadata: Annotated[
        dict[str, Any] | None,
        # Some MCP clients serialize objects as JSON strings.
        BeforeValidator(coerce_dict),
        Field(description="Extra frontmatter fields, merged into the note's frontmatter."),
    ] = None,
    overwrite: Annotated[
        bool | None,
        Field(
            description=(
                "Replace the body of a note that already exists, keeping frontmatter keys "
                "the new content does not set. Default: the "
                "write_note_overwrite_default setting (false unless changed)."
            )
        ),
    ] = None,
    expected_checksum: Annotated[
        str | None,
        Field(
            min_length=1,
            description=(
                "Replace the note only while it is still this revision (the checksum from "
                "bm_read). Implies overwrite=true."
            ),
        ),
    ] = None,
    replace_frontmatter: Annotated[
        bool,
        Field(
            description=(
                "On overwrite, write exactly the frontmatter that `content`, `tags`, "
                "`note_type` and `metadata` supply, dropping keys the note already has. "
                "Title, type and permalink are always written. Default false: merge."
            )
        ),
    ] = False,
    output_format: OutputFormat = "text",
    *,
    project: ProjectParam,
    context: Context | None = None,
) -> str | dict[str, Any]:
    """Create or replace one note."""
    # --- Argument combinations ---
    if identifier is not None and directory is not None:
        raise refusal(
            "INVALID_ARGUMENTS",
            "Give either `identifier` (a file path) or `title` + `directory`, not both.",
            try_instead=(
                f"bm_write(identifier='{directory.strip('/')}/<file>.md', project={project!r}, ...)"
            ),
            output_format=output_format,
        )
    if identifier is None and (title is None or directory is None):
        raise refusal(
            "INVALID_ARGUMENTS",
            "Say where the note goes: `identifier` (a file path) or `title` + `directory`.",
            try_instead=f"bm_write(identifier='notes/plan.md', content='...', project={project!r})",
            output_format=output_format,
        )
    # Trigger: the caller pinned a revision but did not say overwrite.
    # Why: a checksum only means something for a replacement, so asking for one is
    #      asking to replace; an explicit overwrite=false contradicts it.
    # Outcome: expected_checksum turns overwrite on, or refuses the contradiction.
    if expected_checksum is not None and overwrite is False:
        raise refusal(
            "INVALID_ARGUMENTS",
            "expected_checksum replaces an existing revision, so it needs overwrite=true.",
            output_format=output_format,
        )
    effective_overwrite = (
        True
        if expected_checksum is not None
        else overwrite
        if overwrite is not None
        else ConfigManager().config.write_note_overwrite_default
    )

    # Routing uses the identifier only. A title-addressed note goes to `project`; its
    # directory is a folder name and never selects a project.
    async with open_project_target(
        identifier or "/", project, context, output_format=output_format
    ) as target:
        placement = _place_note(
            target,
            identifier=identifier,
            title=title,
            directory=directory,
            content=content,
            output_format=output_format,
        )
        entity_metadata = dict(metadata or {})
        tag_list = parse_tags(tags)
        if tag_list:
            entity_metadata["tags"] = tag_list
        note = Entity(
            title=placement.title,
            directory=placement.directory,
            file_name=placement.file_name,
            note_type=note_type,
            content_type="text/markdown",
            content=content,
            entity_metadata=entity_metadata or None,
        )
        # Trigger: the folder name has characters a folder cannot hold ('C++', 'a@b').
        # Why: the model sanitizes the directory, which would write the note somewhere
        #      the caller did not name, and with overwrite replace a note already there.
        # Outcome: the write is refused and names the folder it would have used.
        if note.directory != nfc_path(placement.directory):
            raise refusal(
                "INVALID_ARGUMENTS",
                f"Folder '{target.paths.path(placement.directory)}' has characters a folder "
                f"name cannot hold; it would be written as '{target.paths.path(note.directory)}'.",
                try_instead="a folder name of letters, digits, spaces, '.', '-' and '_'",
                output_format=output_format,
            )
        knowledge_client = KnowledgeClient(target.client, target.project.external_id)
        try:
            outcome = await knowledge_client.write_note(
                note,
                overwrite=effective_overwrite,
                expected_checksum=expected_checksum,
                replace_frontmatter=replace_frontmatter,
            )
        except ToolError as error:
            raise note_change_failure(
                error,
                action="write",
                address=target.paths.path(note.file_path),
                unchanged="Nothing was written.",
                output_format=output_format,
                project=project,
            ) from error

        # --- Outcomes ---
        match outcome:
            case NoteCreated(entity=written):
                action = "created"
            case NoteUpdated(entity=written):
                action = "updated"
            case NoteUnchanged(entity=written):
                action = "unchanged"
            case NoteAlreadyExists(file_path=file_path):
                shown = target.paths.path(file_path)
                raise refusal(
                    "ALREADY_EXISTS",
                    f"A note already exists at '{shown}'. Nothing was written.",
                    try_instead=(
                        f"bm_read(identifier={shown!r}, project={project!r}) to check what was "
                        "saved before editing or replacing it with expected_checksum"
                    ),
                    output_format=output_format,
                )
            case NoteTargetMoved(file_path=file_path):
                shown = target.paths.path(file_path)
                raise refusal(
                    "ALREADY_EXISTS",
                    f"The note this path names has moved to '{shown}'. Nothing was written.",
                    try_instead=(
                        f"bm_read(identifier={shown!r}, project={project!r}) to work on that note, or "
                        "overwrite=false to create a separate note at this path"
                    ),
                    output_format=output_format,
                )
            case NoteLocked(message=message):
                raise refusal("LOCKED", message, output_format=output_format)
            case NoteRevisionConflict(file_path=file_path, db_checksum=current_checksum):
                raise revision_conflict(
                    target.paths.path(file_path),
                    current_checksum,
                    unchanged="Nothing was replaced.",
                    if_deleted="bm_write without expected_checksum to create it",
                    output_format=output_format,
                    project=project,
                )
            case _:  # pragma: no cover
                assert_never(outcome)

        # File paths, qualified like the request, so each one round-trips to the
        # project the write addressed.
        similar_notes = [
            dataclasses.replace(similar, file_path=target.paths.path(similar.file_path))
            for similar in (
                await _similar_notes(target, knowledge_client, written, content)
                if action == "created"
                else []
            )
        ]
        existing_unprefixed_path = (
            await _existing_unprefixed_path(target, knowledge_client, written, context)
            if action == "created"
            else None
        )

    # Trigger: the API wrote into an existing folder's spelling.
    # Why: the caller should learn the real path rather than keep using its guess.
    # Outcome: the result names the path that was asked for next to the one written.
    change = NoteChange.of(
        written,
        action=action,
        paths=target.paths,
        requested_file_path=_requested_path(placement),
    )
    if output_format == "json":
        result = {
            **change.as_json(),
            "similar_notes": [dataclasses.asdict(similar) for similar in similar_notes],
        }
        if existing_unprefixed_path is not None:
            result["existing_unprefixed_path"] = existing_unprefixed_path
        return result
    return _format_text(change, similar_notes, existing_unprefixed_path)


def _place_note(
    target: ProjectTarget,
    *,
    identifier: str | None,
    title: str | None,
    directory: str | None,
    content: str,
    output_format: OutputFormat,
) -> NotePlacement:
    """Turn the caller's address into a directory, file name and title."""
    # --- Title + directory ---
    if identifier is None:
        assert title is not None and directory is not None  # checked by the caller
        folder = directory.strip("/")
        if folder and not validate_project_path(
            folder, local_project_path(target.client, target.project)
        ):
            raise refusal(
                "OUTSIDE_PROJECT",
                f"Directory '{directory}' is outside the project.",
                try_instead="a folder relative to the project root, such as 'notes'",
                output_format=output_format,
            )
        return NotePlacement(directory=folder, file_name=None, title=title)

    # --- File path ---
    relative = memory_url_path(target.route.path).lstrip("/")
    path = PurePosixPath(relative)
    # A trailing '/' (or a bare project name) names a folder, never a file.
    if not path.name or relative.endswith("/"):
        raise refusal(
            "INVALID_ARGUMENTS",
            f"'{identifier}' names a folder or project, not a note file.",
            try_instead=(
                f"bm_write(identifier='{identifier.rstrip('/')}/<file>.md', "
                f"project={target.project_ref!r}, ...)"
            ),
            output_format=output_format,
        )
    # Trigger: the name has an extension other than '.md' or '.markdown' ('data.json',
    #          'v1.2').
    # Why: bm_write writes Markdown notes; silently making 'data.json.md' would hide
    #      the mistake, and writing JSON as a note would index it as Markdown.
    # Outcome: a name without an extension gets '.md'; any other extension is refused.
    if path.suffix.lower() not in RUNTIME_MARKDOWN_FILE_SUFFIXES:
        if path.suffix:
            raise refusal(
                "UNSUPPORTED",
                f"'{path.name}' is not a Markdown file name; bm_write writes '.md' or "
                "'.markdown' notes.",
                try_instead=(
                    "bm_write(identifier="
                    f"'{target.paths.path(str(path.with_name(path.name + MARKDOWN_SUFFIX)))}', "
                    f"project={target.project_ref!r}, content='...')"
                ),
                output_format=output_format,
            )
        path = path.with_name(path.name + MARKDOWN_SUFFIX)
    return NotePlacement(
        directory="" if str(path.parent) == "." else str(path.parent),
        file_name=path.name,
        title=_frontmatter_title(content) or title or path.stem,
    )


def _frontmatter_title(content: str) -> str | None:
    """The `title:` in the content's frontmatter, if it has a usable one."""
    if not has_frontmatter(content):
        return None
    try:
        frontmatter = parse_frontmatter(content)
    except ParseError:
        # Malformed frontmatter is reported by the write itself, with the API's message.
        return None
    value = frontmatter.get("title")
    if value is None:
        return None
    return str(value).strip() or None


def _requested_path(placement: NotePlacement) -> str | None:
    """The path the caller asked for, when it named the file; None for title writes."""
    if placement.file_name is None:
        return None
    if not placement.directory:
        return placement.file_name
    return f"{placement.directory}/{placement.file_name}"


async def _similar_notes(
    target: ProjectTarget,
    knowledge_client: KnowledgeClient,
    written: EntityResponseV2,
    content: str,
) -> list[SimilarNote]:
    """List existing notes near a newly created one; advisory only.

    The probe is always attempted: whether semantic search is on is the routed
    server's setting, and its refusal (a ToolError) only means there is no advisory.
    """
    try:
        return await find_similar_notes(
            SearchClient(target.client, target.project.external_id),
            knowledge_client,
            title=written.title,
            content=content,
            exclude_file_path=written.file_path,
            exclude_permalink=written.permalink,
        )
    except ToolError as probe_error:
        # The note is already written, so a failed probe must not fail the call.
        probe_log = logger.debug if probe_declined_by_server(probe_error) else logger.warning
        probe_log(f"bm_write similar-note probe failed for {written.file_path}: {probe_error}")
        return []
    except SQLAlchemyError as probe_error:
        # Trigger: the routed search failed in the database. Through the local ASGI
        #   transport a server-side database error (a sqlite-vec OperationalError, #2065)
        #   reaches the client as itself rather than as an HTTP 500, so it is no ToolError.
        # Why: the note is already on disk; failing the call reports a write that happened
        #   as failed, and a caller that retries can duplicate it.
        # Outcome: the write succeeds without the advisory, and the cause is logged with
        #   its traceback. Other exceptions (schema, programming errors) still fail fast.
        logger.opt(exception=probe_error).warning(
            f"bm_write similar-note probe failed for {written.file_path}: "
            f"{type(probe_error).__name__}: {probe_error}"
        )
        return []


async def _existing_unprefixed_path(
    target: ProjectTarget,
    knowledge_client: KnowledgeClient,
    written: EntityResponseV2,
    context: Context | None = None,
) -> str | None:
    """Name an existing note without the leading project prefix, if one exists.

    Multi-project bm_search results prefix `file_path` with the project permalink (or
    `<workspace>/<project>` for Cloud projects). Passing that path back to bm_write
    with `project` creates `<project>/<rest>` (or `<workspace>/<project>/<rest>`)
    beside `<rest>` (#2435); surfacing the existing note flags the duplicate without
    refusing intentional folders named like the project.
    """
    cached_workspace = await get_cached_active_workspace(context)
    workspace_slug = cached_workspace.slug if cached_workspace is not None else None
    if workspace_slug is None:
        workspace_context = current_workspace_permalink_context()
        workspace_slug = workspace_context.workspace_slug if workspace_context else None
    remainder = own_project_remainder(
        written.file_path,
        target.project.permalink,
        workspace_permalink=workspace_slug,
    )
    if remainder is None:
        return None
    try:
        existing = await knowledge_client.resolve_entity_response(
            remainder, strict=True, literal_path=True
        )
    except ToolError as lookup_error:
        cause = lookup_error.__cause__
        if isinstance(cause, HTTPStatusError) and cause.response.status_code == 404:
            return None
        logger.warning(
            f"bm_write unprefixed-note check failed for {written.file_path}: {lookup_error}"
        )
        return None
    except SQLAlchemyError as lookup_error:
        logger.opt(exception=lookup_error).warning(
            f"bm_write unprefixed-note check failed for {written.file_path}: "
            f"{type(lookup_error).__name__}: {lookup_error}"
        )
        return None
    if existing.file_path == written.file_path:
        return None
    return target.paths.path(existing.file_path)


def _format_text(
    change: NoteChange,
    similar_notes: list[SimilarNote],
    existing_unprefixed_path: str | None = None,
) -> str:
    """The text result: what was written, where, and the checksum to pass back."""
    lines = change.text_lines()
    if existing_unprefixed_path is not None:
        lines.append(
            f"\nWarning: '{existing_unprefixed_path}' already exists without the leading "
            "project prefix. Paths passed with `project` are already relative to that "
            "project; ask the user whether to update that note instead and whether to "
            "keep this copy."
        )
    if similar_notes:
        lines.append(
            format_similar_notes_section(
                similar_notes,
                same_topic=lambda closest: (
                    f"Ask the user whether to merge it into `{closest}`; "
                    "keep both notes until they decide"
                ),
                reference=lambda note: note.file_path,
            )
        )
    return "\n".join(lines)
