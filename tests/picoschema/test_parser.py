"""Tests for basic_memory.picoschema.parser -- Picoschema parsing."""

from datetime import UTC, datetime

import pytest

from basic_memory.file_utils import parse_frontmatter
from basic_memory.picoschema.parser import (
    SchemaDefinition,
    parse_enforce_on_write,
    parse_picoschema,
    parse_schema_note,
    parse_sections,
    _field_name,
    _parse_field_key,
    _parse_field_key_parts,
    _parse_type_and_description,
    _parse_enum_string,
    _is_entity_ref_type,
    SCALAR_TYPES,
)


# --- _parse_field_key ---


class TestParseFieldKey:
    def test_simple_required(self):
        name, required, is_array, is_enum, is_object = _parse_field_key("name")
        assert name == "name"
        assert required is True
        assert is_array is False
        assert is_enum is False
        assert is_object is False

    def test_optional(self):
        name, required, is_array, is_enum, is_object = _parse_field_key("role?")
        assert name == "role"
        assert required is False

    def test_array(self):
        name, required, is_array, is_enum, is_object = _parse_field_key("tags(array)")
        assert name == "tags"
        assert required is True
        assert is_array is True

    def test_optional_array(self):
        name, required, is_array, is_enum, is_object = _parse_field_key("tags?(array)")
        assert name == "tags"
        assert required is False
        assert is_array is True

    def test_array_with_description_in_modifier(self):
        name, required, is_array, is_enum, is_object = _parse_field_key("tags(array, list of tags)")
        assert name == "tags"
        assert required is True
        assert is_array is True
        assert is_enum is False
        assert is_object is False

    def test_optional_array_with_description_in_modifier(self):
        name, required, is_array, is_enum, is_object = _parse_field_key(
            "tags?(array, list of tags)"
        )
        assert name == "tags"
        assert required is False
        assert is_array is True

    def test_enum(self):
        name, required, is_array, is_enum, is_object = _parse_field_key("status?(enum)")
        assert name == "status"
        assert required is False
        assert is_enum is True

    def test_enum_with_description_in_modifier(self):
        name, required, is_array, is_enum, is_object = _parse_field_key(
            "status(enum, current state)"
        )
        assert name == "status"
        assert required is True
        assert is_enum is True

    def test_object(self):
        name, required, is_array, is_enum, is_object = _parse_field_key("metadata?(object)")
        assert name == "metadata"
        assert required is False
        assert is_object is True

    def test_object_with_description_in_modifier(self):
        name, required, is_array, is_enum, is_object = _parse_field_key(
            "metadata?(object, nested metadata)"
        )
        assert name == "metadata"
        assert required is False
        assert is_object is True

    def test_required_enum(self):
        name, required, is_array, is_enum, is_object = _parse_field_key("status(enum)")
        assert name == "status"
        assert required is True
        assert is_enum is True


class TestParseFieldKeyParts:
    def test_modifier_description_returned(self):
        assert _parse_field_key_parts("tags(array, list of tags)") == (
            "tags",
            True,
            True,
            False,
            False,
            "list of tags",
        )

    def test_optional_enum_description_returned(self):
        assert _parse_field_key_parts("status?(enum, current state)") == (
            "status",
            False,
            False,
            True,
            False,
            "current state",
        )

    def test_no_modifier_description_is_none(self):
        assert _parse_field_key_parts("name") == (
            "name",
            True,
            False,
            False,
            False,
            None,
        )

    def test_description_can_contain_parentheses(self):
        assert _parse_field_key_parts("tags(array, labels (freeform))") == (
            "tags",
            True,
            True,
            False,
            False,
            "labels (freeform)",
        )

    def test_field_name_can_contain_parentheses_before_modifier(self):
        assert _parse_field_key_parts("risk(score)(array)") == (
            "risk(score)",
            True,
            True,
            False,
            False,
            None,
        )

    def test_optional_field_name_can_contain_parentheses_before_modifier(self):
        assert _parse_field_key_parts("risk(score)?(array, score buckets)") == (
            "risk(score)",
            False,
            True,
            False,
            False,
            "score buckets",
        )


# --- _parse_type_and_description ---


