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
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.file_utils import ParseError, parse_frontmatter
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
class AcceptedNoteSchemaGuard:
    """Refuse a prepared write that an enforcing schema would not accept."""

    project_id: int

    async def reject_prepared_write(
        self,
        session: AsyncSession,
        *,
        prepared: PreparedEntityWrite,
        existing_markdown: str | None,
    ) -> None:
        """Raise NoteSchemaViolation when an enforcing schema refuses this write.

        `existing_markdown` is the note's last accepted revision, or None for a create.
        The proposal and the existing note are both resolved: a write that removes or
        switches `type:`/`schema:` must still satisfy the schema that governed the note
        before, so retyping cannot bypass an enforcing schema.
        """
        proposed_frontmatter = _frontmatter_of(prepared.markdown_content)
        existing_frontmatter = _frontmatter_of(existing_markdown or "")

        # Trigger: neither revision names a note type or a schema reference.
        # Why: no schema can apply, and ordinary notes must not pay for the lookups.
        # Outcome: the guard returns without querying anything.
        if not _names_a_schema_subject(proposed_frontmatter) and not _names_a_schema_subject(
            existing_frontmatter
        ):
            return

        schema_entities = await self._schema_entities(session)
        schema_frontmatters = await self._schema_frontmatters(session, schema_entities)
        resolved_schemas = await _resolved_schemas(
            [proposed_frontmatter, existing_frontmatter],
            schema_entities,
            schema_frontmatters,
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
            )
            # Trigger: any finding, whatever settings.validation calls its severity.
            # Why: warn mode reports warnings with passed=True, so gating on passed
            #   would let an enforcing warn-mode schema accept the write.
            # Outcome: every finding refuses the write, so the note stays as it was.
            if result.findings:
                raise NoteSchemaViolation(_violation_message(prepared, resolved, result.findings))

    async def _schema_entities(self, session: AsyncSession) -> list[Entity]:
        """This project's schema notes, oldest first so a stable one wins."""
        result = await session.execute(
            select(Entity)
            .where(Entity.project_id == self.project_id, Entity.note_type == "schema")
            .order_by(Entity.id)
        )
        return list(result.scalars().all())

    async def _schema_frontmatters(
        self,
        session: AsyncSession,
        schema_entities: list[Entity],
    ) -> dict[str, dict[str, Any]]:
        """Each schema note's frontmatter, keyed by external id.

        The accepted revision is what this write must satisfy, so it wins over the
        indexed metadata. A schema note with no accepted row -- one indexed from disk,
        say -- falls back to its indexed metadata, which stringifies settings values;
        that is why the parser accepts `'True'` as well as `True`.
        """
        frontmatters = {
            entity.external_id: dict(entity.entity_metadata or {}) for entity in schema_entities
        }
        if not frontmatters:
            return frontmatters

        accepted = await session.execute(
            select(NoteContent.external_id, NoteContent.markdown_content).where(
                NoteContent.project_id == self.project_id,
                NoteContent.external_id.in_(list(frontmatters)),
            )
        )
        for external_id, markdown_content in accepted:
            frontmatters[external_id] = _frontmatter_of(markdown_content)
        return frontmatters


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
    schema_entities: list[Entity],
    schema_frontmatters: dict[str, dict[str, Any]],
) -> list[ResolvedSchema[SchemaSource]]:
    """Resolve each revision's schema, keeping one entry per named schema."""
    resolved_schemas: list[ResolvedSchema[SchemaSource]] = []
    seen: set[tuple[str, str]] = set()
    for frontmatter in frontmatters:
        resolved = await resolve_schema_with_source(
            frontmatter,
            _search_fn(schema_entities, schema_frontmatters, frontmatter.get("schema")),
            inline_source=None,
        )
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
    schema_entities: list[Entity],
    schema_frontmatters: dict[str, dict[str, Any]],
    schema_ref: object,
) -> Callable[[str], Awaitable[list[SchemaCandidate[SchemaSource]]]]:
    """A resolver search over the project's schema notes.

    Mirrors the validation router: only a query that repeats the note's own schema
    reference may also match a schema note by title or permalink.
    """

    async def search(query: str) -> list[SchemaCandidate[SchemaSource]]:
        candidates = match_schema_entities(
            schema_entities,
            query,
            allow_reference_match=isinstance(schema_ref, str) and query == schema_ref,
        )
        return [
            SchemaCandidate(schema_frontmatters[entity.external_id], entity)
            for entity in candidates
            if _defines_a_schema(schema_frontmatters[entity.external_id])
        ]

    return search


def _defines_a_schema(frontmatter: dict[str, Any]) -> bool:
    """Whether a schema note yields a definition the write path can consult.

    Trigger: a schema note whose `schema:` dict or `settings` values are malformed,
    for example `settings: {validation: off}` (YAML `off` is False) or a missing
    `schema:` block.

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
        settings = frontmatter.get("settings")
        requested = settings.get("enforce_on_write", False) if isinstance(settings, dict) else False
        if parse_enforce_on_write(requested):
            raise
        return False
    return True


def _frontmatter_of(markdown: str) -> dict[str, Any]:
    """A note's YAML frontmatter, or {} when it has none or cannot be parsed."""
    try:
        return parse_frontmatter(markdown)
    except ParseError:
        return {}


def _names_a_schema_subject(frontmatter: dict[str, Any]) -> bool:
    """Whether a revision can resolve to a schema at all."""
    return frontmatter.get("type") is not None or frontmatter.get("schema") is not None


def _violation_message(
    prepared: PreparedEntityWrite,
    resolved: ResolvedSchema[SchemaSource],
    findings: list[str],
) -> str:
    """The refusal detail: which rule applies, what it found, and how to recover."""
    subject = resolved.definition.entity
    origin = (
        f"the schema note {resolved.source.file_path} enforces writes to {subject!r}"
        if resolved.source is not None
        else f"this note's inline schema enforces writes to {subject!r}"
    )
    return "\n".join(
        [
            f"Schema enforcement refused this write to {prepared.entity_fields.file_path}: "
            f"{origin}.",
            "Nothing was written: the note keeps its last accepted revision and file bytes.",
            *(f"- {finding}" for finding in findings),
            "Fix every item in the same write (add the missing frontmatter key or "
            "observation), then retry. Use bm_schema_validate to find notes that need "
            "attention.",
        ]
    )
