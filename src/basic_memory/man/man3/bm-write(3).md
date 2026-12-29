---
title: bm-write(3)
type: manpage
section: 3
name: bm-write
summary: create or replace a note
generated: registry
tool: bm_write
verified: 0.24.1 mcp
---

# bm-write(3)

## NAME

**bm-write** — create or replace a note

## SYNOPSIS

```
bm_write(content, project, identifier=None, title=None, directory=None,
         note_type=None, tags=None, metadata=None, overwrite=None,
         expected_checksum=None, replace_frontmatter=False,
         output_format="text")
```

## DESCRIPTION

Writes a whole note. Give the file path as `identifier` (`notes/plan.md`), or a
`title` plus a `directory`. With a path the file lands exactly there.

When you supply `project`, give the path within that project. Do not prepend the
project name or ID: a leading folder is always a folder, even when it matches a
project, so `project="main"` with `main/notes/x.md` creates a nested folder
`main` (and a doubled permalink) rather than `notes/x.md`. Drop the redundant
prefix, especially in writes.

The title comes from the content's frontmatter `title:`, then the `title`
argument, then the file name. A `# Heading` in the content does not set it. On
overwrite, a note that already has a title keeps it instead of taking the file name.

Without overwrite, an exact match returns `unchanged` and the existing checksum.
Different Markdown at the same path raises `ALREADY_EXISTS` unless
`overwrite=true`. Pass `expected_checksum` (from bm_read) to replace a note only
if it is still the revision you read. To change part of a note, use bm_edit.

When the server sets `require_note_checksum`, replacing an existing note without
`expected_checksum` is refused with `CHECKSUM_REQUIRED` (HTTP 428) and nothing is
written; creating a new note never needs a checksum. Read the note with
`include_content=false`, reconcile the change, then retry with its checksum.

Overwriting replaces the body and merges the frontmatter. A key the note already
has, `title` and `type` included, is kept unless the new content's frontmatter,
`title`, `tags`, `note_type` or `metadata` sets it. To write the whole document, pass `replace_frontmatter=true`
with the overwrite: the frontmatter is then exactly what the content, `tags`,
`note_type` and `metadata` supply, and keys left out are removed. `title`, `type`
and `permalink` are always written, and the note keeps its permalink. To remove
one key from a note, edit its frontmatter with bm_edit.

Content may hold frontmatter, observations (`- [category] fact #tag`) and
relations (`- relation_type [[Other Note]]`). Observations and relations are
indexed after the write, so they show up in bm_context and bm_search moments
later.

The result reports the accepted note's path and checksum. Read its indexed
observations and relations with bm_context.

## PARAMETERS

- **content** (string, required) — The note's Markdown; it may start with frontmatter. On overwrite, frontmatter keys the note already has are kept unless this content sets them or `replace_frontmatter` is true.
- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **identifier** (string | null, optional, default: None) — File path for the note inside `project`, e.g. 'notes/plan.md'; '.md' is added when missing. A leading folder is always a folder, even one named like the project. Use instead of title + directory.
- **title** (string | null, optional, default: None) — Note title. With `directory`, it also names the file. With `identifier`, it is used when the content has no frontmatter title. Default: the file name for a new note; an overwrite keeps the title the note has.
- **directory** (string | null, optional, default: None) — Folder for a note addressed by title, e.g. 'meetings'; '/' is the root.
- **note_type** (string | null, optional, default: None) — Frontmatter `type:`. A `type:` in the content wins. Default: 'note' for a new note; an overwrite keeps the type the note has.
- **tags** (array | string | null, optional, default: None) — Tags, as a list or 'a,b,c'.
- **metadata** (object | null, optional, default: None) — Extra frontmatter fields, merged into the note's frontmatter.
- **overwrite** (boolean | null, optional, default: None) — Replace the body of a note that already exists, keeping frontmatter keys the new content does not set. Default: the write_note_overwrite_default setting (false unless changed).
- **expected_checksum** (string | null, optional, default: None) — Replace the note only while it is still this revision (the checksum from bm_read). Implies overwrite=true.
- **replace_frontmatter** (boolean, optional, default: False) — On overwrite, write exactly the frontmatter that `content`, `tags`, `note_type` and `metadata` supply, dropping keys the note already has. Title, type and permalink are always written. Default false: merge.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_write(identifier="plans/launch-plan.md", note_type="plan", tags=["release"],
         content="# Launch Plan\n\n- [goal] ship the 1.0 tools #release\n"
                 "- depends_on [[Release Checklist]]\n",
         project="demo")
# → Created plans/launch-plan.md
#   title: launch-plan
#   permalink: demo/plans/launch-plan
#   checksum: 13e0d14c…

bm_write(title="Release Checklist", directory="plans",
         content="# Release Checklist\n\n- [step] tag the release\n", project="demo")
# → Created plans/Release Checklist.md

bm_write(identifier="plans/launch-plan.md", content="# again", project="demo")
# → error: ALREADY_EXISTS: A note already exists at 'plans/launch-plan.md'. Nothing was written.
#   Try instead: bm_read(identifier='plans/launch-plan.md', project='demo') to check
#   what was saved before editing or replacing it with expected_checksum
```

## GOTCHAS

- A note written by path is titled after the file (`launch-plan`) unless the
  content's frontmatter or the `title` argument says otherwise.
- With `title` plus `directory` the file name keeps the title's spelling
  (`Release Checklist.md`); its permalink is the slug (`release-checklist`).
- A folder name the model would rewrite (unsupported characters) is refused
  rather than silently changed.
- `replace_frontmatter` does not imply `overwrite`. Without it, a differing note
  is still an `ALREADY_EXISTS` error; on a new note the flag changes nothing.

## SEE ALSO

- see_also [[bm-edit(3)]]
- see_also [[bm-read(3)]]
- see_also [[bm-move(3)]]
- see_also [[bm-delete(3)]]
