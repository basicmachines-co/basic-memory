# Requiring a checksum on existing notes

Basic Memory can require that every change to an existing note carries the
checksum of the revision the caller read. This is optimistic concurrency: it
stops a blind writer from overwriting a revision it never saw, and it separates
"you changed something" from "someone else did".

It is off by default. An operator turns it on for the whole server:

```bash
bm config set require_note_checksum true
# or, for one process:
BASIC_MEMORY_REQUIRE_NOTE_CHECKSUM=true bm mcp
```

## What it covers

With the setting on, these calls must carry `expected_checksum`:

| Change | The tool argument | The API input |
| --- | --- | --- |
| Replace a note (`bm_write` with `overwrite=true`) | `expected_checksum` | `x-bm-cloud-note-base-checksum` header |
| Replace a note through a plain `PUT /v2/projects/{p}/entities/{id}` | — | the same header |
| Edit a note (`bm_edit`) | `expected_checksum` | the same header |
| Move one note (`bm_move`) | `expected_checksum` | the same header |
| Delete one note (`bm_delete`) | `expected_checksum` | the same header |

Creating a note needs no checksum: there is no revision to overwrite. That holds
for `bm_write` without `overwrite=true` (or with `overwrite=true` where no note
exists yet). A create that loses a race to another create is refused as an
existing note, never turned into a replacement.

The requirement applies to the MCP tools, the CLI (`bm tool ...`) and direct v2
API calls alike, because all three go through one shared mutation path.

## Missing versus stale

Two refusals mean different things:

- `CHECKSUM_REQUIRED` (HTTP 428): the call carried no checksum, or only
  whitespace. Nothing was accepted, journaled or written: the request's
  transaction, if it opened one, rolls back. The body is
  `{"message": ..., "code": "CHECKSUM_REQUIRED", "action": ...}` and it does not
  reveal the current checksum. An edit or single-note move is refused before any
  lock is taken; an update or delete is refused inside the transaction it already
  opened, so it holds the note lock for a moment before the rollback releases it.
- `REVISION_CONFLICT` (HTTP 409, `db_checksum` in the body): the call carried a
  checksum, and the note has changed since. The body names the current checksum
  so a client that already holds the note's earlier revision can rebase. This is
  the same wire shape clients have always used.

## Reading, reconciling, retrying

The way forward from `CHECKSUM_REQUIRED` is always the same:

1. Read the revision:

   ```python
   note = await bm_read(identifier="notes/plan.md", project="research", output_format="json")
   ```

   `include_content=false` is enough when the tool supports it; the checksum
   comes with the note's metadata.

2. Reconcile: decide whether your change still makes sense on top of what the
   note now says. With `REVISION_CONFLICT`, the same step applies to the current
   checksum from the 409.

3. Retry with that checksum:

   ```python
   await bm_edit(
       identifier="notes/plan.md",
       command="append",
       content="- [decision] ship on Friday",
       expected_checksum=note["checksum"],
       project="research",
   )
   ```

There is no force flag. The point of the setting is that a person or agent reads
the note before changing it; a flag would make the setting optional per call,
which is the same as not having it. To migrate a project with many notes, stop
the writers, back up, turn the setting off at the server level for the duration,
restore, and turn it back on.

## What it refuses up front

Some operations cannot say which revision they read:

- **Directory move and directory delete** are refused with HTTP 428 before any
  note is touched, because one checksum cannot pin many notes. Move or delete the
  notes one at a time.
- **A cross-project move** (`bm_move` with `destination_project`) asks the source
  project for its policy before anything is copied. The source project answers
  for itself, so a Cloud mount with a different setting behaves according to its
  own server.
- **Bulk importers and schema bulk writes** that are documented as create-only
  keep working; they never replace an existing note.

## What it does not cover

- **Non-note file entities.** A non-markdown file (csv, png, pdf, ...) is indexed
  as a `note_type="file"` entity with no accepted note content, so it has no
  revision a checksum could name. Deleting such a file needs no checksum even in
  this mode — the guard applies to notes that have an accepted revision (#1033).
  A directory delete that contains them is still refused as a bulk change; delete
  the files individually, or with the setting off.
- **Imports** (`importers/base.py`), the **file watcher**, **sync**, **storage
  repair** and **materialization** observe or replay disk state. They have no
  editor's read token, so they keep their own generation and storage checks and
  stay outside this policy. Replaying a file that changed on disk is not a blind
  overwrite; there is no caller to ask.
- **Direct edits to the Markdown files** are outside it too: the next index pass
  makes the file's content the accepted content, as it always does.
- **Identical-byte revisions**: a checksum is a content hash. A note rewritten
  with the same bytes keeps its checksum, and an external edit that produces the
  same bytes is not distinguishable from no edit at all.
- **Human review**: a matching checksum proves the caller read this revision, not
  that a person approved the change.
- **Cloud browser saves** still omit the checksum on delete, so a hosted
  deployment needs its client to carry the read revision before it turns this on.

## Residual race in a cross-project move

The mover copies the note into the target project, then deletes the source with
the revision it read. If the target also requires checksums, the rollback delete
of the copy (made when the source delete is refused) can itself be refused, and
the note then exists in both projects. The up-front source check removes the
common path; this remaining window is reported as `PARTIAL_FAILURE` with the
copy's address so it can be deleted by hand.