class TestParseTypeAndDescription:
    def test_type_only(self):
        type_str, desc = _parse_type_and_description("string")
        assert type_str == "string"
        assert desc is None

    def test_type_with_description(self):
        type_str, desc = _parse_type_and_description("string, full name")
        assert type_str == "string"
        assert desc == "full name"

    def test_entity_ref_with_description(self):
        type_str, desc = _parse_type_and_description("Organization, employer")
        assert type_str == "Organization"
        assert desc == "employer"

    def test_whitespace_handling(self):
        type_str, desc = _parse_type_and_description("  string , a description  ")
        assert type_str == "string"
        assert desc == "a description"


# --- _is_entity_ref_type ---


class TestIsEntityRefType:
    def test_scalar_types_not_entity_ref(self):
        for scalar in SCALAR_TYPES:
            assert _is_entity_ref_type(scalar) is False

    def test_capitalized_is_entity_ref(self):
        assert _is_entity_ref_type("Organization") is True
        assert _is_entity_ref_type("Person") is True

    def test_lowercase_not_entity_ref(self):
        assert _is_entity_ref_type("custom") is False

    def test_empty_string(self):
        assert _is_entity_ref_type("") is False


# --- _parse_enum_string ---


class TestParseEnumString:
    def test_bracketed_list_with_description(self):
        values, desc = _parse_enum_string("[active, blocked, done, abandoned], current state")
        assert values == ["active", "blocked", "done", "abandoned"]
        assert desc == "current state"

    def test_bracketed_list_without_description(self):
        values, desc = _parse_enum_string("[active, blocked]")
        assert values == ["active", "blocked"]
        assert desc is None

    def test_plain_string(self):
        values, desc = _parse_enum_string("active")
        assert values == ["active"]
        assert desc is None


# --- parse_picoschema ---


