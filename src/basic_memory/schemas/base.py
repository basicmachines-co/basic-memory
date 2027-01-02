"""Core pydantic models for basic-memory entities, observations, and relations.

This module defines the foundational data structures for the knowledge graph system.
The graph consists of entities (nodes) connected by relations (edges), where each
entity can have multiple observations (facts) attached to it.

Key Concepts:
1. Entities are nodes storing factual observations
2. Relations are directed edges between entities using active voice verbs
3. Observations are atomic facts/notes about an entity
4. Everything is stored in both SQLite and markdown files
"""

import mimetypes
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath
from typing import List, Literal, Optional, Annotated, Dict

from annotated_types import MinLen, MaxLen

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    computed_field,
    field_validator,
    model_validator,
)

from basic_memory.config import ConfigManager
from basic_memory.file_utils import sanitize_for_filename, sanitize_for_directory
from basic_memory.runtime.storage import RUNTIME_MARKDOWN_FILE_SUFFIXES
from basic_memory.utils import generate_permalink, nfc_path


def has_valid_file_extension(filename: str) -> bool:
    """Check if a filename has a valid file extension recognized by mimetypes.

    This is used to determine whether to split the extension when processing
    titles in kebab_filenames mode. Prevents treating periods in version numbers
    or decimals as file extensions.

    Args:
        filename: The filename to check

    Returns:
        True if the filename has a recognized file extension, False otherwise

    Examples:
        >>> has_valid_file_extension("document.md")
        True
        >>> has_valid_file_extension("Version 2.0.0")
        False
        >>> has_valid_file_extension("image.png")
        True
    """
    mime_type, _ = mimetypes.guess_type(filename)
    return mime_type is not None


def to_snake_case(name: str) -> str:
    """Convert a string to snake_case.

    Examples:
        BasicMemory -> basic_memory
        Memory Service -> memory_service
        memory-service -> memory_service
        Memory_Service -> memory_service
    """
    name = name.strip()

    # Replace spaces and hyphens and . with underscores
    s1 = re.sub(r"[\s\-\\.]", "_", name)

    # Insert underscore between camelCase
    s2 = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", s1)

    # Convert to lowercase
    return s2.lower()


def normalize_note_type(note_type: str) -> str:
    """Return the canonical identity used for note types across all boundaries."""
    return to_snake_case(note_type)


# Normalize natural-language windows like "last 7 days" or "past week" that
# models commonly send but dateparser rejects without "ago".
_RELATIVE_WINDOW_RE = re.compile(
    r"^(?:the\s+)?(?:last|past)\s+(\d+)\s+(hours?|days?|weeks?|months?|years?)$",
    re.IGNORECASE,
)
_PAST_UNIT_RE = re.compile(r"^(?:the\s+)?past\s+(day|week|month|year)$", re.IGNORECASE)


def _normalize_timeframe_phrase(timeframe: str) -> str:
    stripped = timeframe.strip()
    if match := _RELATIVE_WINDOW_RE.match(stripped):
        return f"{match.group(1)} {match.group(2)} ago"
    if match := _PAST_UNIT_RE.match(stripped):
        return f"last {match.group(1)}"
    return stripped


def parse_timeframe(timeframe: str) -> datetime:
    """Parse timeframe with special handling for 'today' and other natural language expressions.

    Enforces a minimum 1-day lookback to handle timezone differences in distributed deployments.

    Args:
        timeframe: Natural language timeframe like 'today', '1d', '1 week ago', etc.

    Returns:
        datetime: The parsed datetime for the start of the timeframe, timezone-aware in local system timezone
                 Always returns at least 1 day ago to handle timezone differences.

    Examples:
        parse_timeframe('today') -> 2025-06-04 14:50:00-07:00 (1 day ago, not start of today)
        parse_timeframe('1h') -> 2025-06-04 14:50:00-07:00 (1 day ago, not 1 hour ago)
        parse_timeframe('1d') -> 2025-06-04 14:50:00-07:00 (24 hours ago with local timezone)
        parse_timeframe('1 week ago') -> 2025-05-29 14:50:00-07:00 (1 week ago with local timezone)
    """
    # Deferred: dateparser costs ~0.13s to import; schemas load on every CLI
    # start, but timeframe parsing only happens per request (#886).
    from dateparser import parse

    normalized = _normalize_timeframe_phrase(timeframe)
    if normalized.lower() == "today":
        # For "today", return 1 day ago to ensure we capture recent activity across timezones
        # This handles the case where client and server are in different timezones
        now = datetime.now()
        one_day_ago = now - timedelta(days=1)
        return one_day_ago.astimezone()
    else:
        # Use dateparser for other formats
        parsed = parse(normalized)
        if not parsed:
            raise ValueError(f"Could not parse timeframe: {timeframe}")

        # If the parsed datetime is naive, make it timezone-aware in local system timezone
        if parsed.tzinfo is None:
            parsed = parsed.astimezone()
        else:
            parsed = parsed  # pragma: no cover

        # Enforce minimum 1-day lookback to handle timezone differences
        # This ensures we don't miss recent activity due to client/server timezone mismatches
        now = datetime.now().astimezone()
        one_day_ago = now - timedelta(days=1)

        # If the parsed time is more recent than 1 day ago, use 1 day ago instead
        if parsed > one_day_ago:
            return one_day_ago
        else:
            return parsed


