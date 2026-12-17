"""Refuse accepted note writes that would leave a note invalid under its schema.

Enforcement is opt-in per schema note (`settings.enforce_on_write: true`). It sits at
Core's shared acceptance boundary, so a create, edit or overwrite from the API, the MCP
tools or the CLI meets the same rule, and it runs before the note, its revision, its
journal entry or its file is touched.

Severity and enforcement are separate concerns:

- `settings.validation` decides whether a finding is a warning or an error. It never
  decides whether a write is refused; `strict` alone still accepts the write.
- `settings.enforce_on_write` decides that any finding refuses the write, whether the
  schema reports it as a warning or as an error.

A schema note's accepted revision is the authority here, not its file: a write must
satisfy the schema that the database already accepted, and the write path has no file
service to prefer a newer on-disk copy. A schema change therefore governs the next
write after it commits.

A note's `type:` is read the way the indexer reads it, so a note indexed from disk with
`type: 2024` or a block sequence resolves to the type the index stored, and the schema
that type names still governs the next write.

Reading the project's schema notes is separate from judging a write: the mutation runner
loads one `ProjectSchemaCoverage` ahead of any note lock, and the guard then judges the
prepared bytes without further database access.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.file_utils import ParseError, parse_frontmatter, remove_frontmatter
from basic_memory.markdown.entity_parser import _coerce_to_string, normalize_frontmatter_value
from basic_memory.markdown.note_lock import note_is_locked
from basic_memory.models import Entity, NoteContent
from basic_memory.picoschema.inference import ObservationData, RelationData
from basic_memory.picoschema.parser import parse_enforce_on_write, parse_schema_note
from basic_memory.picoschema.resolver import (
    ResolvedSchema,
    SchemaCandidate,
    resolve_schema_with_source,
)
from basic_memory.picoschema.validator import validate_note
from basic_memory.services.note_preparation import PreparedEntityWrite
from basic_memory.services.schema_notes import match_schema_entities

# A resolved schema's source: the schema note it came from, or None for an inline schema,
# which belongs to the revision that carries it rather than to a schema note.
type SchemaSource = Entity | None


class NoteSchemaViolation(Exception):
    """One prepared write's Markdown fails an enforcing schema."""


@dataclass(frozen=True, slots=True)
class ProjectSchemaCoverage:
    """The schemas one write may be judged against, read once from the database."""

    schema_entities: tuple[Entity, ...]
    # Each schema note's frontmatter, keyed by external id: its accepted revision when
    # there is one, else the indexed metadata.
    schema_frontmatters: dict[str, dict[str, Any]]


async def load_project_schema_coverage(
    session: AsyncSession,
    *,
    project_id: int,
    schema_file_paths: Sequence[str] | None = None,
) -> ProjectSchemaCoverage:
    """Read this project's schema notes and their frontmatter.

    `schema_file_paths` names the schema notes a caller already saw while scanning the
    project's note paths, so a project that holds none costs no query at all; without it
    the guard finds them itself. The accepted revision is what a write must satisfy, so it
    wins over the indexed metadata. A schema note with no accepted row -- one indexed from
    disk, say -- falls back to its indexed metadata, which stringifies settings values;
    that is why the parser accepts `'True'` as well as `True`.
    """
    schema_note = (Entity.project_id == project_id, Entity.note_type == "schema")
    if schema_file_paths is None:
        result = await session.execute(select(Entity).where(*schema_note).order_by(Entity.id))
    elif schema_file_paths:
        result = await session.execute(
            select(Entity)
            .where(*schema_note, Entity.file_path.in_(list(schema_file_paths)))
            .order_by(Entity.id)
        )
    else:
        return ProjectSchemaCoverage(schema_entities=(), schema_frontmatters={})

    schema_entities = tuple(result.scalars().all())
    schema_frontmatters = {
        entity.external_id: dict(entity.entity_metadata or {}) for entity in schema_entities
    }
    if schema_frontmatters:
        accepted = await session.execute(
            select(NoteContent.external_id, NoteContent.markdown_content).where(
                NoteContent.project_id == project_id,
                NoteContent.external_id.in_(list(schema_frontmatters)),
            )
        )
        for external_id, markdown_content in accepted:
            schema_frontmatters[external_id] = _frontmatter_of(markdown_content)
    return ProjectSchemaCoverage(
        schema_entities=schema_entities,
        schema_frontmatters=schema_frontmatters,
    )


