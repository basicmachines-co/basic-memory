---
title: bm-move(3)
type: manpage
section: 3
name: bm-move
summary: move or rename a note or a directory, within a project or into another
generated: registry
tool: bm_move
verified: 0.24.1 mcp
---

# bm-move(3)

## NAME

**bm-move** — move or rename a note or a directory, within a project or into another

## SYNOPSIS

```
bm_move(destination, project, identifier=None, path=None,
        expected_checksum=None, destination_project=None,
        output_format="text")
```

## DESCRIPTION

Moves a note (`identifier`) or a directory (`path`). Both are paths inside
`project`, so a leading folder is always a folder even when it matches a project
name. `destination` is the new path inside that same project; ending it with `/`
moves into that folder under the current name (`archive/`), and `/` is the
project root.

A note keeps its file extension (`.markdown` may become `.md`). A folder that
differs from an existing one only in case or Unicode form lands in the existing
folder, and the result names it.

A directory move covers the files the index knows. A file that was just added
outside Basic Memory and is not indexed yet stays where it is, and the call fails
with `PARTIAL_FAILURE`, naming it. Move the directory again once it is indexed.

Pass `expected_checksum` (from bm_read) to move a note only if it is still the
revision you read.

When the server sets `require_note_checksum`, a note move without
`expected_checksum` and any directory move are refused with `CHECKSUM_REQUIRED`
(HTTP 428), and nothing moves. A directory carries no single pin, so move its
notes one at a time, each with the checksum you read. A cross-project move is
checked against the source project's policy before the copy is written.

`destination_project` moves into another project; `destination` is then a path
in that project. The note is written there and then deleted here, so it is a
new note: it gets a new id, a permalink for its new path, and its own version
history. Its old permalink and `memory://` URL do not follow it, and links in
either project are not rewritten. The original is deleted only after the copy is
written, and only if it is still the revision that was copied; if that delete
is refused, the copy is removed again and nothing has moved. A note already at
the destination is never replaced, and a locked note is refused. A directory
moves note by note; files that are not notes stay, and the result lists
whatever did not move.

A `destination` that starts with another project's name is a folder of that
name inside `project`; pass `destination_project` to move into that other
project itself.

## PARAMETERS

- **destination** (string, required) — New path inside `project`, e.g. 'archive/plan.md'. A leading folder is always a folder, even one named like a project. A trailing '/' ('archive/') moves the note or directory into that folder under its current name. To move into another project, pass `destination_project`.
- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **identifier** (string | null, optional, default: None) — The note to move: a path, permalink, memory:// URL or exact title.
- **path** (string | null, optional, default: None) — The directory to move, a path inside `project`, e.g. 'drafts/2025'.
- **expected_checksum** (string | null, optional, default: None) — Move the note only while it is still this revision (from bm_read).
- **destination_project** (string | null, optional, default: None) — Move into this project instead: a project name, 'workspace/project', or project external id. `destination` is then a path in that project.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_move(identifier="plans/release-checklist.md", destination="archive/", project="demo")
# → Moved plans/Release Checklist.md to archive/Release Checklist.md

bm_move(path="drafts", destination="archive/", project="demo")
# → Moved directory drafts to archive/drafts (2 files)

bm_move(path="archive/drafts", destination="old", project="demo")
# → Moved directory archive/drafts to old (2 files)

bm_move(identifier="plans/launch.md", destination="inbox/", project="demo",
        destination_project="research")
# → Moved plans/launch.md (project demo) to inbox/launch.md (project research)
```

## GOTCHAS

- A destination with no file extension is refused for a note; end it with `/`
  to move into a folder.
- A directory move is file by file. If some files fail, the error lists which
  moved and which did not; bm_list the destination before retrying.

## SEE ALSO

- see_also [[bm-delete(3)]]
- see_also [[bm-write(3)]]
- see_also [[bm-list(3)]]
