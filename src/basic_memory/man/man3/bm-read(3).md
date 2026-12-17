---
title: bm-read(3)
type: manpage
section: 3
name: bm-read
summary: read a note or file by path, permalink, memory:// URL or title
generated: registry
tool: bm_read
verified: 0.24.1 mcp
---

# bm-read(3)

## NAME

**bm-read** — read a note or file by path, permalink, memory:// URL or title

## SYNOPSIS

```
bm_read(identifier, project, section=None, start_line=None, end_line=None,
        max_tokens=None, include_frontmatter=True, include_content=True,
        checklists_only=False, output_format="text", source_path=None)
```

Cloud additionally supports the following hosted signature. These options are not
available on the local core tool:

```
bm_read(identifier, section=None, start_line=None, end_line=None,
        max_tokens=None, include_frontmatter=True, include_content=True,
        review_mode="structured", view="markdown", version=None,
        versions=False, cursor=None, output_format="text", project=None)
```

## DESCRIPTION

Returns one note's Markdown, frontmatter included. The identifier can be a file
path (`notes/plan.md`), a permalink, a `memory://` URL, an exact title, or an
external id. When you supply `project`, give the path within that project; do
not prepend the project name or ID. A leading folder is always a folder, even
when it matches a project: with `project="main"`, `docs/note.md` is the folder
`docs`, while `main/docs/note.md` is a nested folder named `main`.

Read part of a long note with `section` (a heading), `start_line`/`end_line`,
or `max_tokens`. Line numbers count the whole file, frontmatter included, so
they match `cat -n`. A partial read says which lines it returned and where to
continue.

A heading can also ride in the identifier: `plans/launch-plan.md#Decisions` reads
that section, as does `memory://main/plans/launch-plan.md#Budget%20Discussion`
with its percent-encoded fragment. The heading rules are `section`'s: child
subsections come along, and `Decisions[1]` picks the second one. A note genuinely
named with a `#` (`C# Notes`) is read whole instead, whichever spelling you use —
its title, its path `notes/C# Notes.md` or its `memory://notes/C# Notes.md` URL —
so name the section with `section` when that is what you meant.

`include_content=false` returns only the title, paths, checksum and
`updated_at`. The checksum is the `expected_checksum` that bm_write, bm_edit,
bm_move and bm_delete take to guard a change.

`checklists_only=true` reads the note's Markdown checklists — also known as task
lists — instead of its text: every `- [ ]` / `- [x]` item in authored order, with
its heading path, nesting depth, 1-based document line and original marker. The
result carries the title, paths, checksum, `total`, `completed` and
`checklist_items`, and no note body; the counts cover the whole note, or the
whole of the `section` named, and never a partial one. Only `x`/`X` count as
completed, and an extended marker such as `[-]`, `[/]` or `[>]` comes back
uninterpreted. A *checklist item* is not a *task note*: a task note is a
structured note (`type: Task`, with its own `status` and `steps`) read like any
other note, while a checklist is Markdown that a note of any type may contain.
Basic Memory stores no checklist state, so items are read from the note's own
bytes on request.

A text file that is not a note (`.txt`, `.json`, ...) takes `start_line` and
`end_line` too, with the same coordinates and continuation (its header gives only
the range, as there is no frontmatter); `section` and `max_tokens` apply to
Markdown notes only. Images come back as images and other
binary files as documents, always whole. A missing note is a `NOT_FOUND` error;
find notes with bm_search.

The shell counterpart is cat(1).

## PARAMETERS

- **identifier** (string, required) — The note or file: a file path ('notes/plan.md'), permalink, memory:// URL, exact title, or external id.
- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **section** (string | null, optional, default: None) — A heading to read: "Decisions", "Auth/Decisions" for a heading under "Auth", or "Decisions[1]" for the second "Decisions" heading.
- **start_line** (integer | null, optional, default: None) — First line of the range, counting the whole file, frontmatter included. Default: the first line.
- **end_line** (integer | null, optional, default: None) — Last line of the range, inclusive, in the same count as start_line. Default: the last line of the file.
- **max_tokens** (integer | null, optional, default: None) — Approximate token budget. Longer content is cut at a section or paragraph boundary, and the result says which line to continue from.
- **include_frontmatter** (boolean, optional, default: True) — Include the YAML frontmatter in a whole-note read.
- **include_content** (boolean, optional, default: True) — False returns only title, paths, checksum and updated_at.
- **checklists_only** (boolean, optional, default: False) — Read the note's Markdown checklists (task lists) on demand: every checklist item with its heading path, nesting depth and 1-based line number. Default False, so a normal read is unchanged.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.
- **source_path** (string | null, optional, default: None) — Project-relative path of the note containing this wiki link. Prefer matches near that note.

## CLOUD PARAMETERS

Cloud's `bm_read` adds these parameters to the core parameters above:

