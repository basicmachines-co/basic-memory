"""A schema's settings.sections requires Markdown headings in the note body (#547).

Presence only: heading level, nesting and document order are free, a heading repeated
in the note satisfies its requirement once, and a heading inside fenced code does not
count. A note whose body the caller could not read keeps today's report.
"""

from textwrap import dedent

from basic_memory.picoschema.inference import ObservationData
from basic_memory.picoschema.parser import SchemaDefinition, SchemaField, ValidationMode
from basic_memory.picoschema.validator import validate_note

# Short alias for test readability
Obs = ObservationData


def _schema(
    *fields: SchemaField,
    sections: tuple[str, ...] = (),
    validation: ValidationMode = "warn",
) -> SchemaDefinition:
    return SchemaDefinition(
        entity="meeting",
        version=1,
        fields=list(fields),
        validation_mode=validation,
        sections=sections,
    )


def _validate(schema: SchemaDefinition, body: str | None) -> list[str]:
    """The heading diagnostic the schema reports for a body, if any."""
    result = validate_note(
        "meetings/standup",
        schema,
        [Obs("note", "agreed on the plan")],
        [],
        body=body,
    )
    return result.warnings + result.errors


def test_a_schema_without_sections_reports_nothing():
    """Schemas that list no headings keep their existing behavior."""
    result = validate_note(
        "meetings/standup",
        _schema(SchemaField(name="note", type="string", required=True)),
        [Obs("note", "agreed on the plan")],
        [],
        body="## Agenda\n\nNo decisions recorded.\n",
    )

    assert result.warnings == []
    assert result.errors == []
    assert result.passed is True


def test_a_present_heading_passes():
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Decisions",)),
        [],
        [],
        body=dedent("""\
            ## Decisions

            We ship on Friday.
        """),
    )

    assert result.warnings == []
    assert result.errors == []
    assert result.passed is True


def test_a_missing_heading_warns_in_warn_mode():
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Attendees", "Decisions")),
        [],
        [],
        body="## Agenda\n\nWe ship on Friday.\n",
    )

    assert result.warnings == ["Missing heading: Attendees", "Missing heading: Decisions"]
    assert result.errors == []
    assert result.passed is True


def test_a_missing_heading_is_an_error_in_strict_mode():
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Decisions",), validation="strict"),
        [],
        [],
        body="## Agenda\n\nWe ship on Friday.\n",
    )

    assert result.warnings == []
    assert result.errors == ["Missing heading: Decisions"]
    assert result.passed is False


def test_a_repeated_heading_satisfies_the_requirement_once():
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Decisions",)),
        [],
        [],
        body=dedent("""\
            ## Decisions

            We ship on Friday.

            ## Decisions

            Actually, Monday.
        """),
    )

    assert result.warnings == []
    assert result.errors == []


def test_a_nested_heading_satisfies_the_requirement():
    """Level and nesting are free: ### Decisions under ## Planning still counts."""
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Decisions",)),
        [],
        [],
        body=dedent("""\
            ## Planning

            ### Decisions

            We ship on Friday.
        """),
    )

    assert result.warnings == []


def test_an_out_of_order_heading_satisfies_the_requirement():
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Decisions", "Attendees")),
        [],
        [],
        body=dedent("""\
            # Attendees

            Paul and Claude.

            # Decisions

            We ship on Friday.
        """),
    )

    assert result.warnings == []


def test_a_heading_inside_fenced_code_does_not_count():
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Decisions",)),
        [],
        [],
        body=dedent("""\
            ## Agenda

            Here is the shape we want:

            ```markdown
            ## Decisions
            ```

            Nothing decided yet.
        """),
    )

    assert result.warnings == ["Missing heading: Decisions"]


def test_missing_headings_are_reported_in_authored_order():
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Action Items", "Attendees", "Decisions")),
        [],
        [],
        body="## Attendees\n\nPaul and Claude.\n",
    )

    assert result.warnings == ["Missing heading: Action Items", "Missing heading: Decisions"]


def test_no_body_reports_nothing():
    """A caller that could not read the body skips heading checks instead of guessing."""
    result = validate_note(
        "meetings/standup",
        _schema(sections=("Decisions",), validation="strict"),
        [],
        [],
        body=None,
    )

    assert result.warnings == []
    assert result.errors == []
    assert result.passed is True
