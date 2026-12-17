# Compact discovery

Use compact results to choose notes before reading their bodies:

```sh
bm tool search "deployment" --compact --json
bm tool context "notes/deployment" --compact --json
bm tool read "notes/deployment" --start-line 20 --end-line 60
```

`--compact` works with the default text output and with `--json`. Omit
`--compact` to retain ordinary content-bearing responses.

Search omits note bodies and matched excerpts. Context omits note bodies and entity
observation lists; observations that surface as primary or related results are
labeled by category and point at their owning file paths. IDs, relation targets,
and pagination remain available in JSON.

MCP clients use `bm_search(query="deployment", compact=True, project="main")` and `bm_context(identifier="notes/deployment", compact=True, project="main")`.
Compact search reduces model-visible output, not database search work. Compact
context also skips loading observations on the server (`include_observations=false`
on the `/memory` endpoint); the graph traversal itself is unchanged.
Neither imposes a fixed token limit: titles, metadata, and the number of graph
items still affect response size. Use pagination and targeted note reads to bound
the rest of the workflow.

## Summaries while scanning

Add `--include-summaries` (`include_summaries=True` over MCP) to carry each note's
author-written frontmatter `summary` alongside its title, so a scan reads like a table
of contents:

```sh
bm tool context "specs/*" --compact --include-summaries --project demo
```

```text
# Context: demo/specs*

## Launch plan
permalink: demo/specs/launch-plan
path: specs/launch-plan.md
summary: Launch checklist owner and cutover date.

---

## Handover notes
permalink: demo/specs/handover
path: specs/handover.md

---
*2 primary, 0 related | depth=1 | project: demo*
```

`--json` prints the same graph with a `summary` key on the notes that have one. Still no
bodies and no observations, and `--compact` still sets `include_observations=false`, so
a summary adds no extra query or round trip. It is not free in bytes, though: the
hydration query also loads each returned note's stored frontmatter, so the page carries
that column and the server moves a little more data. A summary is the author's text and
may be stale: read the note before relying on it. A note without a summary (or with a
blank or non-string one) shows no `summary:` line and no `summary` key in JSON, exactly
as it did before the flag existed.

