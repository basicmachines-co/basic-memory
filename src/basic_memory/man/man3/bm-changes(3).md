---
title: bm-changes(3)
type: manpage
section: 3
name: bm-changes
summary: list a project's note changes (created, updated, moved, deleted) after a journal position, oldest first
generated: registry
tool: bm_changes
verified: 1.1.0 mcp
---

# bm-changes(3)

## NAME

**bm-changes** — list a project's note changes (created, updated, moved, deleted) after a journal position, oldest first

## SYNOPSIS

```
bm_changes(project, after=0, limit=200, output_format="text")
```

## DESCRIPTION

Reads a project's change journal. Every accepted change to a Markdown note takes
the next position: created, updated (new content or metadata), moved, or deleted.
Positions start at 1 and rise by exactly one per change, so they have no gaps.

A change made straight in storage (a local editor, WebDAV, a sync tool) appears
with source `storage` once the project index picks it up. Files that are not
Markdown notes, such as images and PDFs, are not recorded.

Each change names the signed-in person behind it, when there is one, as
`user_id`: a stable Basic Memory user id, the same one `bm_whoami` reports as
`user.id` and the same for every credential that person uses. It is null when
no signed-in person made the change: local writes, changes picked up from
storage, and system writes. `note.changed` events carry the same `user_id`.
In text output it appears as `user=<id>` at the end of the line.

The same person is also named by `author`: the display label their note
frontmatter carries as `updated_by`, such as `"Ada Lovelace"`. An API key's
label can be composite, such as `"Member via Key"`; it is shown as is, never
split. When a person wrote with no agent or connector origin, `actor_kind` is
`user` and `actor_name` repeats the label; an `agent` or `mcp_client` write
keeps its kind and name with `author` beside them. `author` is null for local
writes, storage changes, system writes, and rows recorded before the journal
kept it, and it is never derived from `user_id`. In text output it appears as
`author="Ada Lovelace"` after `source=`, before `user=`.

Use it to catch up after missed `note.changed` events. Each event carries its
`position`. When the next event's position is more than one higher, or the
event stream reports `truncated`, call bm_changes with `after` set to the last
position you handled, and continue from `next_after` while `has_more` is true.

## PARAMETERS

- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **after** (integer, optional, default: 0) — Return changes after this position. 0 reads from the start.
- **limit** (integer, optional, default: 200) — Most changes to return.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_changes(project="demo", after=41)
# → head: 43
#   next_after: 43
#   has_more: false
#   42 updated plans/launch-plan.md checksum=13e0d14c… source=api author="Ada Lovelace" user=5f0c2a9e-…
#   43 moved plans/done/launch-plan.md (from plans/launch-plan.md) checksum=13e0d14c… source=storage
```

## GOTCHAS

- A position past the journal's head is refused with the head to restart from.
  That happens when the project database was restored from an older backup;
  reload what you hold of the project.
- The journal records metadata, not content. Read a changed note with bm_read.

## SEE ALSO

- see_also [[bm-read(3)]]
- see_also [[bm-recent(3)]]
