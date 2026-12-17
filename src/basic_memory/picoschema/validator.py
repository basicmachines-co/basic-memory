"""Schema validator for Basic Memory.

Validates a note's frontmatter, observations and relations against a resolved schema
definition. The mapping rules ground schema fields in the existing Basic Memory note format:

  Schema Declaration        -> Grounded In
  -----------------------------------------------
  field: string             -> frontmatter key field, else observation [field] value
  field?(array): string     -> a frontmatter list, else multiple [field] observations
  field?: EntityType        -> relation 'field [[Target]]'
  field?(array): EntityType -> multiple 'field' relations
  field?(enum): [values]    -> frontmatter or observation value where value is in set
  settings.frontmatter      -> that key's presence, declared type and enum membership
  settings.sections         -> a Markdown heading present in the note body

Frontmatter is checked first: when a note has the key, its observations of the same
name are not consulted.

settings.frontmatter rules also compare the raw YAML value against the declared
scalar or array-item type (#2202). Empty strings, empty lists and cardinality are
not checked, except that a `tags` value spelling no tags (`[]`, `[null]`, `[""]`,
`""`) counts as the key missing.

Enum membership compares the normalized (ISO 8601) text of a frontmatter value, so
an unquoted `slot: 2026-12-12T10:30:00Z` matches the quoted enum
"2026-12-12T10:30:00+00:00". A declared enum member written as an unquoted YAML
timestamp is normalized the same way by the parser, so both sides compare ISO 8601
text. A `tags` value is note-format shorthand in every spelling -- the bare
`tags: infra, hiring` string, a list whose items repeat it, and a tag written
`#infra` -- so it is read through parse_tags before membership is compared, and
`tags(enum): [infra, hiring]` compares tag names rather than the author's spelling.
A spelling that names no tags is a missing key, not an empty member list.
Both checks read the single frontmatter dict the caller
passes -- the authoritative accepted revision, pending file writes included.

Validation is soft by default (warn mode). Unmatched observations and relations
are informational, not errors -- schemas are a subset, not a straitjacket.
"""

from dataclasses import dataclass, field as dataclass_field
from datetime import date, datetime
from typing import Any, assert_never

from basic_memory.markdown.entity_parser import (
    normalize_frontmatter_metadata,
    normalize_frontmatter_value,
)
from basic_memory.markdown.sections import scan_sections
from basic_memory.picoschema.inference import ObservationData, RelationData, frontmatter_values
from basic_memory.picoschema.parser import SchemaDefinition, SchemaField, ValidationMode
from basic_memory.utils import parse_tags


# --- Result Data Model ---


@dataclass
class FieldResult:
    """Validation result for a single schema field."""

    field: SchemaField
    status: str  # "present" | "missing" | "enum_mismatch" | "type_mismatch"
    values: list[str] = dataclass_field(default_factory=list)  # Matched values
    message: str | None = None


@dataclass
class ValidationResult:
    """Complete validation result for a note against a schema."""

    note_identifier: str
    schema_entity: str
    passed: bool  # True if no errors (warnings are OK)
    field_results: list[FieldResult] = dataclass_field(default_factory=list)
    unmatched_observations: dict[str, int] = dataclass_field(default_factory=dict)  # cat -> count
    unmatched_relations: list[str] = dataclass_field(default_factory=list)  # types not in schema
    warnings: list[str] = dataclass_field(default_factory=list)
    errors: list[str] = dataclass_field(default_factory=list)

    @property
    def findings(self) -> list[str]:
        """Every problem this validation found, whatever its severity.

        Severity (settings.validation) decides which list a finding lands in; write
        enforcement decides whether any finding refuses a write. Callers that gate a
        write read this, never `passed`, so a warning in `warn` mode still refuses.
        """
        return [*self.errors, *self.warnings]


# --- Validation Logic ---