- **review_mode** ("structured" | "raw", optional, default: "structured") — Return prose with open review comments and suggestions as threads, or the stored bytes including review markup with "raw".
- **view** ("markdown" | "text", optional, default: "markdown") — "text" renders `::bm-*` components as Markdown and runs their live queries. Edit from the Markdown view.
- **version** (string | null, optional, default: None) — Read a stored note version, using a `version_id` from `versions=True`.
- **versions** (boolean, optional, default: False) — List stored note versions, newest first, instead of reading the note.
- **cursor** (string | null, optional, default: None) — With `versions=True`, continue from the previous page's `next_cursor`.

A versions listing cannot be combined with a version, slices, `view="text"`,
or `include_content=False`. A cursor requires `versions=True`. Stored versions
and the text view must be read whole. The text view requires
`review_mode="structured"` and cannot read a stored version because live queries
show current data. Stored versions are available for Markdown notes only.

## EXAMPLES

```
bm_read(identifier="plans/launch-plan.md", project="demo")
# → ---
#   title: launch-plan
#   type: plan
#   permalink: demo/plans/launch-plan
#   ...
#   # Launch Plan
#   ...

bm_read(identifier="plans/launch-plan.md", section="Decisions", project="demo")
# → Lines 15-18 of 21 (document, including frontmatter); next: start_line=19, end_line=21
#   15: ## Decisions
#   16:
#   17: - [decision] one PR per tool group
#   18:

bm_read(identifier="plans/launch-plan.md#Decisions", project="demo")
# → Lines 15-18 of 21 (document, including frontmatter); next: start_line=19, end_line=21
#   15: ## Decisions
#   16:
#   17: - [decision] one PR per tool group
#   18:

bm_read(identifier="Project Plan#Architecture", project="work")
# → what identifier="Project Plan", section="Architecture" returns: the heading's
#   own content, its child subsections, and the next peer heading excluded

bm_read(identifier="plans/launch-plan.md", include_content=False,
        output_format="json", project="demo")
# → {"title": "launch-plan", "permalink": "demo/plans/launch-plan",
#    "file_path": "plans/launch-plan.md", "checksum": "13e0d14c…",
#    "updated_at": "2026-10-23T14:47:04.550062-05:00"}

bm_read(identifier="plans/launch-plan.md", start_line=1, end_line=4, project="demo")
# → Lines 1-4 of 21 (document, including frontmatter); next: start_line=5, end_line=8
#   1: ---
#   2: title: launch-plan
#   ...

bm_read(identifier="plans/release-checklist.md", checklists_only=True,
        output_format="json", project="demo")
# → {"title": "Release Checklist", "permalink": "demo/plans/release-checklist",
#    "file_path": "plans/Release Checklist.md", "checksum": "aa0a12e4…",
#    "section": null, "total": 3, "completed": 1,
#    "checklist_items": [
#      {"line": 11, "depth": 1, "checked": false, "marker": " ",
#       "text": "write the migration", "headings": ["Release Checklist", "Steps"]},
#      {"line": 12, "depth": 2, "checked": true, "marker": "x",
#       "text": "run it on staging", "headings": ["Release Checklist", "Steps"]},
#      {"line": 13, "depth": 1, "checked": false, "marker": "-",
#       "text": "announce later", "headings": ["Release Checklist", "Steps"]}]}

bm_read(identifier="plans/missing.md", project="demo")
# → error: NOT_FOUND: No note matches 'plans/missing.md' in project 'demo'.
#   Try instead: bm_search(query='plans/missing.md', project='<project external id>')
```

## GOTCHAS

- `project` is required even with one configured project or a server project
  constraint. A supplied project settles the call: the identifier is a path
  inside it, and a leading folder is a folder, even one named like a project.
- A server started with `bm mcp --project` uses that project even when a call
  names another one. Started with `--strict-project`, it refuses the mismatch
  instead, before reading anything: pass the pinned name or its external id
  (`bm_project_list(output_format='json')` shows both). To read another
  project, start the server pinned to it, or without `--project`.
- A section read returns numbered lines, like `start_line`/`end_line`; a whole
  note comes back without line numbers.
- The token budget is approximate. The first nonblank line is returned whole
  even when it exceeds the budget, so a read does not return only leading blank
  lines. Follow the returned line coordinates to continue.
- `checklists_only=true` refuses `include_content=false`, `start_line`/
  `end_line` and `max_tokens`, because a line range or a token cut would report
  a partial count as a whole one. Scope a checklist read with `section`: the
  counts then cover that section only, and each item's `headings` name the
  headings inside it.
- A `#` in a note's own name wins over `Note#Heading` in every spelling, so a
  note named `C# Notes` cannot be reached with a heading after it: read it whole,
  then read the section from it with `section`.
- A checklist marker is never guessed at: only `x`/`X` count as completed, and
  `[-]`, `[/]`, `[>]`, `[?]` and the rest are preserved as authored. Fenced and
  indented code, frontmatter and prose yield no items, and `- [decision] …` is
  an observation rather than a checklist item. `include_frontmatter` has no
  effect on a checklist read, since no body comes back.

## SEE ALSO

- see_also [[cat(1)]]
- see_also [[head(1)]]
- see_also [[bm-search(3)]]
- see_also [[bm-edit(3)]]
- see_also [[bm-context(3)]]