async def reject_schema_violation(
    *,
    prepared: PreparedEntityWrite,
    existing_markdown: str | None,
    coverage: ProjectSchemaCoverage,
) -> None:
    """Raise NoteSchemaViolation when an enforcing schema refuses this write.

    `existing_markdown` is the note's last accepted revision, or None for a create.
    The proposal and the existing note are both resolved: a write that removes or
    switches `type:`/`schema:` must still satisfy the schema that governed the note
    before, so retyping cannot bypass an enforcing schema. The existing revision's
    `type:` is read as the indexer reads it, so a note whose YAML spells it as a number,
    a bool or a list still resolves to the schema that type names.
    """
    proposed_frontmatter = _frontmatter_of(prepared.markdown_content)
    existing_frontmatter = _frontmatter_of(existing_markdown or "")

    # Trigger: neither revision names a note type or a schema reference.
    # Why: no schema can apply, so there is nothing to resolve or validate.
    # Outcome: the guard returns without resolving anything.
    if not _names_a_schema_subject(proposed_frontmatter) and not _names_a_schema_subject(
        existing_frontmatter
    ):
        return

    resolved_schemas = await _resolved_schemas(
        [proposed_frontmatter, existing_frontmatter],
        coverage,
    )

    observations = [
        ObservationData(observation.category or "Note", observation.content)
        for observation in prepared.entity_markdown.observations
    ]
    relations = [
        RelationData(relation_type=relation.type, target_name=relation.target)
        for relation in prepared.entity_markdown.relations
    ]

    for resolved in resolved_schemas:
        # Trigger: the schema opts in with settings.enforce_on_write: true.
        # Why: a schema that only asks for reporting must keep accepting writes.
        # Outcome: only an enforcing schema can refuse this write.
        if not resolved.definition.enforce_on_write:
            continue
        result = validate_note(
            prepared.entity_fields.file_path,
            resolved.definition,
            observations,
            relations,
            frontmatter=proposed_frontmatter,
            body=_body_of(prepared.markdown_content),
        )
        # Trigger: any finding, whatever settings.validation calls its severity.
        # Why: warn mode reports warnings with passed=True, so gating on passed
        #   would let an enforcing warn-mode schema accept the write.
        # Outcome: every finding refuses the write, so the note stays as it was.
        if result.findings:
            raise NoteSchemaViolation(
                _violation_message(
                    prepared,
                    resolved,
                    result.findings,
                    locked=note_is_locked(existing_markdown or ""),
                )
            )


def _dedupe_key(resolved: ResolvedSchema[SchemaSource]) -> tuple[str, str] | None:
    """The identity two resolutions can share, or None when they never do.

    A named schema is one schema note, so enforcing it once is enough even when both
    the proposal and the existing note resolve to it. An inline schema belongs to the
    revision that carries it, and a write that swaps one inline schema for another is
    replacing a rule, so both are enforced.
    """
    if resolved.kind != "named":
        return None
    assert resolved.source is not None, "a named schema resolves to its schema note"
    return ("named", resolved.source.external_id)


