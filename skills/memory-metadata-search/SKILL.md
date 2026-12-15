---
name: memory-metadata-search
description: "Search Basic Memory notes by custom frontmatter fields with equality, range, array, and nested filters. Use when finding notes by status, priority, confidence, or any YAML field, not free text."
---

# Memory Metadata Search

Find notes by their structured frontmatter fields instead of (or in addition to) free-text content. Any custom YAML key in a note's frontmatter beyond the standard set (`title`, `type`, `tags`, `permalink`, `schema`) is automatically indexed as `entity_metadata` and becomes queryable.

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

- **Filtering by status or priority** — find all notes with `status: draft` or `priority: high`
- **Querying custom fields** — any frontmatter key you invent is searchable
- **Range queries** — find notes with `confidence > 0.7` or `score between 0.3 and 0.8`
- **Combining text + metadata** — narrow a text search with structured constraints
- **Tag-based filtering** — find notes tagged with specific frontmatter tags
- **Schema-aware queries** — filter by nested schema fields using dot notation

## The Tool

Use `bm_search` for ranked results or `bm_find` for file discovery with selected fields. Pass frontmatter conditions via `filters`, including tags and status. Omit `query` (or pass `None`) for filter-only searches.

## Filter Syntax

Filters are a JSON dictionary. Each key targets a frontmatter field; the value specifies the match condition. Multiple keys combine with **AND** logic.

### Equality

```json
{"status": "active"}
```

### Array Contains (all listed values must be present)

```json
{"tags": ["security", "oauth"]}
```

### `$in` (match any value in list)

```json
{"priority": {"$in": ["high", "critical"]}}
```

### Comparisons (`$gt`, `$gte`, `$lt`, `$lte`)

```json
{"confidence": {"$gt": 0.7}}
```

Numeric values use numeric comparison; strings use lexicographic comparison.

### `$between` (inclusive range)

```json
{"score": {"$between": [0.3, 0.8]}}
```

### Null (field missing or explicitly null)

```json
{"owner": null}
```

Matches notes with no `owner` key and notes whose `owner` is explicitly null.
Null works only as a plain equality value — inside `$in`, `$between`, an
array-contains list, or a comparison it is rejected, because those compare
against the value and a comparison with null is never true.

### Nested Access (dot notation)

```json
{"schema.version": "2"}
```

### Quick Reference

| Operator | Syntax | Example |
|----------|--------|---------|
| Equality | `{"field": "value"}` | `{"status": "active"}` |
| Is null | `{"field": null}` | `{"owner": null}` |
| Array contains | `{"field": ["a", "b"]}` | `{"tags": ["security", "oauth"]}` |
| `$in` | `{"field": {"$in": [...]}}` | `{"priority": {"$in": ["high", "critical"]}}` |
| `$gt` / `$gte` | `{"field": {"$gt": N}}` | `{"confidence": {"$gt": 0.7}}` |
| `$lt` / `$lte` | `{"field": {"$lt": N}}` | `{"score": {"$lt": 0.5}}` |
| `$between` | `{"field": {"$between": [lo, hi]}}` | `{"score": {"$between": [0.3, 0.8]}}` |
| `$contains` | `{"field": {"$contains": value}}` | `{"tags": {"$contains": "security"}}` |
| `$exists` | `{"field": {"$exists": true}}` | `{"owner": {"$exists": false}}` |
| Nested | `{"a.b": "value"}` | `{"schema.version": "2"}` |

**Rules:**
- Keys must match `[A-Za-z0-9_-]+` (dots separate nesting levels)
- Several operators on one field AND together: `{"started": {"$gte": "2026-01-01", "$lt": "2026-02-01"}}`
- `$in` and array-contains require non-empty lists
- `$between` requires exactly `[min, max]`
- `null` is an is-null match and only valid as a plain equality value
- Comparison and `$between` bounds must be finite numbers — a magnitude no float
  can hold (a 400-digit integer, which JSON keeps as an ordinary `int`) is
  refused rather than compared against an infinite bound
- Metadata filters match Markdown notes only — indexed PDFs, images and other
  regular files carry no frontmatter and are never hits, not even for `null`

> The leading `$` is optional (`gte` works), but write it for clarity.

Frontmatter fields say when a note was filed or reviewed. To ask what a note
*claims was true* on a date, read its observations: see 'Notes, facts, and note
activity' below.

## Notes, facts, and note activity

Four tools answer four different questions:

- `bm_search` — notes ranked by relevance or filtered by frontmatter; a
  `categories` or date filter returns the matching facts instead.
- `bm_observations` — current facts, one row per observation.
- `bm_find` — file discovery with selected frontmatter fields.
- `bm_recent` / `bm_changes` — which notes changed, not what is true.

