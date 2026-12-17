---
name: memory-schema
description: "Manage Basic Memory schemas: find unschemaed notes, infer and edit schemas, validate notes, detect drift. Use when structured note types (Task, Person, Meeting) need consistency across the graph."
---

# Memory Schema

Manage structured note types using Basic Memory's Picoschema system. Schemas define what fields a note type should have, making notes uniform, queryable, and validatable.

## Project scope

If the project is unknown, discover it with `bm_project_list()`.
Pass a nonempty `project` on every note, folder, context and schema call, even
with one project or a qualified `memory://` URL. Use the chosen project's name,
`workspace/project`, or external ID; `<project>` below is a placeholder for it.
Recent activity also requires `project`. Search accepts `project` for one
project, `projects` for selected projects, or `all_projects=True` explicitly.
Discovery and bundled manuals need no project. Keep the same scope when following
returned paths, paginating, or recovering from a refusal.

## When to Use

- **New note type emerging** — you notice several notes share the same structure (meetings, people, decisions)
- **Validation check** — confirm existing notes conform to their schema
- **Schema drift** — detect fields that notes use but the schema doesn't define (or vice versa)
- **Schema evolution** — add/remove/change fields as requirements evolve
- **On demand** — user asks to create, check, or manage schemas

## Picoschema Syntax Reference

Schemas are defined in YAML frontmatter using Picoschema — a compact notation for describing note structure.

### Basic Types

```yaml
schema:
  name: string, person's full name
  age: integer, age in years
  score: number, floating-point rating
  active: boolean, whether currently active
```

Supported types: `string`, `integer`, `number`, `boolean`.

### Optional Fields

Append `?` to the field name:

```yaml
schema:
  title: string, required field
  subtitle?: string, optional field
```

### Enums

Use `(enum)` with a list of allowed values:

```yaml
schema:
  status(enum, current state): [active, blocked, done, abandoned]
```

Optional enum:

```yaml
schema:
  priority?(enum, task priority): [low, medium, high, critical]
```

### Arrays

Use `(array)` for list fields:

```yaml
schema:
  tags(array): string, categorization labels
  steps?(array): string, ordered steps to complete
```

### Relations

Reference other entity types directly:

```yaml
schema:
  parent_task?: Task, parent task if this is a subtask
  attendees?(array): Person, people who attended
```

Relations create edges in the knowledge graph, linking notes together.

### Validation Settings

```yaml
settings:
  validation: warn    # warn (report as warnings) or strict (report as errors)
```

`validation` sets the **report** severity only: `warn` files findings as warnings,
`strict` files the same findings as errors. Neither refuses a write. `error` is accepted
as a compatibility alias of `strict`.

### Enforcing on write

Add `settings.enforce_on_write: true` when the schema should refuse writes, not just
report on them:

```yaml
---
title: Pilot
type: schema
entity: Pilot
version: 1
schema:
  role: string
settings:
  validation: strict
  enforce_on_write: true
  frontmatter:
    description: string
    status(enum): [stable, draft]
---
```

With that in place, `bm_write` and `bm_edit` refuse a create, edit or overwrite that
would leave a `Pilot` note with any finding — a missing required field or an invalid
enum value — returning `INVALID_ARGUMENTS` with the schema's own messages.

Enforcement does not need `strict`: a `warn` schema with `enforce_on_write: true` refuses
exactly the same writes, and `bm_schema_validate` reports its findings as warnings
(`Valid: 1 | Warnings: 1`) rather than errors. This example uses `strict` so the report
below shows the same problem as an error.

**A note's own inline `schema:` is advisory** unless it sets `enforce_on_write: true`. If it
cannot be parsed it is skipped and the note is still judged by its `type:`'s schema note, so a
typo in an inline schema cannot switch enforcement off; an inline `enforce_on_write: true` —
or a non-boolean value — fails closed as a 400 instead.

**Existing notes are not touched.** Tightening a schema leaves notes as they are: they
still read and search normally. The rule applies to the **next** write:

1. The schema is tightened to require `owner`. The existing `Pilot` note keeps its
   revision and bytes, and `bm_schema_validate` reports it as INVALID.
2. An unrelated edit (fixing a typo in a paragraph) is **refused**, because the whole
   note would still lack `owner`.
3. One edit that fixes the typo **and** adds `owner: sam` succeeds. `owner` is declared
   under `settings.frontmatter`, so it must land in the note's YAML frontmatter — with
   `bm_edit` that is `metadata={"owner": "sam"}`. A `- [owner] sam` observation does not
   satisfy a `settings.frontmatter` rule.