def parse_after_date(value: str) -> datetime | None:
    """Parse a search cutoff: a date, a timestamp, or a phrase that parse_timeframe accepts.

    A cutoff names an instant, so unlike a timeframe it may be an hour ago or in the future.
    Returns None when the text does not parse.
    """
    # Deferred for the same startup cost as in parse_timeframe (#886).
    from dateparser import parse

    phrase = _normalize_timeframe_phrase(value)
    # Trigger: "today" names a window, but dateparser reads it as the current instant.
    # Why: no stored note is newer than now, so the filter would match nothing.
    # Outcome: the same one-day lookback that recent activity uses.
    if phrase.lower() == "today":
        return parse_timeframe(phrase)

    # By default dateparser returns naive local time, which SQLite would read as UTC.
    # It has to add the offset itself: naive astimezone() raises on Windows before 1970.
    # UTC, because SQLite's datetime() is NULL for offsets with seconds (Paris before 1911).
    cutoff = parse(phrase, settings={"RETURN_AS_TIMEZONE_AWARE": True})
    return cutoff.astimezone(timezone.utc) if cutoff else None


def validate_timeframe(timeframe: str) -> str:
    """Convert human readable timeframes to a duration relative to the current time."""
    if not isinstance(timeframe, str):
        raise ValueError("Timeframe must be a string")

    # Preserve special timeframe strings that need custom handling
    special_timeframes = ["today"]
    if timeframe.lower() in special_timeframes:
        return timeframe.lower()

    # Parse relative time expression using our enhanced parser
    parsed = parse_timeframe(timeframe)

    # Convert to duration
    now = datetime.now().astimezone()
    if parsed > now:
        raise ValueError("Timeframe cannot be in the future")  # pragma: no cover

    # Round to nearest day to handle DST transitions where an hour shift
    # can cause e.g. "7d" to compute as 6 days + 23 hours
    total_seconds = (now - parsed).total_seconds()
    days = round(total_seconds / 86400)

    # Enforce reasonable limits
    if days > 365:
        raise ValueError("Timeframe should be <= 1 year")

    return f"{days}d"


TimeFrame = Annotated[str, BeforeValidator(validate_timeframe)]

Permalink = Annotated[str, MinLen(1)]
"""Unique identifier in format '{path}/{normalized_name}'."""


NoteType = Annotated[str, BeforeValidator(normalize_note_type), MinLen(1), MaxLen(200)]
"""Classification of note (e.g., 'note', 'person', 'spec', 'schema'). """

ALLOWED_CONTENT_TYPES = {
    "text/markdown",
    "text/plain",
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/svg+xml",
}

ContentType = Annotated[
    str,
    BeforeValidator(str.lower),
    Field(pattern=r"^[\w\-\+\.]+/[\w\-\+\.]+$"),
    Field(json_schema_extra={"examples": list(ALLOWED_CONTENT_TYPES)}),
]


RelationType = Annotated[str, MinLen(1)]
"""Type of relationship between entities. Always use active voice present tense.

The database stores relation_type as an unrestricted string, and response models
need to tolerate existing long-form values written by LLMs. Keeping an API-only
200-character cap here causes reads to fail for valid stored data.
"""

ObservationStr = Annotated[
    str,
    BeforeValidator(str.strip),  # Clean whitespace
    MinLen(1),  # Ensure non-empty after stripping
    # No MaxLen - matches DB Text column which has no length restriction
]


class Observation(BaseModel):
    """A single observation with category, content, and optional context."""

    category: Optional[str] = None
    content: ObservationStr
    tags: Optional[List[str]] = Field(default_factory=list)
    context: Optional[str] = None


class Relation(BaseModel):
    """Represents a directed edge between entities in the knowledge graph.

    Relations are directed connections stored in active voice (e.g., "created", "depends_on").
    The from_permalink represents the source or actor entity, while to_permalink represents the target
    or recipient entity.
    """

    from_id: Permalink
    to_id: Permalink
    relation_type: RelationType
    context: Optional[str] = None


