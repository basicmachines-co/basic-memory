---
title: bm-observations(3)
type: manpage
section: 3
name: bm-observations
summary: list current observations by recorded time and authored validity
generated: registry
tool: bm_observations
verified: 1.1.0 mcp
---

# bm-observations(3)

## NAME

**bm-observations** — list current observations by recorded time and authored validity

## SYNOPSIS

```
bm_observations(project, identifier=None, path=None, categories=None,
                tags=None, query=None, since=None, until=None,
                valid_at=None, valid_overlaps=None, time_kind=None,
                limit=50, cursor=None, output_format="text")
```

## PARAMETERS

- **project** (string, required) — Required project name, 'workspace/project', or project external id. Discover projects with bm_project_list(). When you supply project, give the path within that project. Do not prepend the project name or ID. A leading folder is always a folder, even when it matches a project: with project='main', path='docs/note.md' is the folder docs, while path='main/docs/note.md' is a nested folder named main. A name, 'workspace/project' and a UUID all follow this one rule. A server started with --project and --strict-project refuses a value that is not provably that project: pass the pinned name or external id. To use another project, start the server pinned to it (`bm mcp --project <that project>`) or without `--project`.
- **identifier** (string | null, optional, default: None) — One note by external UUID, path, title or permalink.
- **path** (string | null, optional, default: None) — Folder and descendants, relative to project. Omit identifier.
- **categories** (array | null, optional, default: None) — Match any exact observation category.
- **tags** (array | null, optional, default: None) — Require all of these observation tags.
- **query** (string | null, optional, default: None) — Literal substring of observation text.
- **since** (string | null, optional, default: None) — Inclusive recorded time, ISO date/time or 7d, 24h, 2w.
- **until** (string | null, optional, default: None) — Exclusive recorded time. Dates start at midnight UTC.
- **valid_at** (string | null, optional, default: None) — Authored range must contain this date or RFC 3339 instant.
- **valid_overlaps** (string | null, optional, default: None) — Authored range must overlap this range, e.g. [2026-06-01,2026-07-01).
- **time_kind** (string | null, optional, default: None) — effective, valid, occurred, due or mentioned.
- **limit** (integer, optional, default: 50) — Maximum facts per page.
- **cursor** (string | null, optional, default: None) — Continue with next_cursor from the previous page.
- **output_format** (string, optional, default: "text") — `text` renders the result to read; `json` returns the same result as structured content, in the shape this tool's description gives. A refusal is an error in both formats, and an image or document comes back as the file itself, not as structured content. The default differs per tool.

## DESCRIPTION

List current observations in a project, newest recorded first. Use the same
filters and pass the returned next_cursor as cursor to continue. A page holds
up to 200 observations. Restrict to one note by external UUID, title, permalink
or relative file path with identifier, or to a folder and descendants with
path. Match any exact category, all requested tags and a literal substring
of the observation content.

Recorded time runs from since (inclusive) to until (exclusive). Supply ISO
dates or timestamps, or a duration such as 7d. Date boundaries use UTC.
Initial imports and legacy facts use the note creation time and show
inferred=true. Editing a fact creates a new fact. Reordering it or changing
only its temporal qualifier preserves its recorded time. Removed facts are
absent. Rebuilding from Markdown alone loses recorded history.

An authored qualifier such as `@effective[2026-06-10,2026-07-27)` says when
a fact applies. Use valid_at for containment or valid_overlaps for overlap.
The opening bracket includes June 10 and the closing parenthesis excludes
July 27. Dates and timestamp ranges use separate axes. A time_kind of
effective, valid, occurred, due or mentioned narrows the same assertion.
These filters exclude undated facts and combine with the recorded window.

## EXAMPLES

```
bm_observations(project="work", categories=["decision"], since="7d")
bm_observations(project="work", time_kind="effective", valid_at="2026-07-26")
bm_observations(project="work", path="meetings", categories=["decision"],
                valid_overlaps="[2026-06-01,2026-08-01)", output_format="json")
```

## SEE ALSO

bm-search(3), bm-recent(3), bm-changes(3)
