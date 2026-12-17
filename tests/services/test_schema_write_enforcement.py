"""Tests for the accepted-write schema guard (#2203).

The guard is a write-boundary rule, so this file drives it with prepared values and a
fake session: every branch is cheap to reach, and nothing here touches a real database
or file. The end-to-end guarantee lives in test-int/test_schema_write_enforcement.py.
"""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from basic_memory.markdown.schemas import EntityMarkdown, Observation, Relation
from basic_memory.models import Entity
from basic_memory.services.note_preparation import PreparedEntityFields, PreparedEntityWrite
from basic_memory.services import schema_write_enforcement
from basic_memory.services.schema_write_enforcement import (
    AcceptedNoteSchemaGuard,
    NoteSchemaViolation,
)

NOW = datetime(2026, 12, 17, tzinfo=UTC)
GUARD = AcceptedNoteSchemaGuard(project_id=1)


# --- Test Helpers ---


def _prepared(
    markdown: str,
    *,
    observations: list[Observation] | None = None,
    relations: list[Relation] | None = None,
    file_path: str = "notes/Pilot.md",
) -> PreparedEntityWrite:
    path = Path(file_path)
    return PreparedEntityWrite(
        file_path=path,
        markdown_content=markdown,
        search_content=markdown,
        entity_fields=PreparedEntityFields(
            title="Pilot",
            note_type="Pilot",
            entity_metadata={"type": "Pilot"},
            content_type="text/markdown",
            permalink="notes/pilot",
            file_path=file_path,
            created_at=NOW,
            updated_at=NOW,
        ),
        entity_markdown=EntityMarkdown(
            frontmatter={},
            observations=observations or [],
            relations=relations or [],
        ),
    )


def _schema_entity(
    *,
    external_id: str = "schema-1",
    covered: str = "Pilot",
    schema: dict[str, Any] | None = None,
    settings: dict[str, Any] | None = None,
    file_path: str = "schema/Pilot.md",
    permalink: str = "schema/pilot",
    title: str = "Pilot",
    entity_metadata: dict[str, Any] | None = None,
) -> Entity:
    return Entity(
        external_id=external_id,
        title=title,
        note_type="schema",
        content_type="text/markdown",
        file_path=file_path,
        permalink=permalink,
        created_at=NOW,
        updated_at=NOW,
        project_id=1,
        entity_metadata=entity_metadata
        if entity_metadata is not None
        else {
            "type": "schema",
            "entity": covered,
            "schema": schema if schema is not None else {"status": "string"},
            "settings": settings or {},
        },
    )


def _session(
    schema_entities: list[Entity],
    accepted: dict[str, str] | None = None,
) -> AsyncMock:
    """A session that answers the guard's two reads."""
    entity_result = MagicMock()
    entity_result.scalars.return_value.all.return_value = schema_entities
    accepted_rows = list((accepted or {}).items())
    session = AsyncMock()
    session.execute.side_effect = [entity_result, accepted_rows]
    return session


def _frontmatter(extra: str = "", *, note_type: str | None = "Pilot") -> str:
    lines = ["---"]
    if note_type is not None:
        lines.append(f"type: {note_type}")
    lines.append(extra or "title: First pilot")
    lines.append("---")
    lines.append("")
    lines.append("A pilot note.")
    return "\n".join(lines)


# --- Skipping notes no schema can cover ---


class TestSkipsWritesNoSchemaCanCover:
    @pytest.mark.asyncio
    async def test_markdown_without_frontmatter_does_no_work(self):
        session = _session([])

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared("# Just prose\n"),
            existing_markdown=None,
        )

        session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_frontmatter_without_type_or_schema_does_no_work(self):
        session = _session([])

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter(note_type=None)),
            existing_markdown=None,
        )

        session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_malformed_existing_frontmatter_is_ignored(self):
        session = _session([])

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter(note_type=None)),
            existing_markdown="no frontmatter at all",
        )

        session.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_project_without_schema_notes_accepts(self):
        session = _session([])

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter()),
            existing_markdown=None,
        )

        # One read of the project's schema notes; no schema row, so no accepted read.
        assert session.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_no_matching_schema_accepts(self):
        session = _session([_schema_entity(covered="Project")])

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter()),
            existing_markdown=None,
        )

    @pytest.mark.asyncio
    async def test_explicit_reference_to_an_unknown_schema_accepts(self):
        session = _session([_schema_entity()])

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter("schema: schema/Unknown")),
            existing_markdown=None,
        )

    @pytest.mark.asyncio
    async def test_schema_reference_without_a_type_is_still_checked(self):
        session = _session([_schema_entity()])

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter("schema: schema/Unknown", note_type=None)),
            existing_markdown=None,
        )

    @pytest.mark.asyncio
    async def test_explicit_reference_matches_a_schema_note_by_permalink(self):
        session = _session(
            [_schema_entity(settings={"enforce_on_write": True}, schema={"status": "string"})]
        )

        with pytest.raises(NoteSchemaViolation, match="status"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter("schema: schema/Pilot")),
                existing_markdown=None,
            )


