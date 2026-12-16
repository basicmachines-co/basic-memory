"""Schema fields are satisfied by a frontmatter key or an observation category (#1973).

Frontmatter is checked first. Inference and drift count frontmatter keys as fields.
Declared frontmatter types are checked against the raw YAML values (#2202).
"""

from datetime import UTC, date, datetime
from typing import Any

import pytest

from basic_memory.picoschema.diff import diff_schema
from basic_memory.picoschema.inference import (
    NoteData,
    ObservationData,
    frontmatter_values,
    infer_schema,
)
from basic_memory.picoschema.parser import (
    SchemaDefinition,
    SchemaField,
    ValidationMode,
    parse_picoschema,
)
from basic_memory.picoschema.validator import validate_note

Obs = ObservationData


def _schema(*fields: SchemaField) -> SchemaDefinition:
    return SchemaDefinition(
        entity="meeting", version=1, fields=list(fields), validation_mode="warn"
    )


def _note(
    identifier: str,
    frontmatter: dict[str, Any] | None = None,
    observations: list[ObservationData] | None = None,
) -> NoteData:
    return NoteData(
        identifier=identifier,
        observations=observations or [],
        relations=[],
        frontmatter={"title": identifier, "type": "meeting", **(frontmatter or {})},
    )


ATTENDEES = SchemaField(name="attendees", type="integer", required=True)
STATUS = SchemaField(
    name="status", type="enum", required=True, is_enum=True, enum_values=["open", "done"]
)


# --- Validation ---


def test_a_frontmatter_key_satisfies_a_required_field():
    result = validate_note("standup", _schema(ATTENDEES), [], [], frontmatter={"attendees": 4})

    assert result.warnings == []
    [field_result] = result.field_results
    assert (field_result.status, field_result.values) == ("present", ["4"])


def test_an_observation_still_satisfies_a_field():
    result = validate_note("standup", _schema(ATTENDEES), [Obs("attendees", "4")], [], {})

    assert result.warnings == []
    assert result.field_results[0].values == ["4"]


def test_frontmatter_is_checked_before_observations():
    result = validate_note(
        "standup",
        _schema(STATUS),
        [Obs("status", "blocked")],
        [],
        frontmatter={"status": "open"},
    )

    assert result.warnings == []
    assert result.field_results[0].values == ["open"]
    # The observation of the same name is the field's, not an unmatched category.
    assert result.unmatched_observations == {}


def test_enum_checks_apply_to_frontmatter_values():
    result = validate_note("standup", _schema(STATUS), [], [], frontmatter={"status": "blocked"})

    assert result.field_results[0].status == "enum_mismatch"
    assert result.warnings == ["Field 'status' has invalid value(s): blocked (allowed: open, done)"]


# --- Tag shorthand in content enums (#2290 review) ---
# A note's `tags: infra, hiring` is note-format shorthand the indexer splits into tags,
# so an enum over tags compares the split tags, not the whole string.


TAGS_ENUM = SchemaField(
    name="tags", type="enum", required=True, is_enum=True, enum_values=["infra", "hiring"]
)


def test_shorthand_tags_satisfy_a_content_enum():
    """The #2290 finding: `tags: infra, hiring` satisfies `tags(enum): [infra, hiring]`."""
    result = validate_note("pilot", _schema(TAGS_ENUM), [], [], {"tags": "infra, hiring"})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["infra", "hiring"]
    assert result.warnings == []


def test_a_tag_list_satisfies_a_content_enum():
    """Control: the already-working list spelling still passes."""
    result = validate_note("pilot", _schema(TAGS_ENUM), [], [], {"tags": ["infra", "hiring"]})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["infra", "hiring"]
    assert result.warnings == []


def test_an_unknown_shorthand_tag_is_an_enum_mismatch():
    """The negative control: splitting the shorthand adds no new members."""
    result = validate_note("pilot", _schema(TAGS_ENUM), [], [], {"tags": "infra, oncall"})

    [field_result] = result.field_results
    assert field_result.status == "enum_mismatch"
    assert field_result.values == ["infra", "oncall"]
    assert result.warnings == ["Field 'tags' has invalid value(s): oncall (allowed: infra, hiring)"]