class TestParsePicoschema:
    def test_required_string_field(self):
        fields = parse_picoschema({"name": "string"})
        assert len(fields) == 1
        assert fields[0].name == "name"
        assert fields[0].type == "string"
        assert fields[0].required is True

    def test_optional_field(self):
        fields = parse_picoschema({"role?": "string"})
        assert fields[0].name == "role"
        assert fields[0].required is False

    def test_field_with_description(self):
        fields = parse_picoschema({"name": "string, full name"})
        assert fields[0].description == "full name"

    def test_array_field(self):
        fields = parse_picoschema({"tags?(array)": "string"})
        assert fields[0].name == "tags"
        assert fields[0].is_array is True
        assert fields[0].required is False

    def test_array_field_with_description_in_modifier(self):
        fields = parse_picoschema({"tags(array, list of tags)": "string"})
        assert fields[0].name == "tags"
        assert fields[0].type == "string"
        assert fields[0].is_array is True
        assert fields[0].description == "list of tags"

    def test_parenthesized_field_name_with_array_modifier(self):
        fields = parse_picoschema({"risk(score)(array)": "string"})
        assert fields[0].name == "risk(score)"
        assert fields[0].type == "string"
        assert fields[0].is_array is True

    def test_entity_ref_field(self):
        fields = parse_picoschema({"works_at?": "Organization, employer"})
        assert fields[0].name == "works_at"
        assert fields[0].type == "Organization"
        assert fields[0].is_entity_ref is True
        assert fields[0].description == "employer"

    def test_enum_field_with_list(self):
        fields = parse_picoschema({"status?(enum)": ["active", "inactive"]})
        assert fields[0].name == "status"
        assert fields[0].is_enum is True
        assert fields[0].enum_values == ["active", "inactive"]

    def test_enum_field_with_description_in_modifier(self):
        fields = parse_picoschema({"status(enum, current state)": ["active", "inactive"]})
        assert fields[0].name == "status"
        assert fields[0].type == "enum"
        assert fields[0].required is True
        assert fields[0].is_enum is True
        assert fields[0].enum_values == ["active", "inactive"]
        assert fields[0].description == "current state"

    def test_enum_field_with_string(self):
        fields = parse_picoschema({"status?(enum)": "active"})
        assert fields[0].is_enum is True
        assert fields[0].enum_values == ["active"]

    def test_enum_values_coerced_to_string(self):
        fields = parse_picoschema({"year?(enum)": [2020, 2021, 2022]})
        assert fields[0].enum_values == ["2020", "2021", "2022"]

    def test_enum_timestamp_members_are_spelled_iso_8601(self):
        """An unquoted YAML timestamp member matches the indexer's ISO 8601 text."""
        fields = parse_picoschema({"slot?(enum)": [datetime(2026, 12, 12, 10, 30, tzinfo=UTC)]})
        assert fields[0].enum_values == ["2026-12-12T10:30:00+00:00"]

    def test_enum_timestamp_member_scalar_is_spelled_iso_8601(self):
        fields = parse_picoschema({"slot?(enum)": datetime(2026, 12, 12, 10, 30, tzinfo=UTC)})
        assert fields[0].enum_values == ["2026-12-12T10:30:00+00:00"]

    def test_quoted_enum_timestamp_members_are_not_reinterpreted(self):
        """Quoted members are authored strings, so their spelling is never rewritten."""
        fields = parse_picoschema({"slot?(enum)": ["2026-12-12T10:30:00Z", "active"]})
        assert fields[0].enum_values == ["2026-12-12T10:30:00Z", "active"]

    def test_enum_members_keep_strings_and_numbers_alongside_timestamps(self):
        fields = parse_picoschema(
            {"slot?(enum)": [datetime(2026, 12, 12, 10, 30, tzinfo=UTC), "active", 2020]}
        )
        assert fields[0].enum_values == ["2026-12-12T10:30:00+00:00", "active", "2020"]

    def test_enum_string_with_brackets_and_description(self):
        """Quoted picoschema enum string parsed from YAML frontmatter."""
        fields = parse_picoschema(
            {"status?(enum)": "[active, blocked, done, abandoned], current state"}
        )
        assert fields[0].is_enum is True
        assert fields[0].enum_values == ["active", "blocked", "done", "abandoned"]
        assert fields[0].description == "current state"

    def test_enum_string_with_brackets_no_description(self):
        fields = parse_picoschema({"status?(enum)": "[active, blocked]"})
        assert fields[0].is_enum is True
        assert fields[0].enum_values == ["active", "blocked"]
        assert fields[0].description is None

    def test_object_field(self):
        fields = parse_picoschema(
            {
                "address?(object)": {
                    "street": "string",
                    "city": "string",
                }
            }
        )
        assert fields[0].name == "address"
        assert fields[0].type == "object"
        assert len(fields[0].children) == 2
        assert fields[0].children[0].name == "street"
        assert fields[0].children[1].name == "city"

    def test_object_field_with_description_in_modifier(self):
        fields = parse_picoschema(
            {
                "address?(object, mailing address)": {
                    "street": "string",
                }
            }
        )
        assert fields[0].name == "address"
        assert fields[0].type == "object"
        assert fields[0].required is False
        assert fields[0].description == "mailing address"
        assert fields[0].children[0].name == "street"

    def test_dict_value_treated_as_object(self):
        """A dict value without explicit (object) is still treated as an object."""
        fields = parse_picoschema(
            {
                "metadata": {
                    "source": "string",
                }
            }
        )
        assert fields[0].type == "object"
        assert len(fields[0].children) == 1

    def test_multiple_fields(self):
        fields = parse_picoschema(
            {
                "name": "string",
                "role?": "string",
                "works_at?": "Organization",
            }
        )
        assert len(fields) == 3
        names = [f.name for f in fields]
        assert "name" in names
        assert "role" in names
        assert "works_at" in names


# --- parse_schema_note ---


