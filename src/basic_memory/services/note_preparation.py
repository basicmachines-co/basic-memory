"""Prepare canonical Markdown values without persistence side effects."""

from __future__ import annotations

import errno
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from collections.abc import Callable
from functools import partial
from typing import Any

import frontmatter
import yaml
from loguru import logger
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.markdown.entity_parser import classify_frontmatter
from basic_memory.file_utils import (
    ParseError,
    dump_frontmatter,
    has_frontmatter,
    loads_post,
    parse_frontmatter,
    remove_frontmatter,
)
from basic_memory.markdown import EntityMarkdown
from basic_memory.markdown.entity_parser import (
    EntityParser,
    _coerce_to_string,
    normalize_frontmatter_metadata,
)
from basic_memory.markdown.path_links import (
    climbs_out_of_project,
    is_path_target,
    resolve_project_path,
)
from basic_memory.markdown.sections import (
    NoteSliceError,
    SectionSpan,
    document_lines,
    locate_section,
    parse_section_selector,
    scan_sections,
    setext_heading_underlined_at,
)
from basic_memory.markdown.utils import schema_to_markdown
from basic_memory.models import Entity
from basic_memory.repository import (
    AcceptedObservationWrite,
    AcceptedRelationWrite,
    AcceptedSectionWrite,
)
from basic_memory.repository.entity_repository import EntityMetadata, EntityRepository
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.runtime.note_move import normalize_note_move_destination_path
from basic_memory.services import note_target_writability
from basic_memory.schemas import Entity as EntitySchema
from basic_memory.schemas.base import NoteType, Permalink
from basic_memory.services.exceptions import EntityAlreadyExistsError
from basic_memory.services.file_service import FileService
from basic_memory.utils import build_file_path_permalink, strip_nul_bytes
from basic_memory.workspace_context import workspace_slug_for_canonical_permalinks
from basic_memory.yaml_policy import SimpleSafeDumper, SimpleYamlHandler


def accepted_section_writes(entity_markdown: EntityMarkdown) -> tuple[AcceptedSectionWrite, ...]:
    """Flatten parsed section paths into generation-fenced persistence writes."""
    return tuple(
        AcceptedSectionWrite(
            heading=section.heading,
            level=section.level,
            heading_path=section.heading_path,
            duplicate_index=section.duplicate_index,
            start_line=section.start_line,
            end_line=section.end_line,
            start_offset=section.start_offset,
            end_offset=section.end_offset,
        )
        for section in entity_markdown.sections
    )


@dataclass(frozen=True, slots=True)
class PreparedEntityFields:
    """Entity row values that mirror one accepted Markdown snapshot."""

    title: str
    note_type: str
    entity_metadata: EntityMetadata
    content_type: str
    permalink: str
    file_path: str
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class PreparedEntityWrite:
    """Canonical Markdown and its parsed graph before persistence."""

    file_path: Path
    markdown_content: str
    search_content: str
    entity_fields: PreparedEntityFields
    entity_markdown: EntityMarkdown

    @property
    def observations(self) -> list[AcceptedObservationWrite]:
        return [
            AcceptedObservationWrite(
                content=observation.content,
                category=observation.category,
                context=observation.context,
                tags=observation.tags,
                temporal=tuple(observation.temporal),
            )
            for observation in self.entity_markdown.observations
        ]

    @property
    def relations(self) -> list[AcceptedRelationWrite]:
        # A path link that climbs past the project root names no project file and
        # never will, so it is dropped rather than kept as an unresolved relation.
        return [
            AcceptedRelationWrite(
                relation_type=relation.type,
                target_name=relation.target,
                context=relation.context,
            )
            for relation in self.entity_markdown.relations
            if not climbs_out_of_project(relation.target, self.entity_fields.file_path)
        ]

    @property
    def sections(self) -> tuple[AcceptedSectionWrite, ...]:
        return accepted_section_writes(self.entity_markdown)