def test_a_hash_prefixed_tag_list_satisfies_a_content_enum():
    """`tags: ["#infra", hiring]` spells the tags the indexer stores."""
    result = validate_note("pilot", _schema(TAGS_ENUM), [], [], {"tags": ["#infra", "hiring"]})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["infra", "hiring"]
    assert result.warnings == []


def test_a_comma_inside_a_tag_list_item_satisfies_a_content_enum():
    """`tags: ["infra, hiring"]` is the shorthand written as one list item."""
    result = validate_note("pilot", _schema(TAGS_ENUM), [], [], {"tags": ["infra, hiring"]})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["infra", "hiring"]
    assert result.warnings == []


def test_an_unknown_tag_in_a_list_is_an_enum_mismatch():
    """The negative control: reading the tags adds no new members."""
    result = validate_note("pilot", _schema(TAGS_ENUM), [], [], {"tags": ["#infra", "oncall"]})

    [field_result] = result.field_results
    assert field_result.status == "enum_mismatch"
    assert field_result.values == ["infra", "oncall"]
    assert result.warnings == ["Field 'tags' has invalid value(s): oncall (allowed: infra, hiring)"]


def test_a_frontmatter_list_gives_one_value_per_item():
    topics = SchemaField(name="topics", type="string", required=True, is_array=True)

    result = validate_note("standup", _schema(topics), [], [], {"topics": ["infra", "hiring"]})

    assert result.field_results[0].values == ["infra", "hiring"]


def test_an_empty_frontmatter_key_falls_back_to_observations():
    result = validate_note(
        "standup", _schema(ATTENDEES), [Obs("attendees", "4")], [], {"attendees": []}
    )

    assert result.field_results[0].values == ["4"]


def test_a_missing_field_names_both_places_it_can_live():
    result = validate_note("standup", _schema(ATTENDEES), [], [], frontmatter={})

    assert result.warnings == [
        "Missing required field: attendees "
        "(expected attendees: in frontmatter or a [attendees] observation)"
    ]


# --- Declared types (#2202) ---


def _fm_schema(
    *frontmatter_fields: SchemaField,
    validation_mode: ValidationMode = "warn",
) -> SchemaDefinition:
    return SchemaDefinition(
        entity="pilot",
        version=1,
        fields=[],
        validation_mode=validation_mode,
        frontmatter_fields=list(frontmatter_fields),
    )


DESCRIPTION = SchemaField(name="description", type="string", required=False)


def test_a_numeric_value_does_not_satisfy_a_declared_string():
    """The #2202 report: `description: 123` used to be stringified into a pass."""
    result = validate_note("pilot", _fm_schema(DESCRIPTION), [], [], {"description": 123})

    [field_result] = result.field_results
    assert field_result.status == "type_mismatch"
    assert result.passed is True
    assert result.warnings == [
        "Frontmatter key 'description' has invalid type: integer (expected string)"
    ]
    # The report still shows what was found, stringified.
    assert field_result.values == ["123"]


def test_strict_mode_reports_a_type_mismatch_as_an_error():
    schema = _fm_schema(DESCRIPTION, validation_mode="strict")

    result = validate_note("pilot", schema, [], [], {"description": 123})

    assert result.passed is False
    assert result.warnings == []
    assert result.errors == [
        "Frontmatter key 'description' has invalid type: integer (expected string)"
    ]


def test_a_scalar_does_not_satisfy_a_declared_array():
    topics = SchemaField(name="topics", type="string", required=False, is_array=True)

    result = validate_note("pilot", _fm_schema(topics), [], [], {"topics": "single"})

    assert result.field_results[0].status == "type_mismatch"
    assert result.warnings == [
        "Frontmatter key 'topics' has invalid type: string (expected array of string)"
    ]


def test_array_item_types_are_checked():
    tags = SchemaField(name="tags", type="string", required=True, is_array=True)

    result = validate_note("pilot", _fm_schema(tags), [], [], {"tags": ["infra", 5]})

    assert result.field_results[0].status == "type_mismatch"
    assert result.warnings == [
        "Frontmatter key 'tags' has invalid array item type(s): 5 (expected string)"
    ]