class TestParseSchemaNote:
    def test_basic_schema_note(self):
        frontmatter = {
            "type": "schema",
            "entity": "Person",
            "version": 2,
            "schema": {
                "name": "string",
                "role?": "string",
            },
        }
        result = parse_schema_note(frontmatter)
        assert isinstance(result, SchemaDefinition)
        assert result.entity == "Person"
        assert result.version == 2
        assert len(result.fields) == 2
        assert result.validation_mode == "warn"

    def test_default_version(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
        }
        result = parse_schema_note(frontmatter)
        assert result.version == 1

    def test_strict_validation_mode(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {"validation": "strict"},
        }
        result = parse_schema_note(frontmatter)
        assert result.validation_mode == "strict"

    def test_error_validation_mode_aliases_strict(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {"validation": "error"},
        }
        result = parse_schema_note(frontmatter)
        assert result.validation_mode == "strict"

    @pytest.mark.parametrize("validation_mode", ["banana", "off", False, 42, None])
    def test_unknown_validation_mode_raises(self, validation_mode: object):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {"validation": validation_mode},
        }

        with pytest.raises(
            ValueError,
            match="expected one of: 'warn', 'strict', or 'error'",
        ):
            parse_schema_note(frontmatter)

    def test_missing_entity_raises(self):
        with pytest.raises(ValueError, match="entity"):
            parse_schema_note({"schema": {"name": "string"}})

    def test_missing_schema_dict_raises(self):
        with pytest.raises(ValueError, match="schema"):
            parse_schema_note({"entity": "Person"})

    def test_schema_not_dict_raises(self):
        with pytest.raises(ValueError, match="schema"):
            parse_schema_note({"entity": "Person", "schema": "not-a-dict"})

    def test_non_dict_settings_defaults_to_warn(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": "invalid",
        }
        result = parse_schema_note(frontmatter)
        assert result.validation_mode == "warn"

    def test_settings_frontmatter_parsed_into_frontmatter_fields(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {
                "validation": "warn",
                "frontmatter": {
                    "tags?(array)": "string",
                    "status?(enum)": ["draft", "published"],
                },
            },
        }
        result = parse_schema_note(frontmatter)
        assert len(result.frontmatter_fields) == 2
        names = {f.name for f in result.frontmatter_fields}
        assert "tags" in names
        assert "status" in names
        # Verify types are parsed correctly
        tags_field = next(f for f in result.frontmatter_fields if f.name == "tags")
        assert tags_field.is_array is True
        assert tags_field.required is False
        status_field = next(f for f in result.frontmatter_fields if f.name == "status")
        assert status_field.is_enum is True
        assert status_field.enum_values == ["draft", "published"]

    def test_settings_frontmatter_parses_modifier_descriptions(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {
                "validation": "warn",
                "frontmatter": {
                    "tags?(array, note tags)": "string",
                    "status?(enum, publication state)": ["draft", "published"],
                },
            },
        }
        result = parse_schema_note(frontmatter)

        tags_field = next(f for f in result.frontmatter_fields if f.name == "tags")
        assert tags_field.required is False
        assert tags_field.is_array is True
        assert tags_field.description == "note tags"

        status_field = next(f for f in result.frontmatter_fields if f.name == "status")
        assert status_field.required is False
        assert status_field.is_enum is True
        assert status_field.enum_values == ["draft", "published"]
        assert status_field.description == "publication state"

    def test_no_settings_frontmatter_defaults_to_empty(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
        }
        result = parse_schema_note(frontmatter)
        assert result.frontmatter_fields == []

    def test_non_dict_settings_frontmatter_defaults_to_empty(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {"validation": "warn", "frontmatter": "not-a-dict"},
        }
        result = parse_schema_note(frontmatter)
        assert result.frontmatter_fields == []

    def test_enforce_on_write_defaults_to_false(self):
        result = parse_schema_note({"entity": "Person", "schema": {"name": "string"}})
        assert result.enforce_on_write is False

    def test_enforce_on_write_reads_settings(self):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {"validation": "strict", "enforce_on_write": True},
        }
        result = parse_schema_note(frontmatter)
        assert result.enforce_on_write is True
        assert result.validation_mode == "strict"

    def test_enforce_on_write_reads_indexed_string_metadata(self):
        # Indexed entity_metadata stringifies every value, so a schema note whose only
        # copy is metadata spells its setting as the text 'True' (#2203).
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {"enforce_on_write": "True"},
        }
        result = parse_schema_note(frontmatter)
        assert result.enforce_on_write is True

    @pytest.mark.parametrize("value", ["banana", 42, [], {}])
    def test_invalid_enforce_on_write_raises(self, value: object):
        frontmatter = {
            "entity": "Person",
            "schema": {"name": "string"},
            "settings": {"enforce_on_write": value},
        }

        with pytest.raises(ValueError, match="settings.enforce_on_write"):
            parse_schema_note(frontmatter)

    def test_settings_sections_parsed_into_sections(self):
        frontmatter = {
            "entity": "Meeting",
            "schema": {"note?": "string"},
            "settings": {"validation": "warn", "sections": ["Attendees", " Decisions "]},
        }
        result = parse_schema_note(frontmatter)
        assert result.sections == ("Attendees", "Decisions")

    def test_no_settings_sections_defaults_to_empty(self):
        frontmatter = {
            "entity": "Meeting",
            "schema": {"note?": "string"},
        }
        result = parse_schema_note(frontmatter)
        assert result.sections == ()

    def test_a_sections_key_inside_schema_stays_an_ordinary_field(self):
        """Only settings.sections is a setting; schema.sections declares a field."""
        frontmatter = {
            "entity": "Meeting",
            "schema": {"sections": "string"},
            "settings": {"validation": "warn"},
        }
        result = parse_schema_note(frontmatter)
        assert result.sections == ()
        assert [f.name for f in result.fields] == ["sections"]


