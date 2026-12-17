"""Tests for the accepted-write schema guard (#2203).

The guard is a write-boundary rule, so this file drives it with prepared values and a
fake session: every branch is cheap to reach, and nothing here touches a real database
or file. The mutation runner reads the project's schema coverage ahead of the note lock
and hands it in, so each case loads coverage from the fake session first and then judges
a prepared write over it. The end-to-end guarantee lives in
test-int/test_schema_write_enforcement.py.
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
    NoteSchemaViolation,
    load_project_schema_coverage,
    reject_schema_violation,
)

NOW = datetime(2026, 12, 17, tzinfo=UTC)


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
    """A session that answers the coverage loader's two reads."""
    entity_result = MagicMock()
    entity_result.scalars.return_value.all.return_value = schema_entities
    accepted_rows = list((accepted or {}).items())
    session = AsyncMock()
    session.execute.side_effect = [entity_result, accepted_rows]
    return session


async def _reject(
    markdown: str,
    *,
    existing_markdown: str | None = None,
    schema_entities: list[Entity] | None = None,
    accepted: dict[str, str] | None = None,
    observations: list[Observation] | None = None,
    relations: list[Relation] | None = None,
) -> AsyncMock:
    """Load the project's schema coverage, then judge one prepared write over it."""
    session = _session(schema_entities or [], accepted)
    coverage = await load_project_schema_coverage(session, project_id=1)
    await reject_schema_violation(
        prepared=_prepared(markdown, observations=observations, relations=relations),
        existing_markdown=existing_markdown,
        coverage=coverage,
    )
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
    @pytest.mark.parametrize(
        ("markdown", "existing_markdown"),
        [
            ("# Just prose\n", None),
            (_frontmatter(note_type=None), None),
            (_frontmatter(note_type=None), "no frontmatter at all"),
        ],
        ids=["no-frontmatter", "no-type-or-schema", "unparseable-existing-frontmatter"],
    )
    @pytest.mark.asyncio
    async def test_a_revision_that_cannot_name_a_schema_is_never_resolved(
        self, monkeypatch, markdown, existing_markdown
    ):
        resolved = AsyncMock()
        monkeypatch.setattr(schema_write_enforcement, "_resolved_schemas", resolved)

        await _reject(markdown, existing_markdown=existing_markdown)

        resolved.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_project_without_schema_notes_accepts(self):
        session = await _reject(_frontmatter())

        # One read of the project's schema notes; no schema row, so no accepted read.
        assert session.execute.await_count == 1

    @pytest.mark.asyncio
    async def test_no_matching_schema_accepts(self):
        await _reject(_frontmatter(), schema_entities=[_schema_entity(covered="Project")])

    @pytest.mark.asyncio
    async def test_explicit_reference_to_an_unknown_schema_accepts(self):
        await _reject(
            _frontmatter("schema: schema/Unknown"),
            schema_entities=[_schema_entity()],
        )

    @pytest.mark.asyncio
    async def test_schema_reference_without_a_type_is_still_checked(self):
        await _reject(
            _frontmatter("schema: schema/Unknown", note_type=None),
            schema_entities=[_schema_entity()],
        )

    @pytest.mark.asyncio
    async def test_explicit_reference_matches_a_schema_note_by_permalink(self):
        schema_entities = [
            _schema_entity(settings={"enforce_on_write": True}, schema={"status": "string"})
        ]

        with pytest.raises(NoteSchemaViolation, match="status"):
            await _reject(_frontmatter("schema: schema/Pilot"), schema_entities=schema_entities)


# --- Severity and enforcement are separate ---