**A locked note is unlocked first, then repaired.** A note a schema now refuses cannot be
fixed while it is locked: a person must unlock it in the Basic Memory web app, in a change
that alters nothing else. That unlock-only save is not judged by the schema, so it always
goes through, and it repairs nothing — the note is exactly as invalid as before and
`bm_schema_validate` still reports it. Agents cannot unlock, and an unlock that also edits
is refused, so the repair is always the **next** content edit. A required heading
(`settings.sections`) is enforced the same way, and is not a way out of the lock either.

A real call, and exactly what it prints:

```text
bm_schema_validate(identifier="notes/Pilot One.md", project="demo")

# Schema Validation: Pilot

Notes: 1 | Valid: 0 | Warnings: 0 | Errors: 1

- **Pilot One** — INVALID
  - error: Missing required frontmatter key: owner
```

Changing a schema leaves existing notes untouched. You can still read and search them.
When enforcement is enabled, the next edit or overwrite must leave the entire note valid
under the current schema, even if you only change an unrelated paragraph. If the schema
now requires status, add a valid status in the same edit. A rejected write leaves the
original note unchanged. Use bm_schema_validate to find notes that need attention.

Enforcement is off unless a schema opts in, and `validation: strict` on its own never
rejects a write. A schema note that cannot be parsed is skipped when it never asked to
enforce, so a stray `validation: off` (YAML `off` is `false`) cannot take writes of its
type down; but if it has `settings.enforce_on_write: true`, or its `enforce_on_write`
value is not a boolean, the parse error surfaces as a 400 on the next write, so a typo
cannot silently switch enforcement off. Only the note-content boundary is gated: files
indexed from disk, imports and `index-file` are not. A write that removes or switches
`type:`/`schema:` is still judged by the schema that governed the note before, so the way
out of an enforcing schema is to fix the note in that same write (or delete it) — and out
of a locked one, to have a person unlock it first.

### Required headings

```yaml
settings:
  validation: warn
  sections: [Attendees, Decisions, Action Items]
```

Each listed name must appear at least once as a Markdown heading anywhere in the note body:

- **Nesting and repetition count.** `### Decisions` under `## Planning` satisfies `Decisions`, and a heading the note repeats still needs naming only once.
- **Level and order are free.** Where the heading sits, and how deep, does not matter.
- **Fenced or indented code does not count.** A heading shown inside a ``` block, or indented four spaces as a code block, is an example, not structure.
- **Matching is exact and case-sensitive**, so `- decisions` does not satisfy `Decisions`.
- **Mode decides severity.** A missing heading is a warning in `warn` and an error in `strict`.
- **Repeats collapse**, and a `sections` key inside `schema:` is still an ordinary field declaration — only `settings.sections` requires headings.
- **Enforcement covers headings too.** With `enforce_on_write: true`, a missing required heading refuses the write exactly as a missing field does, so one write has to satisfy both. A locked note still has to be unlocked by a person before that write can land.

### Complete Example

```yaml
---
title: Meeting
type: schema
entity: Meeting
version: 1
schema:
  topic: string, what was discussed
  date: string, when it happened (YYYY-MM-DD)
  attendees?(array): Person, who attended
  decisions?(array): string, decisions made
  action_items?(array): string, follow-up tasks
  status?(enum, meeting state): [scheduled, completed, cancelled]
settings:
  validation: warn
