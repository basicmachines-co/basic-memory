"""V2 entity and project schemas with ID-first design."""

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, ConfigDict, model_validator

from basic_memory.runtime.storage import runtime_file_path_is_markdown_note
from basic_memory.schemas.response import ObservationResponse, RelationResponse


class EntityResolveRequest(BaseModel):
    """Request to resolve a string identifier inside one target project.

    Supports resolution of:
    - Permalinks (e.g., "specs/search")
    - Titles (e.g., "Search Specification")
    - File paths (e.g., "specs/search.md")

    When source_path is provided, resolution prefers notes closer to the source
    within the same project. Qualified references never change the target project.
    """

    identifier: str = Field(
        ...,
        description="Entity identifier to resolve (permalink, title, or file path)",
        min_length=1,
        max_length=500,
    )
    source_path: Optional[str] = Field(
        None,
        description="Path of the source file containing the link (for context-aware resolution)",
        max_length=500,
    )
    strict: bool = Field(
        False,
        description="If True, only exact matches are allowed (no fuzzy search fallback)",
    )
    literal_path: bool = Field(
        False,
        description=(
            "If True, an identifier that names a file is that path inside the target "
            "project and nothing else: a missing 'main/docs/note.md' is not found, "
            "rather than resolving the shorter 'docs/note.md' or its permalink"
        ),
    )


class EntityResolveResponse(BaseModel):
    """Response from project-scoped entity resolution.

    The owning project always matches the target project in the request route.
    """

    external_id: str = Field(..., description="External UUID (primary API identifier)")
    entity_id: int = Field(..., description="Numeric entity ID (internal identifier)")
    project_external_id: str = Field(..., description="External UUID of the owning project")
    permalink: Optional[str] = Field(None, description="Entity permalink")
    file_path: str = Field(..., description="Relative file path")
    title: str = Field(..., description="Entity title")
    resolution_method: Literal["external_id", "permalink", "title", "path", "search"] = Field(
        ..., description="How the identifier was resolved"
    )


class LinkResolveRequest(BaseModel):
    """Request to resolve a wikilink from one explicit source project."""

    identifier: str = Field(
        ...,
        description="Wikilink or identifier to resolve from the source project",
        min_length=1,
        max_length=500,
    )
    source_path: Optional[str] = Field(
        None,
        description="Path of the source note within the route project",
        max_length=500,
    )
    strict: bool = Field(
        False,
        description="If True, only exact matches are allowed (no fuzzy search fallback)",
    )


class LinkResolveResponse(BaseModel):
    """Response from source-aware wikilink resolution.

    Hosted callers must separately authorize ``target_project_external_id`` before exposing
    target metadata. Authorization of the source project in the request route is not sufficient.
    """

    external_id: str = Field(..., description="External UUID of the resolved entity")
    entity_id: int = Field(..., description="Numeric entity ID (internal identifier)")
    target_project_external_id: str = Field(
        ...,
        description="External UUID of the resolved target project; authorize it separately",
    )
    permalink: Optional[str] = Field(None, description="Resolved entity permalink")
    file_path: str = Field(..., description="Resolved entity path in the target project")
    title: str = Field(..., description="Resolved entity title")
    resolution_method: Literal["external_id", "permalink", "title", "path", "search"] = Field(
        ..., description="How the wikilink was resolved"
    )


# A batch resolves every target from one shared session, so it stays small enough that
# one request cannot hold a connection for an unbounded time.
MAX_LINK_RESOLVE_BATCH = 100


class LinkResolveBatchTarget(BaseModel):
    """One wikilink to resolve inside a batch request.

    Same limits as ``LinkResolveRequest``, plus no ``strict`` field: every target is
    strict, because a batch answers a whole page of links and must not guess.
    """

    identifier: str = Field(
        ...,
        description="Wikilink or identifier to resolve from the source project",
        min_length=1,
        max_length=500,
    )
    source_path: Optional[str] = Field(
        None,
        description="Path of the source note within the route project",
        max_length=500,
    )


class LinkResolveBatchRequest(BaseModel):
    """Request to resolve many wikilinks from one explicit source project.

    Targets are answered in request order, and a repeated target is legal: callers
    paste note bodies that link the same note more than once.
    """

    targets: List[LinkResolveBatchTarget] = Field(
        ...,
        min_length=1,
        max_length=MAX_LINK_RESOLVE_BATCH,
        description="Wikilinks to resolve, at most MAX_LINK_RESOLVE_BATCH, in answer order",
    )


class LinkResolveBatchResolved(BaseModel):
    """One target the batch resolved."""

    status: Literal[200] = 200
    identifier: str = Field(..., description="The target's identifier, echoed back")
    source_path: Optional[str] = Field(
        None, description="The target's source path within the route project, echoed back"
    )
    link: LinkResolveResponse


class LinkResolveBatchMissing(BaseModel):
    """One target that resolved to nothing."""

    status: Literal[404] = 404
    identifier: str = Field(..., description="The target's identifier, echoed back")
    source_path: Optional[str] = Field(
        None, description="The target's source path within the route project, echoed back"
    )
    detail: str = Field(..., description="Why the target is missing, as the single route says it")


