---
title: bm-context(3)
type: manpage
section: 3
name: bm-context
summary: follow the knowledge graph from a note
generated: registry
tool: bm_context
verified: 0.24.1 mcp
---

# bm-context(3)

## NAME

**bm-context** — follow the knowledge graph from a note

## SYNOPSIS

```
bm_context(identifier, project, depth=1, since="7d", all_time=False,
           max_related=10, relation_types=None, compact=False,
           include_summaries=False, page=1, page_size=10,
           output_format="json")
```

## DESCRIPTION

Returns a note, its observations, and the notes its relations reach, up to
`depth` hops (1-5). `identifier` is a path, permalink, `memory://` URL, or a
pattern such as `plans/*`. `since` limits related results to recent changes.
Set `all_time=True` to remove that time filter. `max_related` still caps related results.

Pass one to 100 relation types to limit both traversal and the pending backlink
signal. For example, `relation_types=["depends_on", "blocked_by"]` follows
either kind at every hop.

A pattern selects notes as the primary results. Their observations and relations
remain grouped under those notes. A pattern that names no note but addresses
relation or observation permalinks still selects those rows directly.

`compact` returns the graph without note bodies or observations; read chosen
notes with bm_read. Output defaults to JSON because the result is a graph; text
output names each note's path and ends with the next-page call when there is
one.

`include_summaries=True` adds each note's author-written frontmatter `summary`,
shown as a `summary:` line under the note's path in text. Core never generates
one: the words are the author's, they can be stale, and a note with no summary
(or a blank, or non-string one) reads exactly as it does today. Read the note
with bm_read before relying on its summary. Observations and relations carry no
summary.

JSON and compact JSON carry `relations_pending`. It is true when a note that
links to a returned note has been written but its target is not resolved yet, so
a missing backlink is not proof that the note has none. It never means
pagination (`has_more`) or index or embedding readiness. Retry shortly rather
than concluding "no backlinks": do not sleep, and do not reindex.

## PARAMETERS

- **identifier** (string, required) — Where to start: a note path, permalink, memory:// URL, or a pattern such as 'specs/*'. A path or pattern is inside the project you name, so do not repeat the project name in it.
- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **depth** (integer, optional, default: 1) — Relation hops to follow.
- **since** (string, optional, default: "7d") — How far back to look: '7d', '24h', '2 days ago', 'last week', or a date. Windows shorter than one day are widened to one day.
- **all_time** (boolean, optional, default: False) — Ignore since and include older connections.
- **max_related** (integer, optional, default: 10) — Most related results to return; 0 returns none.
- **relation_types** (array | null, optional, default: None) — Limit traversal to edges whose relation_type is in this list (e.g. ['blocked_by', 'depends_on']). Omit or pass null to follow all edges.
- **compact** (boolean, optional, default: False) — Omit note bodies and observations; keep the graph shape.
- **include_summaries** (boolean, optional, default: False) — Add each note's author-written frontmatter `summary` when it is a nonblank string. A summary may be stale; read the note before relying on it.
- **page** (integer, optional, default: 1) — Page number, counted from 1. A result that has more names the call that fetches the next page.
- **page_size** (integer, optional, default: 10) — Primary results per page.
- **output_format** (string, optional, default: "json") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## EXAMPLES

```
bm_context(identifier="plans/launch-plan.md", compact=True, output_format="text",
           project="demo")
# → # Context: launch-plan
#
#   ## launch-plan
#   permalink: demo/plans/launch-plan
#   path: plans/launch-plan.md
#
#   ### Relations
#   - depends_on [[Release Checklist]]
#
#   ### Related
#   - [[Release Checklist]] (plans/Release Checklist.md)
```

Scan a folder with the authors' summaries, then read the note that matters:

```
bm_context(identifier="specs/*", project="demo", compact=True,
           include_summaries=True, output_format="text")
# → # Context: demo/specs*
#
#   ## Launch plan
#   permalink: demo/specs/launch-plan
#   path: specs/launch-plan.md
#   summary: Launch checklist owner and cutover date.
#
#   ---
#
#   ## Handover notes
#   permalink: demo/specs/handover
#   path: specs/handover.md
#   ...
```

The second note has no summary, so it shows no `summary:` line. Both are shown
body-less; bm_read follows for the one worth reading. (Run 2026-12-17 against a
local `demo` project.)

## SEE ALSO

- see_also [[bm-read(3)]]
- see_also [[bm-search(3)]]