def validate_note(
    note_identifier: str,
    schema: SchemaDefinition,
    observations: list[ObservationData],
    relations: list[RelationData],
    frontmatter: dict[str, Any] | None = None,
    body: str | None = None,
) -> ValidationResult:
    """Validate a note against a schema definition.

    Args:
        note_identifier: The note's title, permalink, or file path for reporting.
        schema: The resolved SchemaDefinition to validate against.
        observations: List of ObservationData from the note's observations.
        relations: List of RelationData from the note's relations.
        frontmatter: The note's frontmatter dict. Its keys satisfy schema fields before
            observations do, and settings.frontmatter rules validate it.
        body: The note's frontmatter-stripped Markdown body, or None when the caller
            could not read it. settings.sections checks read its headings.

    Returns:
        A ValidationResult with per-field results, unmatched items, and warnings/errors.
    """
    result = ValidationResult(
        note_identifier=note_identifier,
        schema_entity=schema.entity,
        passed=True,
    )

    # Build lookup structures from the note's actual content
    obs_by_category = _group_observations(observations)
    rel_by_type = _group_relations(relations)
    # Trigger: an ordinary schema field is satisfied by a frontmatter key.
    # Why: the note's YAML may hold a date or datetime where the schema's enum quotes
    #   the same instant, so membership must compare the indexer's ISO 8601 text. A
    #   `tags` value is note-format shorthand in every spelling the indexer splits
    #   into tags, so membership compares its tags the same way.
    # Outcome: an unquoted `slot: 2026-12-12T10:30:00Z` matches the quoted enum and
    #   `tags: infra, hiring` matches `tags(enum): [infra, hiring]`; the raw dict is
    #   untouched, so declared-type checks keep the YAML type.
    values_by_key = _values_by_key(frontmatter) if frontmatter is not None else {}

    # Track which observation categories and relation types are matched by schema fields
    matched_categories: set[str] = set()
    matched_relation_types: set[str] = set()

    # --- Validate each schema field ---
    for schema_field in schema.fields:
        field_result = _validate_field(schema_field, values_by_key, obs_by_category, rel_by_type)
        result.field_results.append(field_result)

        # Track which categories/relation types this field consumed
        if schema_field.is_entity_ref:
            matched_relation_types.add(schema_field.name)
        else:
            matched_categories.add(schema_field.name)

        # --- Generate warnings or errors based on validation mode ---
        # Trigger: field declared in schema but not found in note
        # Why: required missing = warning (or error in strict); optional missing = silent
        # Outcome: only required missing fields produce diagnostics
        if field_result.status == "missing" and schema_field.required:
            msg = _missing_field_message(schema_field)
            _record_validation_issue(result, msg, schema.validation_mode)

        elif field_result.status == "enum_mismatch":
            msg = field_result.message or f"Field '{schema_field.name}' has invalid enum value"
            _record_validation_issue(result, msg, schema.validation_mode)

    # --- Validate frontmatter fields ---
    # Trigger: schema has frontmatter_fields and caller provided frontmatter dict
    # Why: settings.frontmatter rules validate metadata keys like tags, status
    # Outcome: frontmatter fields produce the same FieldResult/warning/error as content fields
    if frontmatter is not None and schema.frontmatter_fields:
        for fm_field in schema.frontmatter_fields:
            field_result = _validate_frontmatter_field(fm_field, frontmatter)
            result.field_results.append(field_result)

            if field_result.status == "missing" and fm_field.required:
                msg = f"Missing required frontmatter key: {fm_field.name}"
                _record_validation_issue(result, msg, schema.validation_mode)

            elif field_result.status == "enum_mismatch":
                msg = field_result.message or (
                    f"Frontmatter key '{fm_field.name}' has invalid enum value"
                )
                _record_validation_issue(result, msg, schema.validation_mode)

            elif field_result.status == "type_mismatch":
                msg = field_result.message or f"Frontmatter key '{fm_field.name}' has invalid type"
                _record_validation_issue(result, msg, schema.validation_mode)

    # --- Validate required headings ---
    # Trigger: the schema lists settings.sections and the caller supplied a note body
    # Why: presence is structural, so the scan runs once and only when it can say something
    # Outcome: each absent heading is a warning, or an error in strict mode; a None body
    #   means "no snapshot available", so heading checks are skipped rather than guessed
    if schema.sections and body is not None:
        for heading in _missing_sections(schema.sections, body):
            _record_validation_issue(result, f"Missing heading: {heading}", schema.validation_mode)

    # --- Collect unmatched observations ---
    for category, values in obs_by_category.items():
        if category not in matched_categories:
            result.unmatched_observations[category] = len(values)

    # --- Collect unmatched relations ---
    for rel_type in rel_by_type:
        if rel_type not in matched_relation_types:
            result.unmatched_relations.append(rel_type)

    return result