@pytest.mark.parametrize(
    ("value", "declared_type", "found"),
    [
        (True, "string", "boolean"),
        (123, "string", "integer"),
        (1.5, "integer", "number"),
        (["a"], "string", "array"),
        ({"a": 1}, "string", "object"),
        (date(2025, 1, 5), "integer", "date"),
        (datetime(2025, 1, 5, 10, 30), "integer", "datetime"),
    ],
)
def test_a_type_mismatch_names_the_value_type_found(value, declared_type, found):
    field = SchemaField(name="description", type=declared_type, required=False)

    result = validate_note("pilot", _fm_schema(field), [], [], {"description": value})

    assert result.field_results[0].status == "type_mismatch"
    assert f"invalid type: {found} (expected {declared_type})" in result.warnings[0]


@pytest.mark.parametrize(
    ("value", "declared_type"),
    [
        ("a", "string"),
        (4, "integer"),
        (1.5, "number"),
        (True, "boolean"),
        ({"nested": True}, "any"),
        (date(2025, 1, 5), "string"),
    ],
)
def test_valid_scalar_types_are_present(value, declared_type):
    field = SchemaField(name="description", type=declared_type, required=True)

    result = validate_note("pilot", _fm_schema(field), [], [], {"description": value})

    assert result.field_results[0].status == "present"
    assert result.warnings == []


def test_a_list_of_strings_satisfies_a_declared_array():
    topics = SchemaField(name="topics", type="string", required=True, is_array=True)

    result = validate_note("pilot", _fm_schema(topics), [], [], {"topics": ["a", "b"]})

    assert result.field_results[0].status == "present"
    assert result.field_results[0].values == ["a", "b"]
    assert result.warnings == []


def test_tags_shorthand_satisfies_a_declared_array():
    """A bare `tags: a,b` string is note-format shorthand, not a scalar-for-array error."""
    tags = SchemaField(name="tags", type="string", required=True, is_array=True)

    result = validate_note("pilot", _fm_schema(tags), [], [], {"tags": "infra,hiring"})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["infra", "hiring"]
    assert result.warnings == []


def test_a_tag_list_satisfies_a_declared_frontmatter_enum():
    result = validate_note("pilot", _fm_schema(TAGS_ENUM), [], [], {"tags": ["#infra", "hiring"]})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["infra", "hiring"]
    assert result.warnings == []


def test_a_tag_shorthand_satisfies_a_declared_frontmatter_enum():
    result = validate_note("pilot", _fm_schema(TAGS_ENUM), [], [], {"tags": "infra, hiring"})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["infra", "hiring"]
    assert result.warnings == []


def test_an_unknown_tag_in_a_list_fails_a_declared_frontmatter_enum():
    result = validate_note("pilot", _fm_schema(TAGS_ENUM), [], [], {"tags": ["#infra", "oncall"]})

    [field_result] = result.field_results
    assert field_result.status == "enum_mismatch"
    assert field_result.values == ["infra", "oncall"]
    assert result.warnings == [
        "Frontmatter key 'tags' has invalid value(s): oncall (allowed: infra, hiring)"
    ]


@pytest.mark.parametrize("value", [[], [None], [""], ["  "], "", "  "])
def test_an_empty_tags_value_fails_a_required_frontmatter_enum(value):
    """A tags value that spells no tags is a missing key, not an empty member list.

    parse_tags drops every empty item, so `tags: []` used to compare equal to the
    declared members and report the key present with values=[] on this path.
    """
    schema = _fm_schema(TAGS_ENUM, validation_mode="strict")

    result = validate_note("pilot", schema, [], [], {"tags": value})

    [field_result] = result.field_results
    assert field_result.status == "missing"
    assert field_result.values == []
    assert result.passed is False
    assert result.errors == ["Missing required frontmatter key: tags"]


def test_an_empty_optional_tags_value_is_silent():
    tags = SchemaField(
        name="tags", type="enum", required=False, is_enum=True, enum_values=["infra", "hiring"]
    )

    result = validate_note("pilot", _fm_schema(tags), [], [], {"tags": []})

    [field_result] = result.field_results
    assert field_result.status == "missing"
    assert result.warnings == []
    assert result.errors == []
    assert result.passed is True


