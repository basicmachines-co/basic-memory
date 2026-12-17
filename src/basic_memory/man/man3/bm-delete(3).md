---
title: bm-delete(3)
type: manpage
section: 3
name: bm-delete
summary: delete a note or a directory
generated: registry
tool: bm_delete
verified: 0.24.1 mcp
---

# bm-delete(3)

## NAME

**bm-delete** — delete a note or a directory

## SYNOPSIS

```
bm_delete(project, identifier=None, path=None, recursive=False,
          expected_checksum=None, output_format="text")
```

## DESCRIPTION

Deletes a note (`identifier`) or a directory (`path`). A directory delete
removes every file under it and needs `recursive=true`; without it the error
says how many entries the directory holds. The project root cannot be deleted.

Pass `expected_checksum` (from bm_read) to delete a note only if it is still
the revision you read. A note that does not exist is an error. A delete cannot
be undone.

When the server sets `require_note_checksum`, deleting an existing note without
`expected_checksum`, and any directory delete, is refused with
`CHECKSUM_REQUIRED` (HTTP 428) and nothing is removed. Read the note with
`include_content=false`, reconcile, then retry with its checksum; delete a
directory's notes one at a time. A non-markdown file entity has no note
revision, so it deletes without a checksum.

## PARAMETERS

- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **identifier** (string | null, optional, default: None) — The note to delete: a path, permalink, memory:// URL or exact title.
- **path** (string | null, optional, default: None) — The directory to delete, with everything in it.
- **recursive** (boolean, optional, default: False) — Required true to delete a directory and everything under it.
- **expected_checksum** (string | null, optional, default: None) — Delete the note only while it is still this revision (from bm_read).
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_delete(path="old", project="demo")
# → error: INVALID_ARGUMENTS: 'old' is a directory with 1 entries at its top level.
#   Deleting it removes everything under it.
#   Try instead: bm_delete(path='old', recursive=true, project='<project external id>')

bm_delete(path="old", recursive=True, project="demo")
# → Deleted directory old (1 files)

bm_delete(identifier="plans/launch-plan.md", expected_checksum="stale", project="demo")
# → error: REVISION_CONFLICT: 'plans/launch-plan.md' changed since you read it
#   (current checksum 77a457af…). Nothing was deleted.
```

## SEE ALSO

- see_also [[bm-move(3)]]
- see_also [[bm-read(3)]]
- see_also [[bm-list(3)]]