---
```

## Discovering Unschemaed Notes

Look for clusters of notes that share structure but have no schema:

1. **Search by type**: `bm_search(note_types=["meeting"], project="<project>")` — if many notes share a `type` but no `schema/Meeting.md` exists, it's a candidate.

2. **Infer a schema**: Use `bm_schema_infer` to analyze existing notes and generate a suggested schema:
   ```python
   bm_schema_infer(note_type="Meeting", project="<project>")
   bm_schema_infer(note_type="Meeting", threshold=0.5, project="<project>")  # fields in 50%+ of notes
   ```
   The threshold (0.0–1.0) controls how common a field must be to be included. Default is usually fine; lower it to catch rarer fields.

3. **Review the suggestion** — the inferred schema shows field names, types, and frequency. Decide which fields to keep, make optional, or drop.

## Creating a Schema

Write the schema note to `schema/<EntityName>`:

```python
bm_write(
  title="Meeting",
  directory="schema",
  note_type="schema",
  metadata={
    "entity": "Meeting",
    "version": 1,
    "schema": {
      "topic": "string, what was discussed",
      "date": "string, when it happened",
      "attendees?(array)": "Person, who attended",
      "decisions?(array)": "string, decisions made"
    },
    "settings": {"validation": "warn"}
  },
  content="""# Meeting

Schema for meeting notes.

## Observations
- [convention] Meeting notes live in memory/meetings/ or as daily entries
- [convention] Always include date and topic
- [convention] Action items should become tasks when complex""",
  project="<project>",
)
```

### Key Principles

- **Schema notes live in `schema/`** — one note per entity type
- **`note_type="schema"`** marks it as a schema definition
- **`entity: Meeting`** in metadata names the type it applies to
- **`version: 1`** in metadata — increment when making breaking changes
- **`settings.validation: warn`** is recommended to start — it reports issues without blocking writes
- **`settings.enforce_on_write: true`** only when the schema must refuse a write — it gates the next create, edit or overwrite, not existing notes

## Validating Notes

Check how well existing notes conform to their schema:

```python
# Validate all notes of a type
bm_schema_validate(note_type="Meeting", project="<project>")

# Validate a single note
bm_schema_validate(identifier="meetings/2026-02-10-standup", project="<project>")
```

**Important:** `bm_schema_validate` checks for schema fields as **observation categories** in the note body — e.g., a `status` field expects `- [status] active` as an observation. Fields stored only in frontmatter metadata won't satisfy validation. To pass cleanly, include schema fields as both frontmatter values (for metadata search) and observations (for schema validation).

Validation reports **missing required fields** (as observation categories, or relations
for entity-reference fields), **invalid enum values**, and **missing required headings**
from `settings.sections`. Undeclared observation categories
and relations are listed as informational "unmatched" items. Frontmatter values are also
scalar- and array-type-checked against `settings.frontmatter`, so `description: 123` does
not satisfy `description: string`; empty values and cardinality are not checked, except
that a `tags` value naming no tags counts as a missing key.

### Handling Validation Results

- **`warn` mode**: Review warnings periodically. Fix notes that are clearly wrong; add optional fields to the schema for legitimate new patterns.
- **`strict` mode**: Use where conformance matters (e.g., automated pipelines consuming notes).

## Detecting Drift

Over time, notes evolve and schemas lag behind. Use `bm_schema_diff` to find divergence:

```python
bm_schema_diff(note_type="Meeting", project="<project>")
```

Diff reports:
- **Fields in notes but not in schema** — candidates for adding to the schema (as optional)
- **Schema fields rarely used** — consider making optional or removing
- **Cardinality changes** — a field that moved between single-value and array

## Schema Evolution

When note structure changes:

1. **Run diff** to see current state: `bm_schema_diff(note_type="Meeting", project="<project>")`
2. **Update the schema note** via `bm_edit` with the `metadata` parameter. Top-level
   keys are replaced whole, so pass the complete updated `schema` map along with the new
   `version`:
   ```python
   bm_edit(
     identifier="schema/Meeting",
     command="set_metadata",
     metadata={
       "version": 2,
       "schema": {
         "topic": "string, what was discussed",
         "date": "string, when it happened",
         "attendees?(array)": "Person, who attended",
         "decisions?(array)": "string, decisions made",
         "location?": "string, where it happened"
       }
     },
     project="<project>",
   )
   ```
3. **Re-validate** to confirm existing notes still pass: `bm_schema_validate(note_type="Meeting", project="<project>")`
4. **Fix outliers** — update notes that don't conform to the new schema

### Evolution Guidelines

- **Additive changes** (new optional fields) are safe — no version bump needed
- **Breaking changes** (new required fields, removed fields, type changes) should bump `version`
- **Prefer optional over required** — most fields should be optional to start
- **Don't over-constrain** — schemas should describe common structure, not enforce rigid templates
- **Schema as documentation** — even if validation is set to `warn`, the schema serves as living documentation for what notes of that type should contain

## Workflow Summary

```
1. Notice repeated note structure → infer schema (bm_schema_infer)
2. Review + create schema note   → write to schema/ (bm_write)
3. Validate existing notes       → check conformance (bm_schema_validate)
4. Fix outliers                  → edit non-conforming notes (bm_edit)
5. Periodically check drift      → detect divergence (bm_schema_diff)
6. Evolve schema as needed       → update schema note (bm_edit)
```