@pytest.mark.parametrize("value", [[], [None], ""])
def test_a_non_tag_enum_keeps_its_enum_mismatch(value):
    """The empty-value guard reads tags only; other enums keep their old diagnostic."""
    result = validate_note("standup", _fm_schema(STATUS), [], [], {"status": value})

    assert result.field_results[0].status == "enum_mismatch"


def test_an_empty_tag_list_still_satisfies_a_declared_array():
    """`tags(array): string` checks item types, not how many items there are."""
    tags = SchemaField(name="tags", type="string", required=True, is_array=True)

    result = validate_note("pilot", _fm_schema(tags), [], [], {"tags": []})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert result.warnings == []


def test_an_unknown_tag_beside_an_empty_item_is_an_enum_mismatch():
    result = validate_note("pilot", _fm_schema(TAGS_ENUM), [], [], {"tags": ["", "oncall"]})

    [field_result] = result.field_results
    assert field_result.status == "enum_mismatch"
    assert field_result.values == ["oncall"]


def test_empty_values_stay_present_because_cardinality_is_not_checked():
    """Non-empty checks are documented as out of scope, so "" and [] still pass."""
    schema = _fm_schema(
        DESCRIPTION, SchemaField(name="topics", type="string", required=False, is_array=True)
    )

    result = validate_note("pilot", schema, [], [], {"description": "", "topics": []})

    assert [fr.status for fr in result.field_results] == ["present", "present"]
    assert result.warnings == []


# --- Timestamp enums (#2290 review) ---


SLOT_ENUM = SchemaField(
    name="slot",
    type="enum",
    required=True,
    is_enum=True,
    enum_values=["2026-12-12T10:30:00+00:00"],
)
# What an unquoted `slot: 2026-12-12T10:30:00Z` parses to.
SLOT = datetime(2026, 12, 12, 10, 30, tzinfo=UTC)


def test_an_unquoted_timestamp_satisfies_an_enum_field():
    """An ordinary schema field compares the timestamp's ISO spelling, not str()."""
    result = validate_note("slot", _schema(SLOT_ENUM), [], [], {"slot": SLOT})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["2026-12-12T10:30:00+00:00"]
    assert result.warnings == []


def test_an_unquoted_timestamp_satisfies_a_declared_frontmatter_enum():
    result = validate_note("slot", _fm_schema(SLOT_ENUM), [], [], {"slot": SLOT})

    [field_result] = result.field_results
    assert field_result.status == "present"
    assert field_result.values == ["2026-12-12T10:30:00+00:00"]
    assert result.warnings == []


def test_a_different_unquoted_timestamp_is_still_an_enum_mismatch():
    """Normalizing the comparison must not turn every timestamp into a member."""
    other = datetime(2026, 12, 12, 11, 0, tzinfo=UTC)

    field_result = validate_note("slot", _schema(SLOT_ENUM), [], [], {"slot": other})
    fm_result = validate_note("slot", _fm_schema(SLOT_ENUM), [], [], {"slot": other})

    assert field_result.field_results[0].status == "enum_mismatch"
    assert "2026-12-12T11:00:00+00:00" in field_result.warnings[0]
    assert fm_result.field_results[0].status == "enum_mismatch"
    assert "2026-12-12T11:00:00+00:00" in fm_result.warnings[0]


# --- Timestamp enums on the declaration side (#2291 review) ---
# The declaration goes through the parser, so a schema file's unquoted
# `slot?(enum): [2026-12-12T10:30:00Z]` and a note's unquoted timestamp meet as the
# same ISO 8601 text.


def test_declared_timestamp_enum_member_satisfies_both_paths():
    [declared] = parse_picoschema({"slot?(enum)": [SLOT]})

    result = validate_note("slot", _schema(declared), [], [], {"slot": SLOT})
    fm_result = validate_note("slot", _fm_schema(declared), [], [], {"slot": SLOT})

    for validated in (result, fm_result):
        [field_result] = validated.field_results
        assert field_result.status == "present"
        assert field_result.values == ["2026-12-12T10:30:00+00:00"]
        assert validated.warnings == []