class LinkResolveBatchAmbiguous(BaseModel):
    """One target whose name matches several notes."""

    status: Literal[409] = 409
    identifier: str = Field(..., description="The target's identifier, echoed back")
    source_path: Optional[str] = Field(
        None, description="The target's source path within the route project, echoed back"
    )
    detail: str = Field(..., description="Which notes are ambiguous, as the single route says it")


type LinkResolveBatchItem = Annotated[
    LinkResolveBatchResolved | LinkResolveBatchMissing | LinkResolveBatchAmbiguous,
    Field(discriminator="status"),
]


class LinkResolveBatchResponse(BaseModel):
    """The answer for every target, in request order and with duplicates kept.

    Each item carries its own outcome, so one missing or ambiguous target leaves its
    siblings unanswered for nothing. Hosted callers must separately authorize each
    item's ``target_project_external_id`` before exposing target metadata.
    """

    items: List[LinkResolveBatchItem] = Field(
        ...,
        description="One item per request target, same length and order as ``targets``",
    )


class IndexFileRequest(BaseModel):
    """Request to index a single markdown file that exists on disk.

    Used as a recovery path when an identifier fails resolution but maps to a
    file written directly to disk that the watcher has not indexed yet (#581).
    """

    file_path: str = Field(
        ...,
        description="Markdown file path to index (relative to project root)",
        min_length=1,
        max_length=500,
    )


class MoveEntityRequestV2(BaseModel):
    """V2 request schema for moving an entity to a new file location.

    In V2 API, the entity ID is provided in the URL path, so this request
    only needs the destination path.
    """

    destination_path: str = Field(
        ...,
        description="New file path for the entity (relative to project root)",
        min_length=1,
        max_length=500,
    )


class MoveDirectoryRequestV2(BaseModel):
    """V2 request schema for moving an entire directory to a new location.

    This moves all entities within a source directory to a destination directory
    while maintaining project consistency and updating database references.
    """

    source_directory: str = Field(
        ...,
        description="Source directory path (relative to project root)",
        min_length=1,
        max_length=500,
    )
    destination_directory: str = Field(
        ...,
        description="Destination directory path (relative to project root)",
        min_length=1,
        max_length=500,
    )


class DeleteDirectoryRequestV2(BaseModel):
    """V2 request schema for deleting all entities in a directory.

    This deletes all entities within a directory, removing them from the
    database and file system.
    """

    directory: str = Field(
        ...,
        description="Directory path to delete (relative to project root)",
        min_length=1,
        max_length=500,
    )


class EntityResponseV2(BaseModel):
    """V2 entity response with external_id as the primary API identifier.

    This response format emphasizes the external_id (UUID) as the primary API identifier,
    with the numeric id maintained for internal reference.
    """

    # External UUID first - this is the primary API identifier in v2
    external_id: str = Field(..., description="External UUID (primary API identifier)")
    # Internal numeric ID
    id: int = Field(..., description="Numeric entity ID (internal identifier)")

    # Core entity fields
    title: str = Field(..., description="Entity title")
    note_type: str = Field(..., description="Note type (from frontmatter 'type' field)")
    content_type: str = Field(default="text/markdown", description="Content MIME type")

    # Secondary identifiers (for compatibility and convenience)
    permalink: Optional[str] = Field(None, description="Entity permalink (may change)")
    file_path: str = Field(..., description="Relative file path (may change)")

    # Content and metadata
    content: Optional[str] = Field(None, description="Entity content")
    entity_metadata: Optional[Dict] = Field(None, description="Entity metadata")

    # Relationships
    observations: List[ObservationResponse] = Field(
        default_factory=list, description="Entity observations"
    )
    relations: List[RelationResponse] = Field(default_factory=list, description="Entity relations")

    # Timestamps
    created_at: datetime = Field(..., description="Creation timestamp")
    updated_at: datetime = Field(..., description="Last update timestamp")

    # User tracking (cloud only, null for local/CLI usage)
    created_by: Optional[str] = Field(None, description="User profile ID of creator")
    last_updated_by: Optional[str] = Field(None, description="User profile ID of last editor")

    # A file that is not a note has no note_content row, so its own checksum is the
    # one a caller can verify. Notes carry `db_checksum` instead.
    checksum: Optional[str] = Field(None, description="Checksum of a file that is not a note")

    # Accepted note_content state. These are present for markdown note routes that
    # use the accepted-note runtime and null for legacy indexed entity responses.
    db_version: Optional[int] = Field(None, description="Accepted note_content DB version")
    db_checksum: Optional[str] = Field(None, description="Accepted note_content checksum")
    file_version: Optional[int] = Field(None, description="Materialized file version")
    file_checksum: Optional[str] = Field(None, description="Materialized file checksum")
    file_write_status: Optional[str] = Field(None, description="Materialized file write status")
    last_source: Optional[str] = Field(None, description="Last accepted note_content source")
    file_updated_at: Optional[datetime] = Field(
        None, description="Timestamp of the last materialized file update"
    )
    last_materialization_error: Optional[str] = Field(
        None, description="Most recent note materialization error"
    )
    sync_error: Optional[str] = Field(None, description="Current note sync error")

    # Slice metadata (SPEC-47 / #1403). Set only when the request asked for a
    # section=, lines=, or max_tokens= slice, in which case `content` is the
    # slice and line numbers count over the full stored document, frontmatter
    # included. All None on unsliced responses, so every other producer of this
    # model is untouched.
    section: Optional[str] = Field(
        None,
        description="Canonical heading path of the returned section slice "
        "(bracket-suffixed when a duplicate heading was addressed)",
    )
    content_start_line: Optional[int] = Field(
        None, description="Document-absolute 1-indexed first line of the returned content"
    )
    content_end_line: Optional[int] = Field(
        None, description="Document-absolute 1-indexed last line of the returned content"
    )
    content_total_lines: Optional[int] = Field(
        None, description="Total line count of the full stored document"
    )
    content_truncated: Optional[bool] = Field(
        None, description="Whether max_tokens truncated the returned content"
    )
    content_continue_line: Optional[int] = Field(
        None, description="First line omitted by truncation; resume line reads here"
    )

    # V2-specific metadata
    api_version: Literal["v2"] = Field(
        default="v2", description="API version (always 'v2' for this response)"
    )

    model_config = ConfigDict(from_attributes=True)

    @model_validator(mode="after")
    def keep_file_checksum_off_notes(self) -> "EntityResponseV2":
        # from_attributes fills `checksum` from Entity.checksum on every ORM-built
        # response, notes included; a note's revision is `db_checksum` (#1644).
        if runtime_file_path_is_markdown_note(self.file_path):
            self.checksum = None
        return self


