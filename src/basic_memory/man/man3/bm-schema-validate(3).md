---
title: bm-schema-validate(3)
type: manpage
section: 3
name: bm-schema-validate
summary: check notes against their Picoschema schema
generated: registry
tool: bm_schema_validate
verified: 1.0.0 mcp
---

# bm-schema-validate(3)

## NAME

**bm-schema-validate** — check notes against their Picoschema schema

## SYNOPSIS

```
bm_schema_validate(project, note_type=None, identifier=None,
                   output_format="text")
```

## DESCRIPTION

Checks notes against their schema: one `note_type`, one note by `identifier`,
or, with neither, every note type that has a schema. Giving both is refused,
because a note's own type decides its schema. A schema is a note with `type: schema` whose `entity` field names the note
type it describes.

A schema field is satisfied by a frontmatter key or an observation category of
the same name. Frontmatter is checked first: `attendees: 4` in frontmatter
satisfies `attendees: integer`, and a `- [attendees]` observation is used only
when the key is absent. Enum checks apply to either. A field whose type is
another note type is satisfied by relations.

A schema note's `settings.frontmatter` rules also check the declared scalar and
array types against the values the note actually wrote, so `description: 123`
does not satisfy `description: string`. A bare `tags: a, b` string is
intentional shorthand and is read as the list it stands for. A mismatch is a
warning, or an error in `strict` mode. Empty values and cardinality are not
checked, except that a `tags` value that names no tags (`tags: []`, `tags: [""]`)
counts as a missing key.

A type with no schema, or no notes, is a `NOT_FOUND` error that says how to
create one.

`settings.validation` decides only how a finding is **reported**: a warning in `warn`
mode, an error in `strict` mode. A schema that should refuse writes sets
`settings.enforce_on_write: true` instead, which is off by default: the next create, edit
or overwrite that would leave a covered note with any finding is refused with a 400, and
the note keeps its last accepted revision and file bytes. A write that removes or
switches `type:`/`schema:` is still judged by the schema that governed the note before.
Fix every item in one write — add the missing frontmatter key, observation or required
heading (`settings.sections`) in the same edit. A schema whose `settings.frontmatter`
declares the key needs the key in the note's YAML frontmatter; an observation does not
satisfy it. This tool reports the same problems without blocking anything.

A locked note cannot be repaired until a person unlocks it in the Basic Memory web app.
That unlock must change nothing else and is not judged by the schema, agents cannot
unlock, and an unlock that also edits is refused — so the repair is a separate, later
write that satisfies the current schema.

A schema note that cannot be parsed at all (say `settings: {validation: off}`, which YAML
resolves to `False`, or a missing `schema:` dict) is skipped by write enforcement when it
never asked to enforce, so it cannot block writes of its type. One that sets
`settings.enforce_on_write: true` fails closed instead: its parse error comes back as a 400
on the next write, because a typo in an enforcing schema must not silently switch
enforcement off.

## PARAMETERS

- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **note_type** (string | null, optional, default: None) — The frontmatter `type:` to check.
- **identifier** (string | null, optional, default: None) — One note, instead of a whole note type.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_schema_validate(note_type="plan", project="demo")

# Schema Validation: plan

Notes: 1 | Valid: 1 | Warnings: 1 | Errors: 0

- **launch-plan** — valid
  - warning: Missing required field: owner (expected owner: in frontmatter or a [owner] observation)

bm_schema_validate(identifier="notes/Pilot One.md", project="demo")

# Schema Validation: Pilot

Notes: 1 | Valid: 0 | Warnings: 0 | Errors: 1

- **Pilot One** — INVALID
  - error: Missing required frontmatter key: owner

With settings.enforce_on_write: true, the next bm_edit to that note is refused with
INVALID_ARGUMENTS for the same missing key, and nothing is written.
```

## SEE ALSO

- see_also [[bm-schema-infer(3)]]
- see_also [[bm-schema-diff(3)]]
- see_also [[bm-write(3)]]