async def _resolved_schemas(
    frontmatters: list[dict[str, Any]],
    coverage: ProjectSchemaCoverage,
) -> list[ResolvedSchema[SchemaSource]]:
    """Resolve each revision's schema, keeping one entry per named schema.

    Trigger: a revision's inline `schema:` dict or `settings` values do not parse, for
    example `schema: {name: string}` with `settings: {validation: banana}`.

    Why: an inline schema is advisory unless it opts in, so a typo in one must not
    refuse every write that carries it. A revision that did opt in must fail closed,
    or a typo would silently switch enforcement off.

    Outcome: an advisory revision is re-resolved with its inline `schema:` dropped, so a
    named schema reached through `type:` still governs it and a broken advisory inline
    schema can never neutralise an enforcing type schema; a revision that resolves to
    nothing after the drop is skipped. A revision that asked to enforce raises, which
    the mutation runner maps to a 400 naming the bad setting. The retry covers inline
    schemas only: resolution never selects a named schema that does not parse unless it
    asked to enforce, so a named schema's parse error is always a fail-closed one.
    """

    async def resolve(frontmatter: dict[str, Any]) -> ResolvedSchema[SchemaSource] | None:
        indexed_frontmatter = _with_indexed_note_type(frontmatter)
        return await resolve_schema_with_source(
            indexed_frontmatter,
            _search_fn(coverage, indexed_frontmatter.get("schema")),
            inline_source=None,
        )

    resolved_schemas: list[ResolvedSchema[SchemaSource]] = []
    seen: set[tuple[str, str]] = set()
    for frontmatter in frontmatters:
        try:
            resolved = await resolve(frontmatter)
        except ValueError:
            if _requests_enforcement(frontmatter) or not _carries_inline_schema(frontmatter):
                raise
            resolved = await resolve(_without_inline_schema(frontmatter))
        if resolved is None:
            continue
        key = _dedupe_key(resolved)
        if key is not None:
            if key in seen:
                continue
            seen.add(key)
        resolved_schemas.append(resolved)
    return resolved_schemas


def _search_fn(
    coverage: ProjectSchemaCoverage,
    schema_ref: object,
) -> Callable[[str], Awaitable[list[SchemaCandidate[SchemaSource]]]]:
    """A resolver search over the project's schema notes.

    Mirrors the validation router: only a query that repeats the note's own schema
    reference may also match a schema note by title or permalink.

    Only the oldest match is a candidate, because that is the schema the router would
    judge with. A later duplicate is not consulted: if it cannot be parsed it must not
    refuse a write the winning schema accepts.
    """

    async def search(query: str) -> list[SchemaCandidate[SchemaSource]]:
        candidates = match_schema_entities(
            coverage.schema_entities,
            query,
            allow_reference_match=isinstance(schema_ref, str) and query == schema_ref,
        )
        if not candidates:
            return []
        frontmatter = coverage.schema_frontmatters[candidates[0].external_id]
        if not _defines_a_schema(frontmatter):
            return []
        return [SchemaCandidate(frontmatter, candidates[0])]

    return search


def _requests_enforcement(frontmatter: dict[str, Any]) -> bool:
    """Whether a revision's own settings ask to enforce writes.

    Raises the parser's ValueError when `settings.enforce_on_write` is not boolean, so a
    malformed opt-in fails closed instead of being read as "off".
    """
    settings = frontmatter.get("settings")
    requested = settings.get("enforce_on_write", False) if isinstance(settings, dict) else False
    return parse_enforce_on_write(requested)


def _carries_inline_schema(frontmatter: dict[str, Any]) -> bool:
    """Whether this revision defines its own schema in frontmatter."""
    return frontmatter.get("type") != "schema" and isinstance(frontmatter.get("schema"), dict)


def _without_inline_schema(frontmatter: dict[str, Any]) -> dict[str, Any]:
    """The same revision with its inline schema dropped, so `type:` can govern it."""
    return {key: value for key, value in frontmatter.items() if key != "schema"}