type ProjectLookupKind = Literal["external_id", "permalink", "name"]


@dataclass(frozen=True, slots=True)
class LegacyProjectLookup:
    """A bare identifier whose kind the server infers, in its documented order."""

    value: str


@dataclass(frozen=True, slots=True)
class TypedProjectLookup:
    """An identifier whose kind the caller states, so exactly one lookup runs."""

    kind: ProjectLookupKind
    value: str


type ProjectLookup = LegacyProjectLookup | TypedProjectLookup


class ProjectResolveRequest(BaseModel):
    """The one project lookup a resolve request asks for.

    Two forms, never mixed:

    - Legacy ``{"identifier": "..."}``: the server tries external id, then
      permalink, then case-insensitive name, then a ``workspace/project`` project
      segment.
    - Typed ``{"kind": "external_id"|"permalink"|"name", "value": "..."}``: one
      lookup of the named kind and nothing else.

    ``extra="forbid"`` rejects typed keys smuggled into a legacy body, and the
    validator rejects a legacy key beside a typed one. The three fields stay
    separate: the read cache keys an entry by the validated body, so collapsing
    them into one string would let a legacy or differently-kinded lookup read the
    same entry.
    """

    model_config = ConfigDict(extra="forbid")

    identifier: str | None = Field(
        None,
        description="Legacy project identifier to resolve (external id, permalink, or name)",
        min_length=1,
        max_length=255,
    )
    kind: ProjectLookupKind | None = Field(
        None,
        description="Kind of identifier carried in `value`",
    )
    value: str | None = Field(
        None,
        description="Identifier to look up as `kind`",
        min_length=1,
        max_length=255,
    )

    @model_validator(mode="after")
    def _one_lookup_form(self) -> "ProjectResolveRequest":
        typed_present = self.kind is not None or self.value is not None
        if self.identifier is not None and typed_present:
            raise ValueError(
                "Send either {'identifier': ...} or {'kind': ..., 'value': ...}, not both"
            )
        if self.identifier is not None:
            return self
        if self.kind is not None and self.value is not None:
            return self
        raise ValueError(
            "A project resolve request needs {'identifier': ...} or "
            "{'kind': 'external_id'|'permalink'|'name', 'value': ...}"
        )

    def lookup(self) -> ProjectLookup:
        """Parse the validated boundary shape into the one lookup it asks for."""
        if self.identifier is not None:
            return LegacyProjectLookup(self.identifier)
        # The validator above already rejected a partial typed body.
        assert self.kind is not None and self.value is not None
        return TypedProjectLookup(self.kind, self.value)


class ProjectResolveResponse(BaseModel):
    """Response from project identifier resolution.

    Returns the project ID and associated metadata for the resolved project.
    """

    external_id: str = Field(..., description="External UUID (primary API identifier)")
    project_id: int = Field(..., description="Numeric project ID (internal identifier)")
    name: str = Field(..., description="Project name")
    permalink: str = Field(..., description="Project permalink")
    path: str = Field(..., description="Project file path")
    is_active: bool = Field(..., description="Whether the project is active")
    is_default: bool = Field(..., description="Whether the project is the default")
    resolution_method: ProjectLookupKind = Field(..., description="How the identifier was resolved")