# --- Field Validation ---


def _validate_field(
    schema_field: SchemaField,
    values_by_key: dict[str, list[str]],
    obs_by_category: dict[str, list[str]],
    rel_by_type: dict[str, list[str]],
) -> FieldResult:
    """Validate a single schema field against the note's data.

    Entity ref fields map to relations; all other fields map to a frontmatter key
    or, when the note has no such key, to observations.
    """
    # --- Entity reference fields map to relations ---
    if schema_field.is_entity_ref:
        return _validate_entity_ref_field(schema_field, rel_by_type)

    # Trigger: the note has the field as a frontmatter key.
    # Why: scalar facts (counts, dates, owners) live in frontmatter, where
    #      bm_write(metadata=...) and set_metadata put them (#1973).
    # Outcome: the key's values are checked; same-named observations are not.
    values = values_by_key.get(schema_field.name) or obs_by_category.get(schema_field.name, [])

    # --- Enum fields require value membership check ---
    if schema_field.is_enum:
        return _validate_enum_field(schema_field, values)

    return _validate_value_field(schema_field, values)


def _validate_value_field(
    schema_field: SchemaField,
    values: list[str],
) -> FieldResult:
    """Validate a scalar or array field from its frontmatter or observation values."""
    if not values:
        return FieldResult(
            field=schema_field,
            status="missing",
            message=_missing_field_message(schema_field),
        )

    return FieldResult(
        field=schema_field,
        status="present",
        values=values,
    )


def _validate_entity_ref_field(
    schema_field: SchemaField,
    rel_by_type: dict[str, list[str]],
) -> FieldResult:
    """Validate a field that maps to relations (entity references)."""
    targets = rel_by_type.get(schema_field.name, [])

    if not targets:
        return FieldResult(
            field=schema_field,
            status="missing",
            message=f"Missing relation: {schema_field.name} (no '{schema_field.name} [[...]]' "
            f"relation found)",
        )

    return FieldResult(
        field=schema_field,
        status="present",
        values=targets,
    )


def _validate_enum_field(
    schema_field: SchemaField,
    values: list[str],
) -> FieldResult:
    """Validate an enum field -- value must be in the allowed set."""
    if not values:
        return FieldResult(
            field=schema_field,
            status="missing",
            message=_missing_field_message(schema_field),
        )

    # Check each value against the allowed enum values
    invalid_values = [v for v in values if v not in schema_field.enum_values]
    if invalid_values:
        allowed = ", ".join(schema_field.enum_values)
        invalid = ", ".join(invalid_values)
        return FieldResult(
            field=schema_field,
            status="enum_mismatch",
            values=values,
            message=f"Field '{schema_field.name}' has invalid value(s): {invalid} "
            f"(allowed: {allowed})",
        )

    return FieldResult(
        field=schema_field,
        status="present",
        values=values,
    )


# --- Declared Frontmatter Types ---


# Trigger: a schema declares `tags(array): string`.
# Why: a bare `tags: a,b` string is intentional note-format shorthand; parse_tags
#   splits it into tags for index/search metadata, so it is not a scalar-for-array
#   mistake. Other keys keep the strict array contract.
# Outcome: the shorthand is expanded to items before the item type check.
TAG_SHORTHAND_FIELDS = frozenset({"tags"})


def _matches_declared_type(value: Any, declared_type: str) -> bool:
    """Whether a raw YAML value satisfies a declared Picoschema scalar type.

    Only the declared scalar types are enforced. `any`, enum and entity-reference
    types keep their presence-only contract here.
    """
    match declared_type:
        case "string":
            # YAML resolves an unquoted ISO date to date/datetime, and the indexer
            # normalizes those back to the same ISO string, so they are a string.
            return isinstance(value, (str, date, datetime))
        case "integer":
            # bool is an int subclass in Python but not an integer in YAML.
            return isinstance(value, int) and not isinstance(value, bool)
        case "number":
            return isinstance(value, (int, float)) and not isinstance(value, bool)
        case "boolean":
            return isinstance(value, bool)
        case _:
            return True