# --- Severity and enforcement are separate ---


class TestSeverityAndEnforcementAreSeparate:
    @pytest.mark.asyncio
    async def test_strict_schema_without_enforcement_accepts(self):
        session = _session(
            [
                _schema_entity(
                    schema={"status": "string"},
                    settings={"validation": "strict", "enforce_on_write": False},
                )
            ]
        )

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter()),
            existing_markdown=None,
        )

    @pytest.mark.asyncio
    async def test_enforcing_warn_schema_rejects(self):
        session = _session(
            [
                _schema_entity(
                    schema={"status": "string"},
                    settings={"validation": "warn", "enforce_on_write": True},
                )
            ]
        )

        with pytest.raises(NoteSchemaViolation, match="status"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter()),
                existing_markdown=None,
            )


# --- Enforcing schemas ---


class TestEnforcingSchema:
    @pytest.mark.asyncio
    async def test_missing_frontmatter_key_and_invalid_enum_list_every_finding(self):
        session = _session(
            [
                _schema_entity(
                    schema={},
                    settings={"enforce_on_write": True},
                    entity_metadata={
                        "type": "schema",
                        "entity": "Pilot",
                        "schema": {"role": "string"},
                        "settings": {
                            "enforce_on_write": "True",
                            "frontmatter": {
                                "owner": "string",
                                "status(enum)": ["stable", "draft"],
                            },
                        },
                    },
                )
            ]
        )

        with pytest.raises(NoteSchemaViolation) as error:
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter("status: retired")),
                existing_markdown=None,
            )

        message = str(error.value)
        assert "Pilot" in message
        assert "schema/Pilot.md" in message
        assert "Nothing was written" in message
        assert "- Missing required frontmatter key: owner" in message
        assert "status" in message and "retired" in message

    @pytest.mark.asyncio
    async def test_satisfied_schema_accepts_the_write(self):
        session = _session(
            [
                _schema_entity(
                    schema={"status": "string"},
                    settings={"enforce_on_write": True},
                )
            ]
        )

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(
                _frontmatter("status: draft"),
                observations=[Observation(category="status", content="draft")],
                relations=[Relation(type="works_on", target="Project")],
            ),
            existing_markdown=None,
        )

    @pytest.mark.asyncio
    async def test_observation_without_category_counts_as_note(self):
        session = _session(
            [
                _schema_entity(
                    schema={"status": "string"},
                    settings={"enforce_on_write": True},
                )
            ]
        )

        with pytest.raises(NoteSchemaViolation, match="status"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(
                    _frontmatter(),
                    observations=[Observation(category=None, content="unrelated")],
                ),
                existing_markdown=None,
            )


# --- The previous revision still governs the write ---