`bm_observations` reads the dated qualifiers a note carries (see
**memory-notes**), so it answers what was true on a date. `bm_search` reads them
too: a temporal filter, or a `categories` filter, switches its implicit default
from notes to observation rows.

```python
bm_search(query="cache layer", valid_at="2026-07-01", project="<project>")
```

The `query` is what ranks those rows. Without one, `bm_search(valid_at=...)`
and `bm_search(valid_overlaps=...)` still return the dated facts, but in index
order with no score. Use `bm_observations` to list them with recorded time,
authored qualifiers and `next_cursor` paging.

### Facts: `bm_observations`

One row per observation, newest recorded first unless you rank it. The full
tool surface is in `bm_man(page="bm-observations(3)")`.

**Scope.** Pass `identifier` (one note by external UUID, path, title or
permalink) or `path` (that folder and its descendants), never both. Narrow with
`categories` (any exact match, up to 100) and `tags` (all of them, up to 50).
`project` is the only project scope: there is no `projects` or `all_projects`.

**A row carries** `category`, `content`, `tags`, `created_at` and `inferred`,
`temporal` (each qualifier's `kind` and `source_text`), `file_path`,
`permalink` and `entity_external_id` — plus `score` in ranked modes.

Text output prints one line per fact:

```text
score=0.8123 2026-12-14T14:59:32-06:00 (inferred) [decision] @effective[2026-07-27,) Use Memcached — decisions/Cache.md entity_external_id=<uuid>
```

`output_format="json"` returns the `ObservationPage`. This is an excerpt of one
row of `observations`; each row also carries `title`, `file_path`, `permalink`,
`created_at`, `inferred`, `tags`, `context` and `temporal`. `truncated` and
`semantic_index_current_as_of` appear only when they apply:

```json
{
  "observations": [
    {
      "category": "decision",
      "content": "Use Memcached",
      "score": 0.8123,
      "entity_external_id": "<uuid>"
    }
  ],
  "next_cursor": null
}
```

#### Literal mode

The default: `query` is a substring match on observation text, and rows come
back newest recorded first.

```python
# Decisions recorded in the last seven days
bm_observations(project="<project>", categories=["decision"], since="7d")
```

#### Ranked modes

`mode="semantic"` ranks by meaning. `mode="hybrid"` also keeps keyword matches
that fall under the vector floor. Both need a non-empty `query` and a working
semantic runtime, and both return a `score`.

```python
# What we recorded about a topic, ranked by meaning
bm_observations(
    project="<project>",
    query="reducing infrastructure costs",
    mode="semantic",
    categories=["decision"],
    since="30d",
)
```

When embeddings lag behind edits, the result adds
`semantic_index_current_as_of` and the line "Observations waiting for embeddings
may be missing. Use literal mode to check current text." Without a vector
runtime, a ranked call errors "Semantic search is unavailable. Use
mode='literal' for substring matching." `truncated` is not ordinary paging: it
is set only when the next ranked offset would pass 10,000, so that page is as
deep as ranked retrieval goes — narrow the filters. Ordinary paging follows
`next_cursor`.

#### Recorded time and authored validity

Two independent axes, both available in one call.

**Recorded time** is when the fact was stored. `since` (inclusive) and `until`
(exclusive) take an ISO date or time, or a duration such as `7d`, `24h` or
`2w`; a bare date starts at midnight UTC, and `since` must precede `until`.
`inferred`: `true` — shown as `(inferred)` in text — means the recorded time
came from the note's creation time, as with initial imports.

**Authored validity** is the date written in Markdown: `@effective`,
`@occurred`, `@due`, `@valid` or `@mentioned`. `valid_at` matches when the
fact's range contains your date; `valid_overlaps`
(`"[2026-06-01,2026-08-01)"`) matches when the two ranges share at least one
day. Choose the qualifier with `time_kind`. Ranges are half-open `[start,end)`:
`@effective[2026-06-10,2026-07-27)` excludes July 27, while
`@effective[2026-07-27,)` starts on it. A point date is open-ended, so
`@occurred:2026-10-14` runs from that day onward rather than for that day
alone. A one-day event is therefore a closed range,
`@occurred[2025-11-08,2025-11-09)`, which overlaps November 8 but neither
November 7 nor November 9. Authored filters never match undated facts.

```python
# Decisions about the cache policy in effect on the release date
bm_observations(
    project="<project>",
    query="cache policy",
    mode="hybrid",
    categories=["decision"],
    time_kind="effective",
    valid_at="2026-07-27",
)
# `query` only ranks; the authored filters decide which facts qualify. The
# Redis range ends just before that date, so Memcached comes back and Redis
# does not.

# Events that happened at some point in 2025. Author them as bounded ranges:
# a point-dated event is open-ended, so it leaks into every later window.
bm_observations(
    project="<project>",
    time_kind="occurred",
    valid_overlaps="[2025-01-01,2026-01-01)",
)
```

`limit` sets the page size (1–200, default 50). Ask for JSON to page, then pass
`next_cursor` back as `cursor` with the same filters — only while it is
non-null, because a null cursor starts again at page 1:

```python
page = bm_observations(
    project="<project>", categories=["decision"], since="7d", output_format="json"
)
if page["next_cursor"]:
    bm_observations(
        project="<project>",
        categories=["decision"],
        since="7d",
        output_format="json",
        cursor=page["next_cursor"],
    )

# The whole note behind a fact
if page["observations"]:
    bm_read(identifier=page["observations"][0]["entity_external_id"], project="<project>")
```

Pass `entity_external_id` to `bm_read(identifier=..., project=...)` in the same
project for the whole note.

## Using `bm_search` with Metadata

Pass `filters` to `bm_search`. Omit `query` for filter-only searches, or combine text and filters together.

```python
# Filter-only — find all notes with a given status
bm_search(filters={"status": "in-progress"}, project="<project>")

# Filter-only — high-priority specs in a specific project
bm_search(
    filters={"type": "spec", "priority": {"$in": ["high", "critical"]}},
    project="research",
    page_size=10,
)

# Filter-only — notes with confidence above a threshold
bm_search(filters={"confidence": {"$gt": 0.7}}, project="<project>")

# Tags and status use the same filter syntax
bm_search(filters={"status": "active"}, project="<project>")
bm_search(filters={"tags": ["security", "oauth"]}, project="<project>")

# Text search narrowed by metadata
bm_search("authentication", filters={"status": "draft"}, project="<project>")

# Mix text, tags, and an advanced filter
bm_search(
    "oauth flow",
    filters={"tags": ["security"], "confidence": {"$gt": 0.7}},
    project="<project>",
)
```

Use one `filters` object for all frontmatter conditions; its keys combine with AND.

## Tag Search Shorthand

The `tag:` prefix in a query converts to a tag filter automatically:

```python
# These are equivalent:
bm_search("tag:tier1", project="<project>")
bm_search(filters={"tags": ["tier1"]}, project="<project>")

# Multiple tags (comma or space separated) — all must match:
bm_search("tag:tier1,alpha", project="<project>")
```

## Example: Custom Frontmatter in Practice

A note with custom fields:

```markdown
---
title: Auth Design
type: spec
tags: [security, oauth]
status: in-progress
priority: high
confidence: 0.85
---

# Auth Design

## Observations
- [decision] Use OAuth 2.1 with PKCE for all client types #security
- [requirement] Token refresh must be transparent to the user

## Relations
- implements [[Security Requirements]]
```

Queries that find it:

```python
# By status and type
bm_search(filters={"status": "in-progress", "type": "spec"}, project="<project>")

# By numeric threshold
bm_search(filters={"confidence": {"$gt": 0.7}}, project="<project>")

# By priority set
bm_search(filters={"priority": {"$in": ["high", "critical"]}}, project="<project>")

# By tag shorthand
bm_search("tag:security", project="<project>")

# Combined text + metadata
bm_search("OAuth", filters={"status": "in-progress"}, project="<project>")
```

## Guidelines

- **Use metadata search for structured queries.** If you're looking for notes by a known field value (status, priority, type), metadata filters are more precise than text search.
- **Use text search for content queries.** If you're looking for notes *about* something, text search is better. Combine both when you need precision.
- **Custom fields are free.** Any YAML key you put in frontmatter becomes queryable — no schema or configuration required.
- **Multiple filters are AND.** `{"status": "active", "priority": "high"}` requires both conditions.
- **Omit `query` for filter-only searches.** `bm_search(filters={"status": "active"}, project="<project>")` works without a text query.
- **Dot notation for nesting.** Access nested YAML structures with dots: `{"schema.version": "2"}` queries the `version` key inside a `schema` object.
- **Use the same filters for file discovery.** `bm_find(filters={"status": "active"}, fields=["title", "priority"], project="<project>")` returns selected frontmatter values without reading each note.
- **`bm_search` finds notes, `bm_observations` finds facts.** A `categories` or
  date filter makes `bm_search` return facts too; ask `bm_observations` when you
  want the fact list with recorded time, qualifiers and paging.
- **Recorded time is not authored time.** `since`/`until` are recorded time; `valid_at`/`valid_overlaps` with `time_kind` are authored time. Combine them when the question has both.