def _yaml_type_name(value: Any) -> str:
    """Name a raw YAML value's type the way the schema declares types."""
    match value:
        case bool():
            return "boolean"
        case int():
            return "integer"
        case float():
            return "number"
        case str():
            return "string"
        case list():
            return "array"
        case dict():
            return "object"
        case datetime():
            return "datetime"
        case date():
            return "date"
        case _:  # pragma: no cover - YAML only produces the types above
            return type(value).__name__


def _tag_values(value: Any) -> list[str]:
    """The tags a frontmatter `tags` value spells, as the indexer reads them.

    parse_tags flattens a comma-separated string, a list whose items repeat that
    shorthand, and strips a leading `#`, so every spelling of the same tags compares
    equal to the declared tag names.
    """
    return list(parse_tags(value))


# --- Frontmatter Field Validation ---


def _missing_frontmatter_key(schema_field: SchemaField) -> FieldResult:
    """The result for a frontmatter key the note does not carry.

    Callers report a required missing key as a warning, or an error in strict mode.
    """
    return FieldResult(
        field=schema_field,
        status="missing",
        message=f"Missing frontmatter key: {schema_field.name}",
    )


def _validate_frontmatter_field(
    schema_field: SchemaField,
    frontmatter: dict[str, Any],
) -> FieldResult:
    """Validate a single frontmatter key against a schema field declaration.

    Checks presence, declared scalar/array types (including array item types) and,
    for enum fields, value membership. Array fields collect all list items as
    string values.
    """
    value = frontmatter.get(schema_field.name)

    if value is None:
        return _missing_frontmatter_key(schema_field)

    # --- Enum validation ---
    # Trigger: the schema declares `slot?(enum): ["2026-12-12T10:30:00+00:00"]`.
    # Why: YAML parses an unquoted ISO timestamp into a datetime, and str() spells it
    #   with a space instead of the enum's ISO 8601 `T` (#2290 review). A `tags` enum
    #   declares tag names, so a list or shorthand spelling is read through parse_tags
    #   like the indexer reads it.
    # Outcome: membership compares the normalized ISO text, or the tag names, against
    #   the declared members; other keys still report one value per key.
    if schema_field.is_enum:
        values = (
            _tag_values(value)
            if schema_field.name in TAG_SHORTHAND_FIELDS and isinstance(value, (str, list))
            else [str(normalize_frontmatter_value(value))]
        )
        # Trigger: `tags: []`, `[null]`, `[""]` or `"  "` spell no tags at all.
        # Why: parse_tags drops them, so an empty list would compare equal to no
        #   members and pass; a key that spells no tags is missing, not a member.
        # Outcome: a required tags enum warns, or errors in strict mode, like an
        #   absent key; every other enum keeps its mismatch diagnostic.
        if not values:
            return _missing_frontmatter_key(schema_field)
        invalid = [v for v in values if v not in schema_field.enum_values]
        if invalid:
            allowed = ", ".join(schema_field.enum_values)
            return FieldResult(
                field=schema_field,
                status="enum_mismatch",
                values=values,
                message=f"Frontmatter key '{schema_field.name}' has invalid value(s): "
                f"{', '.join(invalid)} (allowed: {allowed})",
            )
        return FieldResult(
            field=schema_field,
            status="present",
            values=values,
        )

    # --- Array values ---
    # Trigger: the schema declares `key(array)`.
    # Why: a declared list must hold items of the declared type, but the tags
    #   shorthand normalizes a comma-separated string into those items first.
    # Outcome: shape and item types are checked before anything is reported present.
    if schema_field.is_array:
        items = _array_items(schema_field, value)
        if items is None:
            return FieldResult(
                field=schema_field,
                status="type_mismatch",
                values=[str(value)],
                message=f"Frontmatter key '{schema_field.name}' has invalid type: "
                f"{_yaml_type_name(value)} (expected array of {schema_field.type})",
            )

        invalid = [v for v in items if not _matches_declared_type(v, schema_field.type)]
        if invalid:
            found = ", ".join(str(v) for v in invalid)
            return FieldResult(
                field=schema_field,
                status="type_mismatch",
                values=[str(v) for v in items],
                message=f"Frontmatter key '{schema_field.name}' has invalid array item "
                f"type(s): {found} (expected {schema_field.type})",
            )

        return FieldResult(
            field=schema_field,
            status="present",
            values=[str(v) for v in items],
        )

    # --- Scalar values ---
    if not _matches_declared_type(value, schema_field.type):
        return FieldResult(
            field=schema_field,
            status="type_mismatch",
            values=[str(value)],
            message=f"Frontmatter key '{schema_field.name}' has invalid type: "
            f"{_yaml_type_name(value)} (expected {schema_field.type})",
        )

    return FieldResult(
        field=schema_field,
        status="present",
        values=[str(value)],
    )