class TestExistingRevisionStillGoverns:
    @pytest.mark.asyncio
    async def test_removing_the_type_cannot_bypass_the_schema(self):
        session = _session(
            [_schema_entity(settings={"enforce_on_write": True}, schema={"status": "string"})]
        )

        with pytest.raises(NoteSchemaViolation, match="status"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter(note_type=None)),
                existing_markdown=_frontmatter(),
            )

    @pytest.mark.asyncio
    async def test_an_identical_schema_is_validated_once(self, monkeypatch):
        validated: list[str] = []
        real_validate_note = schema_write_enforcement.validate_note

        def spy(note_identifier, definition, observations, relations, *, frontmatter=None):
            validated.append(note_identifier)
            return real_validate_note(
                note_identifier,
                definition,
                observations,
                relations,
                frontmatter=frontmatter,
            )

        monkeypatch.setattr(schema_write_enforcement, "validate_note", spy)
        session = _session(
            [_schema_entity(settings={"enforce_on_write": True}, schema={"status": "string"})]
        )

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter("status: draft")),
            existing_markdown=_frontmatter(),
        )

        assert validated == ["notes/Pilot.md"]

    @pytest.mark.asyncio
    async def test_inline_schema_on_the_proposal_enforces(self):
        markdown = _frontmatter("schema:\n  status: string\nsettings:\n  enforce_on_write: true")
        session = _session([])

        with pytest.raises(NoteSchemaViolation) as error:
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(markdown),
                existing_markdown=None,
            )

        assert "inline schema" in str(error.value)
        assert "status" in str(error.value)


# --- Where a schema's frontmatter comes from ---


class TestSchemaFrontmatterSource:
    @pytest.mark.asyncio
    async def test_accepted_revision_wins_over_indexed_metadata(self):
        schema_entity = _schema_entity(
            settings={},
            schema={"status": "string"},
        )
        accepted_markdown = "\n".join(
            [
                "---",
                "type: schema",
                "entity: Pilot",
                "schema:",
                "  status: string",
                "settings:",
                "  enforce_on_write: true",
                "---",
                "",
                "# Pilot schema",
            ]
        )
        session = _session([schema_entity], accepted={"schema-1": accepted_markdown})

        with pytest.raises(NoteSchemaViolation, match="status"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter()),
                existing_markdown=None,
            )

    @pytest.mark.asyncio
    async def test_schema_note_without_accepted_row_uses_indexed_metadata(self):
        # Indexed metadata stringifies values, so enforcement must parse 'True'.
        session = _session(
            [
                _schema_entity(
                    settings={"enforce_on_write": "True"},
                    schema={"status": "string"},
                )
            ]
        )

        with pytest.raises(NoteSchemaViolation, match="status"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter()),
                existing_markdown=None,
            )

    @pytest.mark.asyncio
    async def test_invalid_enforcement_setting_fails_closed(self):
        # A schema note that cannot say whether it enforces must not silently stop.
        session = _session([_schema_entity(settings={"enforce_on_write": "banana"})])

        with pytest.raises(ValueError, match="settings.enforce_on_write"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter()),
                existing_markdown=None,
            )

    @pytest.mark.asyncio
    async def test_unparseable_non_enforcing_schema_does_not_refuse_the_write(self):
        # `settings: {validation: off}` resolves to False in YAML, which the parser
        # rejects. This schema never asked to enforce, so it must not take writes of
        # its type down with it; bm_schema_validate reports the parse error instead.
        session = _session([_schema_entity(settings={"validation": False})])

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter()),
            existing_markdown=None,
        )

    @pytest.mark.asyncio
    async def test_unparseable_enforcing_schema_fails_closed(self):
        session = _session(
            [
                _schema_entity(
                    entity_metadata={
                        "type": "schema",
                        "entity": "Pilot",
                        "settings": {"enforce_on_write": True},
                    }
                )
            ]
        )

        with pytest.raises(ValueError, match="missing required 'schema' dict"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter()),
                existing_markdown=None,
            )

    @pytest.mark.asyncio
    async def test_enforcing_schema_with_malformed_settings_fails_closed(self):
        # `validation: off` is another resistable typo, but this schema asked to
        # enforce, so the parse error must surface instead of switching enforcement off.
        session = _session(
            [
                _schema_entity(
                    schema={"owner": "string"},
                    settings={"validation": False, "enforce_on_write": True},
                )
            ]
        )

        with pytest.raises(ValueError, match="Invalid settings.validation value"):
            await GUARD.reject_prepared_write(
                session,
                prepared=_prepared(_frontmatter()),
                existing_markdown=None,
            )

    @pytest.mark.asyncio
    async def test_schema_note_without_a_schema_dict_and_no_enforcement_is_skipped(self):
        session = _session(
            [
                _schema_entity(
                    entity_metadata={"type": "schema", "entity": "Pilot"},
                )
            ]
        )

        await GUARD.reject_prepared_write(
            session,
            prepared=_prepared(_frontmatter()),
            existing_markdown=None,
        )