class Entity(BaseModel):
    """Represents a node in our knowledge graph - could be a person, project, concept, etc.

    Each entity has:
    - A file path (e.g., "people/jane-doe.md")
    - An entity type (for classification)
    - A list of observations (facts/notes about the entity)
    - Optional relations to other entities
    - Optional description for high-level overview
    """

    # private field to override permalink
    # Use empty string "" as sentinel to indicate permalinks are explicitly disabled
    _permalink: Optional[str] = None

    title: str
    content: Optional[str] = None
    directory: str
    # The file name to use as-is, e.g. "plan.md". None derives it from the title.
    file_name: Optional[str] = None
    note_type: NoteType = "note"
    # Which of `title` and `note_type` the caller left out, so their values here are
    # stand-ins for a new note. A merging overwrite keeps the stored note's value instead.
    defaulted_fields: frozenset[Literal["title", "note_type"]] = frozenset()
    entity_metadata: Optional[Dict] = Field(default=None, description="Optional metadata")
    content_type: ContentType = Field(
        description="MIME type of the content (e.g. text/markdown, image/jpeg)",
        examples=["text/markdown", "image/jpeg"],
        default="text/markdown",
    )

    def __init__(self, **data):
        # NFC first on macOS, where paths are identity keys in NFC (#1275); elsewhere
        # the path keeps its form and the sanitizer keeps combining marks (#1796).
        data["directory"] = sanitize_for_directory(nfc_path(data.get("directory", "")))
        super().__init__(**data)

    @field_validator("file_name")
    @classmethod
    def validate_file_name(cls, value: Optional[str]) -> Optional[str]:
        """A file name is one path segment: the directory carries the folders."""
        if value is None:
            return value
        if not value.strip() or "/" in value or "\\" in value or value in {".", ".."}:
            raise ValueError(f"file_name must be a single file name, got {value!r}")
        return value

    @model_validator(mode="after")
    def validate_markdown_file_name(self) -> "Entity":
        """A Markdown note's explicit file name must be one indexing reads as a note.

        Indexing recognizes only .md and .markdown; a note written as 'plan.txt'
        would be accepted, then never indexed again as a note.
        """
        if self.file_name is None or self.content_type != "text/markdown":
            return self
        if PurePosixPath(self.file_name).suffix.lower() not in RUNTIME_MARKDOWN_FILE_SUFFIXES:
            raise ValueError(
                f"file_name for a Markdown note must end in .md or .markdown, "
                f"got {self.file_name!r}"
            )
        return self

    @property
    def safe_title(self) -> str:
        """
        A sanitized version of the title, which is safe for use on the filesystem. For example,
        a title of "Coupon Enable/Disable Feature" should create a the file as "Coupon Enable-Disable Feature.md"
        instead of creating a file named "Disable Feature.md" beneath the "Coupon Enable" directory.

        Replaces POSIX and/or Windows style slashes as well as a few other characters that are not safe for filenames.
        If kebab_filenames is True, then behavior is consistent with transformation used when generating permalink
        strings (e.g. "Coupon Enable/Disable Feature" -> "coupon-enable-disable-feature").
        """
        fixed_title = sanitize_for_filename(self.title)

        app_config = ConfigManager().config
        use_kebab_case = app_config.kebab_filenames

        if use_kebab_case:
            # Convert to kebab-case: lowercase with hyphens, preserving periods in version numbers
            # generate_permalink() uses mimetypes to detect real file extensions and only splits
            # them off, avoiding misinterpreting periods in version numbers as extensions
            has_extension = has_valid_file_extension(fixed_title)
            fixed_title = generate_permalink(file_path=fixed_title, split_extension=has_extension)

        return fixed_title

    @computed_field
    @property
    def file_path(self) -> str:
        """The file path: `file_name` when given, otherwise derived from the title."""
        if self.file_name is not None:
            filename = self.file_name
        elif self.content_type == "text/markdown":
            filename = f"{self.safe_title}.md"
        else:
            filename = self.safe_title
        return nfc_path(f"{self.directory}/{filename}" if self.directory else filename)

    @property
    def permalink(self) -> Optional[Permalink]:
        """Get a url friendly path}."""
        # Empty string is a sentinel value indicating permalinks are disabled
        if self._permalink == "":
            return None
        return self._permalink or generate_permalink(self.file_path)

    @model_validator(mode="after")
    def infer_content_type(self) -> "Entity":  # pragma: no cover
        if not self.content_type:
            path = Path(self.file_path)
            if not path.exists():
                self.content_type = "text/plain"
            else:
                mime_type, _ = mimetypes.guess_type(path.name)
                self.content_type = mime_type or "text/plain"
        return self