def _array_items(schema_field: SchemaField, value: Any) -> list[Any] | None:
    """The items an array frontmatter key carries, or None when it is not a list.

    `tags` accepts a bare string as intentional shorthand, matching how parse_tags
    and the indexer already read tag frontmatter.
    """
    if isinstance(value, list):
        return value
    if schema_field.name in TAG_SHORTHAND_FIELDS and isinstance(value, str):
        return list(parse_tags(value))
    return None


# --- Helper Functions ---


def _record_validation_issue(
    result: ValidationResult,
    message: str,
    validation_mode: ValidationMode,
) -> None:
    """Record a validation finding according to the schema's validated mode."""
    match validation_mode:
        case "warn":
            result.warnings.append(message)
        case "strict":
            result.errors.append(message)
            result.passed = False
        case unreachable:
            assert_never(unreachable)


def _missing_sections(required: tuple[str, ...], body: str) -> list[str]:
    """The required headings the note body does not carry, in authored order.

    One scan decides every name, so a heading repeated in the body satisfies its
    requirement once. Matching is exact and case-sensitive against the scanned heading
    text -- the rule section selectors follow -- and fenced or indented code never scans as
    a heading, so an unrendered example does not satisfy the requirement. The body keeps
    the indentation that makes an indented block code.
    """
    present = {section.heading for section in scan_sections(body)}
    return [heading for heading in required if heading not in present]


def _values_by_key(frontmatter: dict[str, Any]) -> dict[str, list[str]]:
    """Each frontmatter key's comparable values, with the tags shorthand split.

    Membership compares normalized text, one value per YAML item. A `tags` value is
    note-format shorthand in every spelling the indexer reads, so it is split here
    too; other keys keep one value per item.
    """
    normalized = normalize_frontmatter_metadata(frontmatter)
    values = frontmatter_values(normalized)
    # Trigger: a content field validates against a `tags` frontmatter key.
    # Why: `tags: "#infra, hiring"`, `tags: ["#infra", "hiring"]` and
    #   `tags: ["infra, hiring"]` all name the same tags the indexer stores, so enum
    #   membership must compare tag names, not the spelling.
    # Outcome: tags give one value per tag; other keys keep one value per YAML item.
    for name in TAG_SHORTHAND_FIELDS:
        tags = normalized.get(name)
        if isinstance(tags, (str, list)):
            values[name] = _tag_values(tags)
    return values


def _group_observations(observations: list[ObservationData]) -> dict[str, list[str]]:
    """Group observations by category."""
    result: dict[str, list[str]] = {}
    for obs in observations:
        result.setdefault(obs.category, []).append(obs.content)
    return result


def _group_relations(relations: list[RelationData]) -> dict[str, list[str]]:
    """Group relations by relation type."""
    result: dict[str, list[str]] = {}
    for rel in relations:
        result.setdefault(rel.relation_type, []).append(rel.target_name)
    return result


def _missing_field_message(schema_field: SchemaField) -> str:
    """Generate a human-readable message for a missing field."""
    kind = "required" if schema_field.required else "optional"

    if schema_field.is_entity_ref:
        return (
            f"Missing {kind} field: {schema_field.name} "
            f"(no '{schema_field.name} [[...]]' relation found)"
        )

    return (
        f"Missing {kind} field: {schema_field.name} "
        f"(expected {schema_field.name}: in frontmatter or a [{schema_field.name}] observation)"
    )