# --- parse_enforce_on_write ---


class TestParseEnforceOnWrite:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (True, True),
            (False, False),
            (None, False),
            ("true", True),
            ("True", True),
            ("YES", True),
            ("on", True),
            (" 1 ", True),
            ("false", False),
            ("False", False),
            ("no", False),
            ("off", False),
            ("0", False),
            ("", False),
        ],
    )
    def test_accepted_spellings(self, value: object, expected: bool):
        assert parse_enforce_on_write(value) is expected

    def test_default_is_false(self):
        assert parse_enforce_on_write() is False

    def test_rejected_value_names_the_setting(self):
        with pytest.raises(ValueError, match="Invalid settings.enforce_on_write value 'maybe'"):
            parse_enforce_on_write("maybe")


# --- Non-string field names ---


class TestNonStringFieldNames:
    def test_yaml_reads_an_unquoted_on_key_as_a_boolean(self):
        assert parse_frontmatter("---\nschema:\n  on: string\n---\n")["schema"] == {True: "string"}

    def test_a_field_name_that_is_not_a_string_raises(self):
        with pytest.raises(ValueError, match="Schema field name True is not a string"):
            _field_name(True)

    def test_parse_picoschema_refuses_a_non_string_field_name(self):
        with pytest.raises(ValueError, match="not a string"):
            parse_picoschema(parse_frontmatter("---\nschema:\n  on: string\n---\n")["schema"])

    def test_a_nested_object_field_name_is_checked_too(self):
        schema = parse_frontmatter("---\nschema:\n  meta?(object):\n    on: string\n---\n")[
            "schema"
        ]
        with pytest.raises(ValueError, match="not a string"):
            parse_picoschema(schema)

    def test_settings_frontmatter_field_names_are_checked_too(self):
        frontmatter = parse_frontmatter(
            "---\ntype: schema\nentity: Pilot\nschema:\n  role: string\n"
            "settings:\n  frontmatter:\n    on: string\n---\n"
        )
        with pytest.raises(ValueError, match="not a string"):
            parse_schema_note(frontmatter)


# --- parse_sections (#547) ---


class TestParseSections:
    def test_absent_setting_requires_no_headings(self):
        assert parse_sections(None) == ()

    def test_an_empty_list_requires_no_headings(self):
        assert parse_sections([]) == ()

    def test_names_are_stripped_and_keep_authored_order(self):
        assert parse_sections([" Attendees ", "Decisions"]) == ("Attendees", "Decisions")

    def test_a_repeated_entry_collapses(self):
        assert parse_sections(["Decisions", "Attendees", " Decisions "]) == (
            "Decisions",
            "Attendees",
        )

    @pytest.mark.parametrize("value", ["Attendees", 5, {"a": 1}])
    def test_a_non_list_raises(self, value: object):
        with pytest.raises(ValueError, match="expected a list of heading names"):
            parse_sections(value)

    @pytest.mark.parametrize("value", [[""], ["   "], [None], [42], [["Decisions"]]])
    def test_a_blank_or_non_string_entry_raises(self, value: object):
        with pytest.raises(ValueError, match="expected a nonblank heading name"):
            parse_sections(value)