def _defines_a_schema(frontmatter: dict[str, Any]) -> bool:
    """Whether a schema note yields a definition the write path can consult.

    Trigger: a schema note whose `schema:` dict or `settings` values are malformed,
    for example `settings: {validation: off}` (YAML `off` is False), a missing
    `schema:` block, or a non-string field name such as `schema: {on: string}` (YAML
    reads the unquoted key as a bool).

    Why: enforcement is opt-in, so a schema that never asked to enforce must not take
    every write of its type down with it. A schema that *did* ask to enforce must fail
    closed instead, or a typo in it would silently switch enforcement off.

    Outcome: True when the definition parses; False when it does not parse and the note
    never asked to enforce, so resolution falls through to another schema note or to
    none; and the parser's ValueError when the note asked to enforce (or its
    `settings.enforce_on_write` value is itself invalid), which the mutation runner maps
    to a 400 naming the problem.
    """
    try:
        parse_schema_note(frontmatter)
    except ValueError:
        if _requests_enforcement(frontmatter):
            raise
        return False
    return True


def _frontmatter_of(markdown: str) -> dict[str, Any]:
    """A note's YAML frontmatter, or {} when it has none or cannot be parsed."""
    try:
        return parse_frontmatter(markdown)
    except ParseError:
        return {}


def _with_indexed_note_type(frontmatter: dict[str, Any]) -> dict[str, Any]:
    """The revision with `type:` spelled as the indexer spells it (#2390).

    Trigger: a note indexed from disk carries `type: 2024`, `type: true` or a block
    sequence (`type:` then `- Pilot`), which YAML reads as an int, a bool or a list.

    Why: resolution normalizes a note type with `to_snake_case`, which needs a string,
    so the raw value raised AttributeError and refused every write to such a note. The
    indexer stores the coerced text as the note's type, so that text -- not the raw
    YAML value -- is what names the governing schema.

    Outcome: resolution and the search it performs see the indexed type; a revision
    that already spells a string, or carries none, is returned untouched.
    """
    note_type = frontmatter.get("type")
    if note_type is None or isinstance(note_type, str):
        return frontmatter
    return {**frontmatter, "type": _coerce_to_string(normalize_frontmatter_value(note_type))}


def _body_of(markdown: str) -> str | None:
    """A note's body exactly as it follows the closing fence, or None if unreadable.

    `strip=False` is the rule the indexer and the validation router use, and it is the
    reason a heading check can be trusted: `frontmatter.parse` strips the body, which
    promotes an indented `    # Code` to a countable heading (#2385). None means the
    frontmatter cannot be parsed, so heading checks are skipped rather than guessed at.
    """
    try:
        return remove_frontmatter(markdown, strip=False)
    except ParseError:
        return None


def _names_a_schema_subject(frontmatter: dict[str, Any]) -> bool:
    """Whether a revision can resolve to a schema at all."""
    return frontmatter.get("type") is not None or frontmatter.get("schema") is not None


def _violation_message(
    prepared: PreparedEntityWrite,
    resolved: ResolvedSchema[SchemaSource],
    findings: list[str],
    *,
    locked: bool,
) -> str:
    """The refusal detail: which rule applies, what it found, and how to recover."""
    subject = resolved.definition.entity
    origin = (
        f"the schema note {resolved.source.file_path} enforces writes to {subject!r}"
        if resolved.source is not None
        else f"this note's inline schema enforces writes to {subject!r}"
    )
    # Trigger: the note this write would replace is locked.
    # Why: the lock check runs after this guard, so a person's unlock-and-repair write is
    #   refused here first; without saying so, the refusal looks like a dead end. The
    #   unlock has to change nothing else, so the repair cannot ride along with it.
    # Outcome: the detail names the only route -- a person unlocks, then repairs.
    locked_line = (
        "This note is locked, so a person must unlock it in the Basic Memory web app "
        "first, in a change that alters nothing else; an unlock that also edits is "
        "refused. The repair must land in the next edit."
    )
    return "\n".join(
        [
            f"Schema enforcement refused this write to {prepared.entity_fields.file_path}: "
            f"{origin}.",
            "Nothing was written: the note keeps its last accepted revision and file bytes.",
            *(f"- {finding}" for finding in findings),
            *([locked_line] if locked else []),
            "Fix every item in the same write (add the missing frontmatter key, observation "
            "or required heading), then retry. Use bm_schema_validate to find notes that "
            "need attention.",
        ]
    )