class TestSeverityAndEnforcementAreSeparate:
    @pytest.mark.asyncio
    async def test_strict_schema_without_enforcement_accepts(self):
        schema_entities = [
            _schema_entity(
                schema={"status": "string"},
                settings={"validation": "strict", "enforce_on_write": False},
            )
        ]

        await _reject(_frontmatter(), schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_enforcing_warn_schema_rejects(self):
        schema_entities = [
            _schema_entity(
                schema={"status": "string"},
                settings={"validation": "warn", "enforce_on_write": True},
            )
        ]

        with pytest.raises(NoteSchemaViolation, match="status"):
            await _reject(_frontmatter(), schema_entities=schema_entities)


# --- Enforcing schemas ---


class TestEnforcingSchema:
    @pytest.mark.asyncio
    async def test_missing_frontmatter_key_and_invalid_enum_list_every_finding(self):
        schema_entities = [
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

        with pytest.raises(NoteSchemaViolation) as error:
            await _reject(
                _frontmatter("status: retired"),
                schema_entities=schema_entities,
            )

        message = str(error.value)
        assert "Pilot" in message
        assert "schema/Pilot.md" in message
        assert "Nothing was written" in message
        assert "- Missing required frontmatter key: owner" in message
        assert "status" in message and "retired" in message

    @pytest.mark.asyncio
    async def test_satisfied_schema_accepts_the_write(self):
        schema_entities = [
            _schema_entity(
                schema={"status": "string"},
                settings={"enforce_on_write": True},
            )
        ]

        await _reject(
            _frontmatter("status: draft"),
            schema_entities=schema_entities,
            observations=[Observation(category="status", content="draft")],
            relations=[Relation(type="works_on", target="Project")],
        )

    @pytest.mark.asyncio
    async def test_observation_without_category_counts_as_note(self):
        schema_entities = [
            _schema_entity(
                schema={"status": "string"},
                settings={"enforce_on_write": True},
            )
        ]

        with pytest.raises(NoteSchemaViolation, match="status"):
            await _reject(
                _frontmatter(),
                schema_entities=schema_entities,
                observations=[Observation(category=None, content="unrelated")],
            )


# --- The previous revision still governs the write ---


class TestExistingRevisionStillGoverns:
    @pytest.mark.asyncio
    async def test_removing_the_type_cannot_bypass_the_schema(self):
        schema_entities = [
            _schema_entity(settings={"enforce_on_write": True}, schema={"status": "string"})
        ]

        with pytest.raises(NoteSchemaViolation, match="status"):
            await _reject(
                _frontmatter(note_type=None),
                existing_markdown=_frontmatter(),
                schema_entities=schema_entities,
            )

    @pytest.mark.asyncio
    async def test_an_identical_schema_is_validated_once(self, monkeypatch):
        validated: list[str] = []
        real_validate_note = schema_write_enforcement.validate_note

        def spy(note_identifier, definition, observations, relations, **kwargs):
            validated.append(note_identifier)
            return real_validate_note(
                note_identifier, definition, observations, relations, **kwargs
            )

        monkeypatch.setattr(schema_write_enforcement, "validate_note", spy)
        schema_entities = [
            _schema_entity(settings={"enforce_on_write": True}, schema={"status": "string"})
        ]

        await _reject(
            _frontmatter("status: draft"),
            existing_markdown=_frontmatter(),
            schema_entities=schema_entities,
        )

        assert validated == ["notes/Pilot.md"]

    @pytest.mark.asyncio
    async def test_inline_schema_on_the_proposal_enforces(self):
        markdown = _frontmatter("schema:\n  status: string\nsettings:\n  enforce_on_write: true")

        with pytest.raises(NoteSchemaViolation) as error:
            await _reject(markdown)

        assert "inline schema" in str(error.value)
        assert "status" in str(error.value)


# --- A note whose YAML spells `type:` as something other than text ---


class TestNonStringNoteType:
    """A note indexed from disk can carry a type YAML did not spell as text (#2390)."""

    @pytest.mark.parametrize(
        ("markdown", "indexed_type"),
        [
            ("---\ntype: 2024\ntitle: First pilot\n---\n\nA pilot note.\n", "2024"),
            ("---\ntype: true\ntitle: First pilot\n---\n\nA pilot note.\n", "True"),
            ("---\ntype:\n  - Pilot\ntitle: First pilot\n---\n\nA pilot note.\n", "Pilot"),
        ],
        ids=["int", "bool", "list"],
    )
    @pytest.mark.asyncio
    async def test_the_indexed_type_still_resolves_its_schema(self, markdown, indexed_type):
        schema_entities = [
            _schema_entity(
                covered=indexed_type,
                settings={"enforce_on_write": True},
                schema={"status": "string"},
            )
        ]

        with pytest.raises(NoteSchemaViolation, match="status"):
            await _reject(markdown, existing_markdown=markdown, schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_a_project_without_schema_notes_still_accepts_the_edit(self):
        markdown = "---\ntype: 2024\ntitle: First pilot\n---\n\nA pilot note.\n"

        await _reject(markdown, existing_markdown=markdown)


# --- An advisory inline schema that cannot be parsed ---


class TestUnparseableAdvisoryInlineSchema:
    """A typo in an inline schema that never opted in must not refuse writes."""

    BROKEN = _frontmatter("schema:\n  name: string\nsettings:\n  validation: banana")

    @pytest.mark.asyncio
    async def test_it_does_not_refuse_the_write(self):
        # The MCP regression: `settings.validation: banana` under an advisory inline
        # schema was raised out of resolution and turned into a 400 for the whole write.
        schema_entities = [
            _schema_entity(covered="Pilot", schema={"status": "string"}, settings={})
        ]

        await _reject(self.BROKEN, schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_it_is_skipped_when_the_type_reaches_no_schema(self):
        await _reject(_frontmatter("schema:\n  name: string", note_type="Unknown"))

    @pytest.mark.asyncio
    async def test_it_cannot_neutralise_an_enforcing_type_schema(self):
        # Dropping the advisory inline schema falls through to `type:`, so the enforcing
        # schema that governs Pilot still refuses this write.
        schema_entities = [
            _schema_entity(settings={"enforce_on_write": True}, schema={"status": "string"})
        ]

        with pytest.raises(NoteSchemaViolation, match="status"):
            await _reject(self.BROKEN, schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_an_inline_opt_in_with_an_invalid_validation_fails_closed(self):
        markdown = _frontmatter(
            "schema:\n  status: string\nsettings:\n  enforce_on_write: true\n  validation: banana"
        )

        with pytest.raises(ValueError, match="Invalid settings.validation value"):
            await _reject(markdown)

    @pytest.mark.asyncio
    async def test_an_invalid_inline_opt_in_value_fails_closed(self):
        markdown = _frontmatter("schema:\n  status: string\nsettings:\n  enforce_on_write: banana")

        with pytest.raises(ValueError, match="Invalid settings.enforce_on_write value"):
            await _reject(markdown)


# --- Non-string schema field names ---

BOOLEAN_KEY_SCHEMA = "\n".join(
    [
        "---",
        "type: schema",
        "entity: Pilot",
        "schema:",
        "  on: string",
        "settings:",
        "  enforce_on_write: true",
        "---",
        "",
        "# Pilot schema",
    ]
)


class TestNonStringSchemaFieldNames:
    """YAML reads an unquoted `on` key as a bool, which field-name parsing refuses."""

    @pytest.mark.asyncio
    async def test_an_advisory_schema_with_one_does_not_refuse_the_write(self):
        schema_entities = [_schema_entity(settings={}, schema={"status": "string"})]
        advisory = BOOLEAN_KEY_SCHEMA.replace("  enforce_on_write: true\n", "")

        await _reject(
            _frontmatter(), schema_entities=schema_entities, accepted={"schema-1": advisory}
        )

    @pytest.mark.asyncio
    async def test_an_enforcing_schema_with_one_fails_closed(self):
        with pytest.raises(ValueError, match="not a string"):
            await _reject(
                _frontmatter(),
                schema_entities=[_schema_entity()],
                accepted={"schema-1": BOOLEAN_KEY_SCHEMA},
            )

    @pytest.mark.asyncio
    async def test_an_advisory_inline_schema_with_one_does_not_refuse_the_write(self):
        await _reject(_frontmatter("schema:\n  on: string"))

    @pytest.mark.asyncio
    async def test_an_enforcing_inline_schema_with_one_fails_closed(self):
        markdown = _frontmatter("schema:\n  on: string\nsettings:\n  enforce_on_write: true")

        with pytest.raises(ValueError, match="not a string"):
            await _reject(markdown)


# --- A required heading is an enforcing rule too ---


class TestRequiredSectionsEnforce:
    """The guard hands the validator the prepared body, so settings.sections gates writes."""

    @staticmethod
    def _schema(*, sections: list[str] | None = None) -> list[Entity]:
        return [
            _schema_entity(
                settings={"enforce_on_write": True, "sections": sections or ["Decisions"]},
                schema={"status": "string"},
            )
        ]

    @pytest.mark.asyncio
    async def test_a_missing_heading_refuses_a_write_whose_frontmatter_is_fine(self):
        markdown = "\n".join(["---", "type: Pilot", "status: active", "---", "", "A pilot note."])

        with pytest.raises(NoteSchemaViolation, match="Missing heading: Decisions"):
            await _reject(markdown, schema_entities=self._schema())

    @pytest.mark.asyncio
    async def test_the_heading_present_accepts_the_same_write(self):
        markdown = "\n".join(
            [
                "---",
                "type: Pilot",
                "status: active",
                "---",
                "",
                "## Decisions",
                "",
                "A pilot note.",
            ]
        )

        await _reject(markdown, schema_entities=self._schema())

    @pytest.mark.asyncio
    async def test_an_indented_heading_is_code_not_the_heading(self):
        # strip=False is load-bearing: a stripped body promotes `    # Decisions` to a
        # countable heading and lets an invalid note through (#2385).
        markdown = "\n".join(
            [
                "---",
                "type: Pilot",
                "status: active",
                "---",
                "",
                "    # Decisions",
                "",
                "A pilot note.",
            ]
        )

        with pytest.raises(NoteSchemaViolation, match="Missing heading: Decisions"):
            await _reject(markdown, schema_entities=self._schema())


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

        with pytest.raises(NoteSchemaViolation, match="status"):
            await _reject(
                _frontmatter(),
                schema_entities=[schema_entity],
                accepted={"schema-1": accepted_markdown},
            )

    @pytest.mark.asyncio
    async def test_schema_note_without_accepted_row_uses_indexed_metadata(self):
        # Indexed metadata stringifies values, so enforcement must parse 'True'.
        schema_entities = [
            _schema_entity(
                settings={"enforce_on_write": "True"},
                schema={"status": "string"},
            )
        ]

        with pytest.raises(NoteSchemaViolation, match="status"):
            await _reject(_frontmatter(), schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_invalid_enforcement_setting_fails_closed(self):
        # A schema note that cannot say whether it enforces must not silently stop.
        schema_entities = [_schema_entity(settings={"enforce_on_write": "banana"})]

        with pytest.raises(ValueError, match="settings.enforce_on_write"):
            await _reject(_frontmatter(), schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_unparseable_non_enforcing_schema_does_not_refuse_the_write(self):
        # `settings: {validation: off}` resolves to False in YAML, which the parser
        # rejects. This schema never asked to enforce, so it must not take writes of
        # its type down with it; bm_schema_validate reports the parse error instead.
        schema_entities = [_schema_entity(settings={"validation": False})]

        await _reject(_frontmatter(), schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_unparseable_enforcing_schema_fails_closed(self):
        schema_entities = [
            _schema_entity(
                entity_metadata={
                    "type": "schema",
                    "entity": "Pilot",
                    "settings": {"enforce_on_write": True},
                }
            )
        ]

        with pytest.raises(ValueError, match="missing required 'schema' dict"):
            await _reject(_frontmatter(), schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_enforcing_schema_with_malformed_settings_fails_closed(self):
        # `validation: off` is another resistable typo, but this schema asked to
        # enforce, so the parse error must surface instead of switching enforcement off.
        schema_entities = [
            _schema_entity(
                schema={"owner": "string"},
                settings={"validation": False, "enforce_on_write": True},
            )
        ]

        with pytest.raises(ValueError, match="Invalid settings.validation value"):
            await _reject(_frontmatter(), schema_entities=schema_entities)

    @pytest.mark.asyncio
    async def test_a_later_duplicate_schema_is_not_consulted(self):
        # The router judges with the oldest match, so a newer duplicate that cannot be
        # parsed must not refuse a write the winning schema accepts.
        winning = _schema_entity(
            external_id="schema-1",
            file_path="schema/Pilot.md",
            permalink="schema/pilot",
            schema={"status": "string"},
            settings={"enforce_on_write": True},
        )
        duplicate = _schema_entity(
            external_id="schema-2",
            title="Pilot copy",
            file_path="schema/Pilot copy.md",
            permalink="schema/pilot-copy",
            entity_metadata={
                "type": "schema",
                "entity": "Pilot",
                "settings": {"enforce_on_write": True},
            },
        )

        await _reject(
            _frontmatter("status: draft"),
            schema_entities=[winning, duplicate],
        )

    @pytest.mark.asyncio
    async def test_schema_note_without_a_schema_dict_and_no_enforcement_is_skipped(self):
        schema_entities = [
            _schema_entity(
                entity_metadata={"type": "schema", "entity": "Pilot"},
            )
        ]

        await _reject(_frontmatter(), schema_entities=schema_entities)


# --- Where the coverage read starts from ---


class TestCoverageSource:
    @pytest.mark.asyncio
    async def test_a_known_empty_path_list_reads_nothing(self):
        # The caller scanned the project's note paths and saw no schema note, so the
        # guard must not spend a query proving it.
        session = _session([])

        coverage = await load_project_schema_coverage(session, project_id=1, schema_file_paths=())

        assert coverage.schema_entities == ()
        assert coverage.schema_frontmatters == {}
        session.execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_known_paths_are_read_as_schema_notes(self):
        session = _session(
            [_schema_entity()],
            {"schema-1": "\n".join(["---", "type: schema", "entity: Pilot", "---", ""])},
        )

        coverage = await load_project_schema_coverage(
            session,
            project_id=1,
            schema_file_paths=("schema/Pilot.md",),
        )

        assert [entity.external_id for entity in coverage.schema_entities] == ["schema-1"]
        assert coverage.schema_frontmatters["schema-1"] == {"type": "schema", "entity": "Pilot"}
        assert session.execute.await_count == 2