def test_a_different_unquoted_timestamp_still_fails_a_declared_timestamp_enum():
    """Normalizing the declaration must not turn every timestamp into a member."""
    [declared] = parse_picoschema({"slot?(enum)": [SLOT]})
    other = datetime(2026, 12, 12, 11, 0, tzinfo=UTC)

    result = validate_note("slot", _schema(declared), [], [], {"slot": other})
    fm_result = validate_note("slot", _fm_schema(declared), [], [], {"slot": other})

    assert result.field_results[0].status == "enum_mismatch"
    assert "2026-12-12T11:00:00+00:00" in result.warnings[0]
    assert fm_result.field_results[0].status == "enum_mismatch"
    assert "2026-12-12T11:00:00+00:00" in fm_result.warnings[0]


def test_declared_type_checks_still_read_the_raw_timestamp_value():
    """Declared types keep the raw YAML type, so a datetime is not an integer."""
    schema = _fm_schema(SchemaField(name="slot", type="integer", required=False))

    result = validate_note("slot", schema, [], [], {"slot": SLOT})

    [field_result] = result.field_results
    assert field_result.status == "type_mismatch"
    assert result.warnings == [
        "Frontmatter key 'slot' has invalid type: datetime (expected integer)"
    ]


def test_frontmatter_values_skip_nulls():
    assert frontmatter_values({"a": None, "b": [None, 2], "c": [], "d": "x"}) == {
        "b": ["2"],
        "d": ["x"],
    }


# --- Inference ---


def test_infer_counts_frontmatter_keys_and_skips_note_keys():
    notes = [
        _note("monday", {"attendees": 4, "tags": ["standup"]}, [Obs("action", "ship")]),
        _note("tuesday", {"attendees": 5}, [Obs("action", "review")]),
    ]

    result = infer_schema("meeting", notes)

    by_name = {freq.name: freq for freq in result.field_frequencies}
    assert set(by_name) == {"attendees", "action"}
    assert by_name["attendees"].source == "frontmatter"
    assert by_name["attendees"].sample_values == ["4", "5"]
    assert result.suggested_schema == {"attendees": "string", "action": "string"}


def test_infer_counts_a_field_once_per_note_from_either_place():
    notes = [
        _note("monday", {"attendees": 4}, [Obs("attendees", "four")]),
        _note("tuesday", observations=[Obs("attendees", "5")]),
        _note("wednesday", observations=[Obs("attendees", "6")]),
    ]

    [freq] = infer_schema("meeting", notes).field_frequencies

    assert (freq.count, freq.is_array) == (3, False)
    # Most of its notes keep it as an observation.
    assert freq.source == "observation"
    assert freq.sample_values == ["4", "5", "6"]


# --- Drift ---


def test_diff_does_not_drop_a_field_kept_in_frontmatter():
    notes = [_note("monday", {"attendees": 4}), _note("tuesday", {"attendees": 5})]

    drift = diff_schema(_schema(ATTENDEES), notes)

    assert drift.dropped_fields == []
    assert drift.new_fields == []


def test_diff_reports_a_new_frontmatter_key():
    notes = [_note("monday", {"attendees": 4, "room": "A"}), _note("tuesday", {"attendees": 5})]

    drift = diff_schema(_schema(ATTENDEES), notes)

    assert [(freq.name, freq.source) for freq in drift.new_fields] == [("room", "frontmatter")]


def test_diff_does_not_let_frontmatter_stand_in_for_a_relation():
    owner = SchemaField(name="owner", type="Person", required=True, is_entity_ref=True)
    notes = [_note("monday", {"owner": "Alice"}), _note("tuesday", {"owner": "Bob"})]

    drift = diff_schema(_schema(owner), notes)

    assert [(freq.name, freq.source) for freq in drift.dropped_fields] == [("owner", "relation")]


def test_diff_treats_settings_frontmatter_keys_as_declared():
    schema = _schema(ATTENDEES)
    schema.frontmatter_fields = [SchemaField(name="status", type="string", required=True)]
    notes = [_note("monday", {"attendees": 4, "status": "open"})]

    assert diff_schema(schema, notes).new_fields == []


def test_diff_counts_a_declared_built_in_key():
    tags = SchemaField(name="tags", type="string", required=True, is_array=True)
    notes = [_note("monday", {"tags": ["standup", "team"]}), _note("tuesday", {"tags": ["a", "b"]})]

    drift = diff_schema(_schema(tags), notes)

    assert drift.dropped_fields == []
    assert drift.cardinality_changes == []
    assert drift.new_fields == []