@dataclass(frozen=True, slots=True)
class PreparedEntityMove:
    """Canonical Markdown and identity state for an accepted note move."""

    file_path: Path
    markdown_content: str
    search_content: str
    permalink: str
    observations: tuple[AcceptedObservationWrite, ...] = ()
    sections: tuple[AcceptedSectionWrite, ...] = ()
    relations: tuple[AcceptedRelationWrite, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparedEditTitleReconciliation:
    markdown_content: str
    title: str
    metadata: EntityMetadata


@dataclass(frozen=True, slots=True)
class NotePreparationDependencies:
    """Only the dependencies required to derive accepted note state."""

    entity_parser: EntityParser
    entity_repository: EntityRepository
    file_service: FileService
    session_maker: async_sessionmaker[AsyncSession]
    app_config: BasicMemoryConfig | None = None


def apply_prepared_entity_fields(
    entity: Entity,
    entity_fields: PreparedEntityFields,
    *,
    user_profile_value: str | None,
) -> None:
    """Copy prepared accepted Markdown fields onto an entity row."""
    entity.title = entity_fields.title
    entity.note_type = entity_fields.note_type
    entity.entity_metadata = entity_fields.entity_metadata
    entity.content_type = entity_fields.content_type
    entity.permalink = entity_fields.permalink
    entity.file_path = entity_fields.file_path
    entity.created_at = entity_fields.created_at
    entity.updated_at = entity_fields.updated_at
    entity.last_updated_by = user_profile_value


def _frontmatter_permalink(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _build_frontmatter_markdown(title: str, note_type: str, permalink: str) -> EntityMarkdown:
    from basic_memory.markdown.schemas import EntityFrontmatter

    return EntityMarkdown(
        frontmatter=EntityFrontmatter(
            metadata={"title": title, "type": note_type, "permalink": permalink}
        ),
        content="",
        observations=[],
        relations=[],
    )


async def detect_file_path_conflicts(
    dependencies: NotePreparationDependencies,
    file_path: str,
    *,
    skip_check: bool = False,
    session: AsyncSession | None = None,
) -> list[str]:
    if skip_check:
        return []

    async with db.scoped_session(dependencies.session_maker, session) as active_session:
        return await dependencies.entity_repository.find_file_path_conflicts(
            active_session, file_path
        )


async def _project_permalink(
    dependencies: NotePreparationDependencies,
    session: AsyncSession,
) -> str | None:
    project_id = dependencies.entity_repository.project_id
    if project_id is None:  # pragma: no cover
        return None
    project = await ProjectRepository().get_by_id(session, project_id)
    return project.permalink if project else None


async def _canonical_permalink_builder(
    dependencies: NotePreparationDependencies,
    session: AsyncSession,
) -> Callable[[str], str]:
    """Return the rule that names a note at a path when nothing else names it."""
    include_project = (
        dependencies.app_config.permalinks_include_project
        if dependencies.app_config is not None
        else True
    )
    workspace_permalink = workspace_slug_for_canonical_permalinks()
    project_permalink = None
    if include_project or workspace_permalink:
        project_permalink = await _project_permalink(dependencies, session)
    return partial(
        build_file_path_permalink,
        project_permalink,
        include_project=include_project,
        workspace_permalink=workspace_permalink,
    )


async def resolve_permalink(
    dependencies: NotePreparationDependencies,
    file_path: Permalink | Path,
    markdown: EntityMarkdown | None = None,
    *,
    skip_conflict_check: bool = False,
    current_file_path: str | None = None,
    session: AsyncSession | None = None,
) -> str:
    """Resolve the unique canonical permalink for one prepared note.

    ``current_file_path`` names the row being re-resolved (a move or rename), so a
    permalink that row already owns is not treated as a collision with itself.
    """
    file_path_str = Path(file_path).as_posix()
    async with db.scoped_session(dependencies.session_maker, session) as active_session:
        conflicts = await detect_file_path_conflicts(
            dependencies,
            file_path_str,
            skip_check=skip_conflict_check,
            session=active_session,
        )
        if conflicts:
            logger.warning(
                f"Detected potential file path conflicts for '{file_path_str}': {conflicts}"
            )

        if markdown and markdown.frontmatter.permalink:
            desired_permalink = markdown.frontmatter.permalink
            existing_file_path = await dependencies.entity_repository.get_file_path_for_permalink(
                active_session, desired_permalink
            )
            if not existing_file_path or existing_file_path == file_path_str:
                return desired_permalink

        existing_permalink = await dependencies.entity_repository.get_permalink_for_file_path(
            active_session, file_path_str
        )
        if existing_permalink:
            return existing_permalink

        if markdown and markdown.frontmatter.permalink:
            desired_permalink = markdown.frontmatter.permalink
        else:
            canonical_permalink = await _canonical_permalink_builder(dependencies, active_session)
            desired_permalink = canonical_permalink(file_path_str)

        permalink = desired_permalink
        suffix = 1
        while True:
            owner = await dependencies.entity_repository.get_file_path_for_permalink(
                active_session, permalink
            )
            # A case-only rename resolves to the slug the entity already holds;
            # suffixing it would churn `config` -> `config-1` on every move (#1281).
            if owner is None or owner == current_file_path:
                break
            permalink = f"{desired_permalink}-{suffix}"
            suffix += 1
    return permalink


def _apply_schema_frontmatter_overrides(schema: EntitySchema) -> EntityMarkdown | None:
    if not schema.content or not has_frontmatter(schema.content):
        return None
    content_frontmatter = parse_frontmatter(schema.content)
    if "type" in content_frontmatter:
        schema.note_type = _coerce_to_string(content_frontmatter["type"])
    content_permalink = _frontmatter_permalink(content_frontmatter.get("permalink"))
    if content_permalink is None:
        return None
    return _build_frontmatter_markdown(schema.title, schema.note_type, content_permalink)


def _keep_stored_identity(schema: EntitySchema, existing_metadata: dict[str, object]) -> None:
    """Prefer the stored title and type over the ones filled in for an absent argument.

    `title` and `type` are always written, so a stand-in ('plan' for plan.md, 'note')
    would replace a value nobody asked to change. A `type:` in the submitted content is
    applied after this and still wins.
    """
    # Compared as text: YAML reads `title: 0` and `type: false` as falsy values that the
    # index still stores as '0' and 'False'.
    title, note_type = (
        "" if existing_metadata.get(key) is None else _coerce_to_string(existing_metadata[key])
        for key in ("title", "type")
    )
    if "title" in schema.defaulted_fields and title.strip():
        schema.title = title
    if "note_type" in schema.defaulted_fields and note_type.strip():
        schema.note_type = note_type


async def _resolve_schema_permalink(
    dependencies: NotePreparationDependencies,
    schema: EntitySchema,
    *,
    file_path: Path,
    current_permalink: str | None = None,
    content_markdown: EntityMarkdown | None = None,
    skip_conflict_check: bool = False,
    session: AsyncSession | None = None,
) -> str:
    if current_permalink and not (content_markdown and content_markdown.frontmatter.permalink):
        schema._permalink = current_permalink
        return current_permalink
    resolved = await resolve_permalink(
        dependencies,
        file_path,
        content_markdown,
        skip_conflict_check=skip_conflict_check,
        session=session,
    )
    schema._permalink = resolved
    return resolved


def _build_entity_fields(
    *,
    file_path: Path,
    content_type: str,
    permalink: str,
    entity_markdown: EntityMarkdown,
) -> PreparedEntityFields:
    if entity_markdown.created is None or entity_markdown.modified is None:  # pragma: no cover
        raise ValueError("Prepared Markdown requires created and modified timestamps")

    normalized_metadata = normalize_frontmatter_metadata(entity_markdown.frontmatter.metadata or {})
    entity_metadata = {
        key: value for key, value in normalized_metadata.items() if value is not None
    }
    return PreparedEntityFields(
        title=entity_markdown.frontmatter.title,
        note_type=entity_markdown.frontmatter.type,
        entity_metadata=entity_metadata or None,
        content_type=content_type,
        permalink=permalink,
        file_path=file_path.as_posix(),
        created_at=entity_markdown.created,
        updated_at=entity_markdown.modified,
    )


async def _build_prepared_write(
    dependencies: NotePreparationDependencies,
    *,
    file_path: Path,
    markdown_content: str,
    content_type: str,
    permalink: str,
    preserved_created_at: datetime | None = None,
) -> PreparedEntityWrite:
    # Trigger: note bytes can arrive from storage or an API payload holding a NUL,
    #   which Postgres text columns cannot store (basic-memory-cloud#2289).
    # Why: every checksum downstream is computed over prepared.markdown_content, so
    #   the strip has to happen before the parser and before any checksum — stripping
    #   later would store sanitized bytes under a checksum of the raw ones, and every
    #   later observation of that file would defer forever.
    # Outcome: the prepared write, its search text, its entity fields, and its
    #   db_checksum all describe the same sanitized bytes.
    markdown_content = strip_nul_bytes(markdown_content)
    entity_markdown = await dependencies.entity_parser.parse_markdown_content(
        file_path=file_path,
        content=markdown_content,
        # DB-first updates have no file ctime. Preserve the semantic creation time
        # so editing a legacy note cannot make it appear newly created.
        ctime=(preserved_created_at.timestamp() if preserved_created_at is not None else None),
    )
    return PreparedEntityWrite(
        file_path=file_path,
        markdown_content=markdown_content,
        search_content=remove_frontmatter(markdown_content),
        entity_fields=_build_entity_fields(
            file_path=file_path,
            content_type=content_type,
            permalink=permalink,
            entity_markdown=entity_markdown,
        ),
        entity_markdown=entity_markdown,
    )


def matches_note_create(schema: EntitySchema, markdown: str, permalink: str | None) -> bool:
    """Compare the exact create rendering, including any explicit permalink."""
    candidate = schema.model_copy()
    overrides = _apply_schema_frontmatter_overrides(candidate)
    if overrides and overrides.frontmatter.permalink != permalink:
        return False
    return schema_to_markdown(candidate, permalink=permalink or "") == markdown


async def prepare_create_entity_content(
    dependencies: NotePreparationDependencies,
    schema: EntitySchema,
    *,
    check_storage_exists: bool = True,
    skip_conflict_check: bool = False,
    session: AsyncSession | None = None,
) -> PreparedEntityWrite:
    schema = schema.model_copy(deep=True)
    file_path = Path(schema.file_path)
    if check_storage_exists and await dependencies.file_service.exists(file_path):
        raise EntityAlreadyExistsError(
            f"file for entity {schema.directory}/{schema.title} already exists: {file_path}"
        )
    content_markdown = _apply_schema_frontmatter_overrides(schema)
    permalink = await _resolve_schema_permalink(
        dependencies,
        schema,
        file_path=file_path,
        content_markdown=content_markdown,
        skip_conflict_check=skip_conflict_check,
        session=session,
    )
    markdown_content = schema_to_markdown(schema, permalink=permalink)
    return await _build_prepared_write(
        dependencies,
        file_path=file_path,
        markdown_content=markdown_content,
        content_type=schema.content_type,
        permalink=permalink,
    )


async def prepare_update_entity_content(
    dependencies: NotePreparationDependencies,
    entity: Entity,
    schema: EntitySchema,
    existing_content: str,
    *,
    skip_conflict_check: bool = False,
    replace_frontmatter: bool = False,
    session: AsyncSession | None = None,
) -> PreparedEntityWrite:
    schema = schema.model_copy(deep=True)
    file_path = Path(schema.file_path)
    current_file_path = Path(entity.file_path)
    existing_metadata: dict[str, object] = {}
    # Trigger: the caller sent the whole document (frontmatter plus body), such as an
    # editor save through PUT.
    # Why: a key left out of a full document was deleted; merging the old frontmatter
    # would bring it back (#1768).
    # Outcome: the written frontmatter is exactly the supplied metadata. Partial writers
    # such as write_note overwrite keep the merge.
    if not replace_frontmatter and has_frontmatter(existing_content):
        try:
            existing_metadata = parse_frontmatter(existing_content)
        except ParseError:
            # A replacement may repair malformed existing frontmatter. Discard only
            # that invalid merge input; the final accepted Markdown is validated below.
            pass
    _keep_stored_identity(schema, existing_metadata)
    content_markdown = _apply_schema_frontmatter_overrides(schema)
    update_permalink_on_rename = bool(
        dependencies.app_config and dependencies.app_config.update_permalinks_on_move
    )
    current_permalink = (
        entity.permalink
        if file_path.as_posix() == current_file_path.as_posix() or not update_permalink_on_rename
        else None
    )
    resolved_permalink = await _resolve_schema_permalink(
        dependencies,
        schema,
        file_path=file_path,
        current_permalink=current_permalink,
        content_markdown=content_markdown,
        skip_conflict_check=skip_conflict_check,
        session=session,
    )
    markdown_content = schema_to_markdown(
        schema,
        permalink=resolved_permalink,
        existing_metadata=existing_metadata,
    )
    return await _build_prepared_write(
        dependencies,
        file_path=file_path,
        markdown_content=markdown_content,
        content_type=schema.content_type,
        permalink=resolved_permalink,
        preserved_created_at=entity.created_at,
    )


def reconcile_prepared_edit_title_from_h1(
    *,
    original_markdown: str,
    markdown_content: str,
    current_title: str | None,
    prepared_title: str,
    metadata: EntityMetadata,
) -> PreparedEditTitleReconciliation:
    from basic_memory.indexing.accepted_note_search import (
        accepted_search_content_from_markdown,
        first_markdown_h1,
    )

    original_h1 = first_markdown_h1(accepted_search_content_from_markdown(original_markdown))
    prepared_h1 = first_markdown_h1(accepted_search_content_from_markdown(markdown_content))
    if (
        not prepared_h1
        or prepared_h1 == prepared_title
        or original_h1 != current_title
        or prepared_title != current_title
    ):
        return PreparedEditTitleReconciliation(markdown_content, prepared_title, metadata)
    post = loads_post(markdown_content, handler=SimpleYamlHandler())
    post.metadata["title"] = prepared_h1
    reconciled_metadata = {**metadata, "title": prepared_h1} if metadata is not None else None
    return PreparedEditTitleReconciliation(dump_frontmatter(post), prepared_h1, reconciled_metadata)


def _markdown_heading_level(line: str) -> int | None:
    indent = len(line) - len(line.lstrip(" "))
    if indent > 3:
        return None
    candidate = line[indent:]
    if not candidate.startswith("#"):
        return None
    level = len(candidate) - len(candidate.lstrip("#"))
    if level > 6:
        return None
    rest = candidate[level:]
    return level if not rest or rest.startswith((" ", "\t")) else None


def _fence_marker(line: str) -> tuple[str, int, str] | None:
    indent = len(line) - len(line.lstrip(" "))
    if indent > 3:
        return None
    candidate = line[indent:]
    if not candidate or candidate[0] not in ("`", "~"):
        return None
    marker = candidate[0]
    marker_length = len(candidate) - len(candidate.lstrip(marker))
    if marker_length < 3:
        return None
    return marker, marker_length, candidate[marker_length:]


def _fenced_code_line_flags(lines: list[str]) -> list[bool]:
    flags: list[bool] = []
    open_marker: str | None = None
    open_length = 0
    for line in lines:
        marker = _fence_marker(line)
        if open_marker is None:
            if marker is None:
                flags.append(False)
                continue
            marker_char, marker_length, suffix = marker
            if marker_char == "`" and "`" in suffix:
                flags.append(False)
                continue
            flags.append(True)
            open_marker = marker_char
            open_length = marker_length
            continue
        flags.append(True)
        if marker is not None:
            marker_char, marker_length, suffix = marker
            if marker_char == open_marker and marker_length >= open_length and not suffix.strip():
                open_marker = None
                open_length = 0
    return flags


# The Markdown scanner's line terminators. Section edits split on the same rule,
# so the scanner's line positions address the same lines.
_LINE_TERMINATOR = re.compile(r"\r\n|\r|\n")
_LINE_WITH_END = re.compile(r"[^\r\n]*(?:\r\n|\r|\n)|[^\r\n]+\Z")


def _lines_keeping_ends(text: str) -> list[str]:
    """Split a document into lines that keep their own terminators.

    A trailing terminator adds no extra line, matching the scanner's line count,
    and joining the lines with "" gives the document back byte for byte.
    """
    return _LINE_WITH_END.findall(text)


def _splice_lines(text: str, start: int, end: int, inserted: list[str]) -> str:
    """Replace lines [start, end) of `text` with `inserted` (lines without terminators).

    Untouched lines keep their bytes. Inserted lines take the document's own line
    ending, an edit at the end keeps whether the document ended with a newline,
    and a line that had no terminator gets one before text follows it.
    """
    lines = _lines_keeping_ends(text)
    first_ending = _LINE_TERMINATOR.search(text)
    newline = first_ending.group(0) if first_ending else "\n"
    head, tail = lines[:start], lines[end:]
    body = [line + newline for line in inserted]
    if body and head and not _LINE_TERMINATOR.search(head[-1]):
        head[-1] += newline
    if body and not tail and lines and not _LINE_TERMINATOR.search(lines[-1]):
        body[-1] = body[-1].removesuffix(newline)
    return "".join([*head, *body, *tail])


def _locate_edit_section(current_content: str, section: str) -> SectionSpan:
    """Resolve an edit's section with the selector reads use.

    "Decisions" matches that heading at any level, "Auth/Decisions" one under
    "Auth", and "Decisions[1]" the second of two; "## Decisions" still works.
    A miss, an ambiguous name, or an unindexed duplicate refuses the edit.
    """
    selector = parse_section_selector(section)
    if selector is None:
        raise ValueError(f"Section '{section}' is not a heading name.")
    located = locate_section(current_content, selector)
    if isinstance(located, NoteSliceError):
        raise ValueError(
            f"{located.message} Read the note and use the exact heading, including any "
            "trailing tags or text. Use append with a heading and content to create a new "
            "section."
        )
    return located


def _trim_blank_edges(lines: list[str]) -> list[str]:
    """Drop blank lines at both ends; the section keeps its own spacing instead."""
    start = 0
    while start < len(lines) and not lines[start].strip():
        start += 1
    end = len(lines)
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def _restated_heading_lines(replacement: list[str], span: SectionSpan) -> int:
    """How many opening lines of a replacement restate the section's own heading.

    The scanner reads the heading, so the closing-hash ('## Decisions ##') and
    setext ('Decisions' over '---') spellings match the same heading text.
    """
    sections = scan_sections("\n".join(replacement))
    if not sections:
        return 0
    first = sections[0]
    if first.start_line != 1 or first.level != span.level or first.heading != span.heading:
        return 0
    return first.heading_end_line


def replace_section_content(
    current_content: str,
    section_header: str,
    new_content: str,
    replace_subsections: bool = True,
) -> str:
    lines = _lines_keeping_ends(current_content)
    span = _locate_edit_section(current_content, section_header)
    end = span.end if replace_subsections else span.subsections_start
    replacement = _trim_blank_edges(_LINE_TERMINATOR.split(new_content))
    # Models often send the heading back with its new body; the heading stays once.
    restated = _restated_heading_lines(replacement, span)
    if restated:
        replacement = _trim_blank_edges(replacement[restated:])
    # Trigger: the replaced span opened or closed with a blank line.
    # Why: the blank line under a heading and the one before the next heading are
    #      the section's layout, not its content; dropping them glues a table to
    #      its heading.
    # Outcome: the replacement is trimmed and the original spacing is kept.
    replaced = lines[span.body_start : end]
    leading = [""] if replaced and not replaced[0].strip() else []
    trailing = [""] if len(replaced) > 1 and not replaced[-1].strip() else []
    body = [*leading, *replacement, *trailing] if replacement else leading
    return _splice_lines(current_content, span.body_start, end, body)


# A Markdown list item line: a bullet (-, *, +) or an ordered marker (1. or 1)).
_LIST_ITEM_LINE = re.compile(r"^\s*(?:[-*+]|\d{1,9}[.)])(?:\s|$)")


def insert_relative_to_section(
    current_content: str,
    section_header: str,
    new_content: str,
    position: str,
) -> str:
    lines = _lines_keeping_ends(current_content)
    span = _locate_edit_section(current_content, section_header)
    insert_lines = _LINE_TERMINATOR.split(new_content.rstrip("\r\n"))
    if position == "before":
        before = lines[: span.heading_start]
        if before and before[-1].strip():
            insert_lines = ["", *insert_lines]
        return _splice_lines(
            current_content, span.heading_start, span.heading_start, [*insert_lines, ""]
        )
    # Trigger: insert_after_section addresses a section, not its heading.
    # Why: splicing under the heading put the section's own body under whatever
    #      heading the caller inserted (basic-memory-cloud#2883).
    # Outcome: the content lands after the section's whole body, subsections
    #      included, before the next heading of the same or higher level, or at
    #      the end of the note.
    block = _trim_blank_edges(insert_lines)
    if not block:
        return current_content
    at = span.end
    while at > span.body_start and not lines[at - 1].strip():
        at -= 1
    follows = span.end < len(lines)
    # Trigger: both the section's last body line and the inserted last line are
    #   list items.
    # Why: a blank line between them splits one Markdown list into two (#1720).
    # Outcome: the item joins that list tightly; every other insert is separated
    #   from the body above it by one blank line.
    tight = (
        at > span.body_start
        and _LIST_ITEM_LINE.match(lines[at - 1]) is not None
        and _LIST_ITEM_LINE.match(block[-1]) is not None
    )
    inserted = [*block, ""] if follows else list(block)
    if not tight:
        inserted.insert(0, "")
    return _splice_lines(current_content, at, span.end, inserted)


def _joins_into_setext_heading(body_before: str, text_after: str) -> bool:
    """Return whether joining the texts on one newline would create a setext heading.

    A setext underline turns the paragraph text directly above it into an H1 or H2, and a
    blank line is the only thing that stops it. So appending `---` (meant as a thematic
    break) right after a paragraph silently rewrites that paragraph into a heading, and
    the section parser then sees a heading nobody wrote (#1585). Every other join stays a
    single newline: a blank line between list items would turn a tight list into a loose
    one, and ATX headings, list items and quotes can already interrupt a paragraph.

    ``body_before`` is the Markdown body text that ends at the join, with no frontmatter;
    callers decide that, because only they know whether their text is a whole note or a
    fragment inside a body.
    """
    # Whether a join creates a setext heading depends on block context no line pattern
    # captures: `2. item` after a paragraph is lazy continuation, a line inside an open
    # fence or HTML block is not a paragraph, and `> ---` or an indented `---` can
    # underline a paragraph inside a quote or list item. So markdown-it parses the
    # joined body and decides; the edited note is parsed in full right after anyway.
    before = body_before.removesuffix("\n")
    underline_line = len(document_lines(before + "\n"))
    return setext_heading_underlined_at(before + "\n" + text_after, underline_line)


def _markdown_body(document: str) -> str:
    """Return a whole note's Markdown body: the text EntityParser parses after frontmatter."""
    return remove_frontmatter(document, strip=False) if has_frontmatter(document) else document


def _edit_join_separator(text_before: str, text_after: str, *, body_before: str) -> str:
    """Newlines that join an edit's text to its neighbor without changing either one."""
    line_break = "\n" if text_before and not text_before.endswith("\n") else ""
    # Trigger: a paragraph line would sit directly above a setext underline.
    # Why: a single newline would promote that paragraph to a heading.
    # Outcome: a blank line keeps the paragraph a paragraph and the underline a break.
    if _joins_into_setext_heading(body_before, text_after):
        return line_break + "\n"
    return line_break


def _prepend_separator(content: str, text_after: str, *, body_before: str) -> str:
    """Join prepended content to the body it now opens.

    Trigger: the body opens with an ATX heading.
    Why: "Prepended line.\\n# Title" renders, but runs the text into the heading
        with no blank line, unlike any hand-written note (#1815).
    Outcome: a blank line before the heading; every other join is unchanged.
    """
    separator = _edit_join_separator(content, text_after, body_before=body_before)
    first_line = text_after.lstrip("\n").split("\n", 1)[0]
    if _markdown_heading_level(first_line) is not None and not content.endswith("\n\n"):
        return "\n\n" if not content.endswith("\n") else "\n"
    return separator


def _prepend_after_frontmatter(current_content: str, content: str) -> str:
    if has_frontmatter(current_content):
        frontmatter_data = parse_frontmatter(current_content)
        body_content = remove_frontmatter(current_content)
        # The prepended content opens the existing body, so it is a body fragment: any
        # `---` block inside it is Markdown, not frontmatter.
        separator = _prepend_separator(content, body_content, body_before=content)
        new_body = content + separator + body_content
        yaml_frontmatter = yaml.dump(
            frontmatter_data, Dumper=SimpleSafeDumper, sort_keys=False, allow_unicode=True
        )
        return f"---\n{yaml_frontmatter}---\n\n{new_body.strip()}"
    # Without existing frontmatter the prepended content opens the note itself, so a
    # frontmatter block at its start becomes the note's frontmatter.
    separator = _prepend_separator(content, current_content, body_before=_markdown_body(content))
    return content + separator + current_content


# Bound replacement amplification without imposing a size policy on attachments
# or other note operations. This is the result's UTF-8 size, including frontmatter.
MAX_FIND_REPLACE_OUTPUT_BYTES = 16 * 1024 * 1024


def apply_edit_operation(
    current_content: str,
    operation: str,
    content: str,
    section: str | None = None,
    find_text: str | None = None,
    expected_replacements: int = 1,
    replace_subsections: bool = True,
) -> str:
    if operation == "append":
        separator = _edit_join_separator(
            current_content, content, body_before=_markdown_body(current_content)
        )
        return current_content + separator + content
    if operation == "prepend":
        return _prepend_after_frontmatter(current_content, content)
    if operation == "set_metadata":
        # The metadata merge happens after this, independent of the operation.
        return current_content
    if operation == "find_replace":
        if not find_text:
            raise ValueError("find_text is required for find_replace operation")
        if not find_text.strip():
            raise ValueError("find_text cannot be empty or whitespace only")
        actual_count = current_content.count(find_text)
        if actual_count != expected_replacements:
            if actual_count == 0:
                raise ValueError(f"Text to replace not found: '{find_text}'")
            raise ValueError(
                f"Expected {expected_replacements} occurrences of '{find_text}', "
                f"but found {actual_count}"
            )
        # Count the result before replacing: small inputs can otherwise multiply
        # into an allocation large enough to exhaust a hosted worker's memory.
        projected_bytes = len(current_content.encode("utf-8")) + actual_count * (
            len(content.encode("utf-8")) - len(find_text.encode("utf-8"))
        )
        if projected_bytes > MAX_FIND_REPLACE_OUTPUT_BYTES:
            raise ValueError(
                f"find_replace output exceeds {MAX_FIND_REPLACE_OUTPUT_BYTES} UTF-8 bytes "
                f"(projected {projected_bytes}); use a smaller replacement or edit a smaller note"
            )
        return current_content.replace(find_text, content)
    if operation == "replace_section":
        if not section:
            raise ValueError("section is required for replace_section operation")
        if not section.strip():
            raise ValueError("section cannot be empty or whitespace only")
        return replace_section_content(
            current_content, section, content, replace_subsections=replace_subsections
        )
    if operation in ("insert_before_section", "insert_after_section"):
        if not section:
            raise ValueError("section is required for insert section operations")
        if not section.strip():
            raise ValueError("section cannot be empty or whitespace only")
        position = "before" if operation == "insert_before_section" else "after"
        return insert_relative_to_section(current_content, section, content, position)
    raise ValueError(f"Unsupported operation: {operation}")


# title and permalink get reworked after the merge in prepare_edit_entity_content —
# title by H1 reconciliation, permalink by the collision-suffixing resolver. Either can
# hand back a value the caller did not ask for, so a metadata merge that set them would
# be silently reverted. `type` has no such second opinion: prepare_edit_entity_content
# just reads it back out of the frontmatter, so writing it there is how you set it.
_METADATA_IDENTITY_FIELDS = frozenset({"title", "permalink"})
_NOTE_TYPE_ADAPTER = TypeAdapter(NoteType)


def _merge_metadata_into_markdown(markdown_content: str, metadata: dict[str, Any]) -> str:
    """Merge caller-supplied fields into a markdown string's YAML frontmatter.

    Identity fields (title/permalink) are dropped from the merge; every other key,
    ``type`` included, overwrites the existing frontmatter value or is added new. The
    note body, and any frontmatter keys not present in ``metadata``, are left untouched.
    """
    null_keys = sorted(key for key, value in metadata.items() if value is None)
    if null_keys:
        # A null value would be filtered out of the indexed entity metadata right after
        # this merge, silently losing the field even though key deletion is unsupported.
        raise ValueError(
            "metadata values cannot be null (key deletion is not supported): "
            + ", ".join(null_keys)
        )
    sanitized = {k: v for k, v in metadata.items() if k not in _METADATA_IDENTITY_FIELDS}
    if not sanitized:
        return markdown_content
    if "type" in sanitized:
        raw_note_type = sanitized["type"]
        if not isinstance(raw_note_type, str):
            raise ValueError("metadata type must be a string")
        # `type` now changes the note's classification, so it must cross the
        # same normalization and length boundary as write_note's note_type.
        sanitized["type"] = _NOTE_TYPE_ADAPTER.validate_python(raw_note_type)
    return rewrite_frontmatter_fields(markdown_content, updates=sanitized)


def rewrite_frontmatter_fields(
    markdown_content: str,
    *,
    updates: dict[str, Any],
    removals: frozenset[str] = frozenset(),
) -> str:
    """Set and remove frontmatter keys while leaving the note body byte-for-byte intact.

    Section offsets are computed against the body, so callers that patch an
    already-parsed note rely on the body round-tripping unchanged.
    """
    has_existing_frontmatter = has_frontmatter(markdown_content)
    if has_existing_frontmatter:
        current_metadata = parse_frontmatter(markdown_content)
        body = remove_frontmatter(markdown_content, strip=False)
    else:
        current_metadata = {}
        body = markdown_content

    merged_metadata = deepcopy(current_metadata)
    merged_metadata.update(updates)
    for key in removals:
        merged_metadata.pop(key, None)

    post = frontmatter.Post(body)
    post.metadata.update(merged_metadata)
    # Trigger: the note already had frontmatter, so the strip=False body starts with
    # whatever followed the closing fence (a blank line, CRLF, or nothing).
    # Why: dump_frontmatter's default blank separator would add a line to the body.
    # Outcome: reattach the body verbatim; only a note without frontmatter gets one.
    return dump_frontmatter(post, body_separator="" if has_existing_frontmatter else "\n")


async def prepare_edit_entity_content(
    dependencies: NotePreparationDependencies,
    entity: Entity,
    current_content: str,
    *,
    operation: str,
    content: str,
    section: str | None = None,
    find_text: str | None = None,
    expected_replacements: int = 1,
    replace_subsections: bool = True,
    metadata: dict[str, Any] | None = None,
    skip_conflict_check: bool = False,
    session: AsyncSession | None = None,
) -> PreparedEntityWrite:
    file_path = Path(entity.file_path)
    # Trigger: the documented metadata-only pattern is empty append/prepend plus metadata.
    # Why: an empty append still appends "\n" to a body without a trailing newline, so a
    # request advertised as frontmatter-only would mutate the body it promised to keep.
    # Outcome: skip the content operation entirely and merge into the current text.
    metadata_only_edit = bool(metadata) and operation in ("append", "prepend") and not content
    if metadata_only_edit:
        markdown_content = current_content
    else:
        markdown_content = apply_edit_operation(
            current_content,
            operation,
            content,
            section,
            find_text,
            expected_replacements,
            replace_subsections,
        )
    # Merge before frontmatter-derived resolution below so merged keys land in the
    # indexed entity metadata in the same pass — see _merge_metadata_into_markdown.
    if metadata:
        markdown_content = _merge_metadata_into_markdown(markdown_content, metadata)
    title = entity.title
    note_type = entity.note_type
    permalink = entity.permalink
    metadata = entity.entity_metadata
    if has_frontmatter(markdown_content):
        content_frontmatter = parse_frontmatter(markdown_content)
        if "title" in content_frontmatter:
            title = _coerce_to_string(content_frontmatter["title"])
        if "type" in content_frontmatter:
            note_type = _coerce_to_string(content_frontmatter["type"])
        content_permalink = _frontmatter_permalink(content_frontmatter.get("permalink"))
        if content_permalink is not None:
            permalink = await resolve_permalink(
                dependencies,
                file_path,
                _build_frontmatter_markdown(title, note_type, content_permalink),
                skip_conflict_check=skip_conflict_check,
                session=session,
            )
        normalized_metadata = normalize_frontmatter_metadata(content_frontmatter or {})
        metadata = {
            key: value for key, value in normalized_metadata.items() if value is not None
        } or None
    if permalink is None:
        permalink = await resolve_permalink(
            dependencies,
            file_path,
            skip_conflict_check=skip_conflict_check,
            session=session,
        )
    post = loads_post(markdown_content, handler=SimpleYamlHandler())
    if post.metadata.get("permalink") != permalink:
        post.metadata["permalink"] = permalink
        markdown_content = dump_frontmatter(post)
    reconciliation = reconcile_prepared_edit_title_from_h1(
        original_markdown=current_content,
        markdown_content=markdown_content,
        current_title=entity.title,
        prepared_title=title,
        metadata=metadata,
    )
    return await _build_prepared_write(
        dependencies,
        file_path=file_path,
        markdown_content=reconciliation.markdown_content,
        content_type=entity.content_type,
        permalink=permalink,
        preserved_created_at=entity.created_at,
    )


async def prepare_move_entity_content(
    dependencies: NotePreparationDependencies,
    entity: Entity,
    current_content: str,
    destination_path: str,
    *,
    should_update_permalink: bool | None = None,
    session: AsyncSession | None = None,
) -> PreparedEntityMove:
    from basic_memory.indexing.accepted_note_search import accepted_search_content_from_markdown

    file_path = Path(normalize_note_move_destination_path(destination_path))
    # A move re-encodes the note it read from storage, so the NUL strip belongs here
    # too: the moved note's checksum must describe the bytes it will store.
    markdown_content = strip_nul_bytes(current_content)
    permalink = entity.permalink
    # A move needs the YAML classification before resolving its permalink.
    # Parse the body only after the final frontmatter is known.
    _, frontmatter_state = classify_frontmatter(file_path, markdown_content)
    update_permalink = should_update_permalink
    if update_permalink is None:
        update_permalinks_on_move = bool(
            dependencies.app_config and dependencies.app_config.update_permalinks_on_move
        )
        update_permalink = update_permalinks_on_move or entity.permalink is None
    # A malformed leading fence is canonical body content, not writable metadata.
    # Preserve its established semantic identity across moves; legacy null rows still
    # receive a database permalink so every indexed Markdown note has an identity.
    if update_permalink and (frontmatter_state != "malformed" or permalink is None):
        permalink = await resolve_permalink(
            dependencies, file_path, current_file_path=entity.file_path, session=session
        )
    if permalink is None:  # pragma: no cover - update_permalink repairs legacy null rows
        raise ValueError(f"Markdown note is missing a canonical permalink: {entity.file_path}")
    if frontmatter_state != "malformed":
        post = loads_post(markdown_content, handler=SimpleYamlHandler())
        if post.metadata.get("permalink") != permalink:
            post.metadata["permalink"] = permalink
            markdown_content = dump_frontmatter(post)
    entity_markdown = await dependencies.entity_parser.parse_markdown_content(
        file_path=file_path,
        content=markdown_content,
        ctime=entity.created_at.timestamp() if entity.created_at is not None else None,
    )
    return PreparedEntityMove(
        file_path=file_path,
        markdown_content=markdown_content,
        search_content=accepted_search_content_from_markdown(markdown_content),
        permalink=permalink,
        observations=tuple(
            AcceptedObservationWrite(
                content=observation.content,
                category=observation.category,
                context=observation.context,
                tags=observation.tags,
                temporal=tuple(observation.temporal),
            )
            for observation in entity_markdown.observations
        ),
        sections=accepted_section_writes(entity_markdown),
        relations=tuple(
            AcceptedRelationWrite(
                relation_type=relation.type,
                target_name=relation.target,
                context=relation.context,
            )
            for relation in entity_markdown.relations
            if not climbs_out_of_project(relation.target, file_path.as_posix())
        ),
    )


def paths_share_storage_target(file_service: FileService, left: Path, right: Path) -> bool:
    left_path = file_service.base_path / left
    right_path = file_service.base_path / right
    if not left_path.exists() or not right_path.exists():
        return False
    try:
        return left_path.samefile(right_path)
    except OSError:
        return False


async def verify_move_destination_absent(
    dependencies: NotePreparationDependencies,
    *,
    source_file_path: str,
    destination_file_path: str,
) -> None:
    source = Path(source_file_path)
    destination = Path(normalize_note_move_destination_path(destination_file_path))
    if (
        source != destination
        and await dependencies.file_service.exists(destination)
        and not paths_share_storage_target(dependencies.file_service, source, destination)
    ):
        raise EntityAlreadyExistsError(
            f"file already exists at destination path: {destination.as_posix()}"
        )


async def verify_note_target_writable(
    dependencies: NotePreparationDependencies,
    file_path: str,
) -> None:
    """Refuse a local note write whose destination the filesystem will not accept.

    Trigger: local runtimes accept the note in the database and write the file
    afterwards, so an unwritable destination used to surface only after the
    accept, as a phantom note.
    Why: one advisory metadata probe before the accept (see
    ``note_target_writability``) refuses the clear case instead of committing
    bytes that can never be materialized.
    Outcome: ``PermissionError`` carrying the reason, errno and path; nothing has
    been persisted when it is raised.
    """
    reason = note_target_writability.note_target_unwritable_reason(
        dependencies.file_service.base_path, file_path
    )
    if reason is not None:
        raise PermissionError(errno.EACCES, reason, file_path)


async def resolve_deferred_self_relation(
    dependencies: NotePreparationDependencies,
    target: str,
    entity: Entity,
    session: AsyncSession | None = None,
) -> Entity | None:
    # Background resolution excludes self-edges, so path targets must resolve
    # here, against this note's own path, before wikilink alias parsing can
    # reinterpret filename bytes.
    if is_path_target(target):
        return (
            entity
            if resolve_project_path(target, entity.file_path) == f"/{entity.file_path}"
            else None
        )
    clean_target = target.strip()
    if clean_target.startswith("[[") and clean_target.endswith("]]"):
        clean_target = clean_target[2:-2].strip()
    if "|" in clean_target:
        clean_target = clean_target.split("|", 1)[0].strip()
    candidates = {entity.file_path}
    if entity.permalink:
        candidates.add(entity.permalink)
    if entity.file_path.endswith(".md"):
        candidates.add(entity.file_path[:-3])
    if clean_target in candidates:
        return entity
    if clean_target != entity.title:
        return None
    async with db.scoped_session(dependencies.session_maker, session) as active_session:
        matches = await dependencies.entity_repository.get_by_title(
            active_session, clean_target, load_relations=False
        )
    return entity if len(matches) == 1 and matches[0].id == entity.id else None


@dataclass(frozen=True, slots=True)
class NotePreparation:
    """Method-shaped adapter for accepted-note preparation protocols."""

    dependencies: NotePreparationDependencies

    async def detect_file_path_conflicts(
        self, file_path: str, skip_check: bool = False, session: AsyncSession | None = None
    ) -> list[str]:
        return await detect_file_path_conflicts(
            self.dependencies, file_path, skip_check=skip_check, session=session
        )

    async def resolve_permalink(
        self,
        file_path: Permalink | Path,
        markdown: EntityMarkdown | None = None,
        skip_conflict_check: bool = False,
        current_file_path: str | None = None,
        session: AsyncSession | None = None,
    ) -> str:
        return await resolve_permalink(
            self.dependencies,
            file_path,
            markdown,
            skip_conflict_check=skip_conflict_check,
            current_file_path=current_file_path,
            session=session,
        )

    async def prepare_create_entity_content(
        self,
        schema: EntitySchema,
        *,
        check_storage_exists: bool = True,
        skip_conflict_check: bool = False,
        session: AsyncSession | None = None,
    ) -> PreparedEntityWrite:
        return await prepare_create_entity_content(
            self.dependencies,
            schema,
            check_storage_exists=check_storage_exists,
            skip_conflict_check=skip_conflict_check,
            session=session,
        )

    async def prepare_update_entity_content(
        self,
        entity: Entity,
        schema: EntitySchema,
        existing_content: str,
        *,
        skip_conflict_check: bool = False,
        replace_frontmatter: bool = False,
        session: AsyncSession | None = None,
    ) -> PreparedEntityWrite:
        return await prepare_update_entity_content(
            self.dependencies,
            entity,
            schema,
            existing_content,
            skip_conflict_check=skip_conflict_check,
            replace_frontmatter=replace_frontmatter,
            session=session,
        )

    async def prepare_edit_entity_content(
        self,
        entity: Entity,
        current_content: str,
        *,
        operation: str,
        content: str,
        section: str | None = None,
        find_text: str | None = None,
        expected_replacements: int = 1,
        replace_subsections: bool = True,
        metadata: dict[str, Any] | None = None,
        skip_conflict_check: bool = False,
        session: AsyncSession | None = None,
    ) -> PreparedEntityWrite:
        return await prepare_edit_entity_content(
            self.dependencies,
            entity,
            current_content,
            operation=operation,
            content=content,
            section=section,
            find_text=find_text,
            expected_replacements=expected_replacements,
            replace_subsections=replace_subsections,
            metadata=metadata,
            skip_conflict_check=skip_conflict_check,
            session=session,
        )

    async def prepare_move_entity_content(
        self,
        entity: Entity,
        current_content: str,
        destination_path: str,
        *,
        should_update_permalink: bool | None = None,
        session: AsyncSession | None = None,
    ) -> PreparedEntityMove:
        return await prepare_move_entity_content(
            self.dependencies,
            entity,
            current_content,
            destination_path,
            should_update_permalink=should_update_permalink,
            session=session,
        )

    async def verify_move_destination_absent(
        self, *, source_file_path: str, destination_file_path: str
    ) -> None:
        await verify_move_destination_absent(
            self.dependencies,
            source_file_path=source_file_path,
            destination_file_path=destination_file_path,
        )

    async def verify_note_target_writable(self, file_path: str) -> None:
        await verify_note_target_writable(self.dependencies, file_path)

    async def resolve_deferred_self_relation(
        self, target: str, entity: Entity, session: AsyncSession | None = None
    ) -> Entity | None:
        return await resolve_deferred_self_relation(
            self.dependencies, target, entity, session=session
        )
