# Recovering a note held back by an external edit

When a note's file changes on disk while a newer write is still waiting to be
saved, Basic Memory refuses to overwrite the file. It records the note as
`external_change_detected` and keeps both sides: the accepted Markdown in the
database, which `bm_read` and every note read serve, and the edit on disk. No
command chooses between them for you and nothing retries the save, so recovery is
manual: keep both sides, merge them, and write the merge back as a new accepted
version.

This is the state reported by `bm doctor` as a `materialization` finding for a
note file that "changed on disk while a newer write was waiting to be saved"
(#2213). It is not the same as an older accepted version left on storage; see
[Differences from #2130](#differences-from-2130).

## What you see

`bm doctor --project work --skip-self-test` reports it as an error with no fix
command:

```
work
  ERROR 1 note file changed on disk while a newer write was waiting to be saved,
so the write was held back to protect the file. Nothing retries it; review these
files.
      notes/conflict.md: Refusing to overwrite unexpected file at 
notes/conflict.md: expected checksum 
5b2d2ff3d4661f919a4373961f95945752541f978bcb453e4408cf1db7ccbf2b, found 
db351e0bb0540109f350140afa51c594eec7e8713e06e78b7d3bdf90a445555c
```

The `found` checksum is the file's current bytes, and the error text names the
file it refused to replace. There is no `fix:` line because no command can pick a
winner.

`bm inspect chunks notes/conflict.md --project work` shows the same split while
the index is behind the file:

```json
"freshness": "rows_behind_file",
"freshness_detail": {
  "entity_checksum": "ac8e811f...",
  "current_file_checksum": "1b1c5f58...",
  "db_checksum": "dbdbb281...",
  "file_checksum": "1b1c5f58...",
  "file_write_status": "external_change_detected"
}
```

One index pass over the edited file changes that report: the entity and search
rows catch up with the file, so `bm inspect chunks` then says `fresh` even though
the accepted write is still held back. **`bm doctor` is the authority for this
state**, because its `materialization` check reads the note's stored write status
and not the index. Do not treat `freshness: fresh` as proof that the conflict is
gone.

## Get both sides without changing anything

Read the accepted side through Basic Memory. `bm tool read` returns the accepted
Markdown and the accepted checksum, and does not modify the note:

```bash
bm tool read notes/conflict.md --project work --json
# -> {"content": "# Note\n\nv2\n", "checksum": "dbdbb281...", ...}
```

Read the disk side from the filesystem. Basic Memory does not serve those bytes
for a Markdown note: note reads and note resources return the accepted content,
and the note read payload carries no `sync_error`, so even the diagnostics an API
entity payload has are missing here. Telling the two sides apart needs
filesystem access. The file lives in the project directory:

```bash
sha256sum ~/basic-memory/notes/conflict.md
```

Both are plain SHA-256 over the UTF-8 bytes, so `checksum` from the read equals
`sha256sum` of the file once they agree.

## Preserve, merge, apply

Save both sides outside the project before touching anything, then merge them by
hand. A merge in this document means Markdown that contains both the accepted
changes and the lines the person added on disk.

```bash
mkdir -p ~/note-recovery
cp ~/basic-memory/notes/conflict.md ~/note-recovery/conflict.human.md
# keep the read payload itself: its checksum is the copy's authority
bm tool read notes/conflict.md --project work --json \
  > ~/note-recovery/conflict.accepted.json
jq -j .content ~/note-recovery/conflict.accepted.json \
  > ~/note-recovery/conflict.accepted.md
# edit ~/note-recovery/conflict.merged.md by hand, keeping both sides
bm tool write --identifier notes/conflict.md --overwrite \
  --expected-checksum "$(jq -r .checksum ~/note-recovery/conflict.accepted.json)" \
  --project work < ~/note-recovery/conflict.merged.md
```

`jq -j` writes the content bytes exactly; `jq -r` appends a newline, so its output
is not the accepted version. `sha256sum ~/note-recovery/conflict.accepted.md`
equals `.checksum` from the payload when the copy is intact.

The merge you submit is not the file you get back. A write is re-rendered before
it is accepted: `prepare_update_entity_content` passes the submitted body through
`schema_to_markdown` (`src/basic_memory/markdown/utils.py:99`, called from
`src/basic_memory/services/note_preparation.py:457-513`), which writes canonical
`title`, `type` and `permalink` frontmatter and keeps the existing frontmatter keys
of the note being replaced. A hand draft with no frontmatter therefore comes back
with one, and the saved file will not diff clean against your draft. That is
expected, not a failed recovery: compare the file with what `bm tool read` returns
afterwards, never with your draft's bytes.

A refused save changes nothing on disk. The guard raises before the file write
(`write_prepared_note_to_content_store`,
`src/basic_memory/runtime/note_materialization.py:136-146`), and while it holds a
write back the only file it may replace is the one whose checksum the conflict
recorded. The accepted revision is the other precondition: `--expected-checksum` is
compared with the note's accepted `db_checksum`, so a value from before another
accepted write is `REVISION_CONFLICT` and changes nothing.

## Confirm the result

Read the note again after the write and check the file against *that* read:

```bash
bm tool read notes/conflict.md --project work --json \
  > ~/note-recovery/conflict.after.json
jq -r .checksum ~/note-recovery/conflict.after.json
sha256sum ~/basic-memory/notes/conflict.md
```

The file is exactly the newly accepted version when the two are equal: `checksum`
in the read payload is the accepted note's `db_checksum`
(`src/basic_memory/mcp/note_reads.py:155`). Then confirm the merge itself by marker,
from both sources separately, so a lost side shows up:

```bash
for m in '<accepted-side line>' '<human-edit line>' '<merge line>'; do
  jq -r .content ~/note-recovery/conflict.after.json | grep -F -- "$m"
  grep -F -- "$m" ~/basic-memory/notes/conflict.md
done
```

Each marker must print from both commands. A marker missing on one side means the
merge lost that change, not that the save failed.

Finally, `bm inspect chunks notes/conflict.md --project work --json` must report
`freshness: fresh`, and `bm doctor --project work --skip-self-test` must pass —
doctor is the authority on whether the held-back write cleared. Repeating the
recovery write with the stale `--expected-checksum` is a `REVISION_CONFLICT` and
changes nothing. `bm project index work` and `bm reindex --search --project work`
leave the recovered note and its file alone.

## If the file changes again

The guard compares the file with the checksum the note's row recorded for it:
`previous_file_checksum` is `note_content.file_checksum` when the write is claimed
(`src/basic_memory/indexing/note_materialization_runner.py:290-298`), and accepting a
write deliberately keeps that column
(`src/basic_memory/repository/note_content_repository.py:298-320`). So an edit that
lands after the merge was accepted but before its save is refused with `Refusing to
overwrite unexpected file at <path>: expected checksum X, found Y`
(`src/basic_memory/runtime/note_file_guards.py:40-43`). Nothing on disk changes, the
refusal records the new file checksum, and `bm doctor` reports the same finding with
the new `found` checksum.

Treat that refusal as new information: bytes you have not read are now on disk, and
they are what a later save would replace. Do not re-run the refused command on the
assumption that it converges. Instead:

1. Copy the file again, and diff it against the copy you preserved to see what the
   second edit added.
2. Merge that change into the merge draft if it is not already there.
3. Re-read the note; the read returns the accepted merge and its checksum.
4. Apply the merge again with that checksum.

An edit that lands *before* the write is accepted is a different refusal. `bm tool
write` first runs the freshening index pass
(`LocalCurrentNoteContentFreshener.freshen_note_content`,
`src/basic_memory/index/local_notes.py:158-183`), so on a synced note the changed
file becomes the accepted version (the #2130 row below) and the write is refused as
`REVISION_CONFLICT` naming the file's new checksum. Nothing is replaced there either;
re-read before writing again, because the accepted version is now the file.

## Limits

- **A successful write command is not proof the file was saved.** The accepted
  write and the file save are separate steps, and a held-back save still returns
  the accepted note. Always confirm with `bm doctor`.
- **`bm reindex --search` is not the fix.** Doctor offers it for failed and
  in-flight saves because that command re-drives them. It does not re-drive
  `external_change_detected`: the recovery sweep selects only `pending`,
  `writing` and `failed` rows, and re-driving a conflict would overwrite an edit
  the guard chose to protect.
- **Indexing does not repair the state.** An index pass reconciles the file into
  the entity and search rows and leaves the accepted note in place; the next
  accepted write is what clears it.
- **A merge is re-rendered, not copied.** The recovered file is the accepted
  rendering of the body you submitted, with canonical frontmatter; check it against
  the content and checksum of a fresh `bm tool read`, never against your draft's
  bytes.
- **Local projects only.** The commands above read and write the note's file in
  the project directory. A cloud-routed project keeps its file in object storage,
  which these local commands do not reach; this procedure was verified for local
  projects and should not be applied to a cloud-routed one.

## Differences from #2130

Both states are `external_change_detected`, and telling them apart decides
whether recovery is needed at all:

| | This state (a held-back accepted write) | #2130 (storage drifted, nothing pending) |
|---|---|---|
| Versions | `file_version` < `db_version`: the accepted write never reached the file | `file_version` == `db_version`: no accepted write is pending |
| `last_materialization_error` | `Refusing to overwrite unexpected file at ...` | `Storage holds an older accepted version (vN); accepted vM was kept` |
| An index pass | Defers: the file lineage is not stable, so the observation only updates file bookkeeping (`src/basic_memory/indexing/note_content_reconciliation.py:324-336`) | Promotes the observed file to a new accepted version, so a later edit heals it |
| A search reindex | Cannot help: the row is excluded from the recovery sweep (`src/basic_memory/repository/note_content_repository.py:443-462`) | Not needed once a later edit promotes |

## Evidence

The recovery steps, the checks and the refusals above were exercised on a
disposable local project (`bm project add work <tmpdir>`) with real acceptance, the
real guarded file save, real indexing and the real write-preparation path.

What `bm` command output shows directly:

- `bm tool read --json` serves the accepted Markdown and its checksum, and
  `jq -j .content` of that payload hashes to exactly `.checksum`. `jq -r` does not —
  it appends a newline — which is why the copy step uses `jq -j`.
- A merge draft with no frontmatter, written back with `bm tool write --overwrite
  --expected-checksum <accepted checksum>`, is reported as updated and saved as the
  accepted rendering: `diff` against the draft shows only the added
  `title`/`type`/`permalink` block, the file's `sha256sum` equals the checksum of the
  next `bm tool read`, all three markers print from both the read content and the
  file, and `bm doctor --project work --skip-self-test` passes.
- A further hand edit on disk, then the same write with the previous checksum, is
  refused as `REVISION_CONFLICT: 'notes/conflict.md' changed since you read it
  (current checksum <file sha>)`. The file keeps the edit and doctor still passes.

The held-back state itself is not reachable by editing the file and then running
`bm tool write`: that command freshens first, so on a synced note the hand edit
becomes the accepted version and the write is a revision conflict. The state needs
the edit to land after acceptance and before the guarded save, which the regression
tests in `tests/indexing/test_note_materialization_conflict_recovery.py` construct
through the real acceptance, the real guard, the real status publisher and the real
reconciler:

- `test_external_edit_holds_back_the_accepted_write` and
  `test_indexing_observes_the_human_file_without_repairing_the_conflict`: the guard
  refuses, the file keeps the human bytes, indexing defers, and doctor reports the
  finding with the human checksum.
- `test_normalized_merge_is_the_accepted_rendering_not_the_hand_draft`: the merge is
  rendered by `prepare_update_entity_content`, differs from the hand draft, and the
  saved file, its checksum and the read's checksum all agree — the check this
  document asks for.
- `test_merge_written_as_a_new_accepted_version_clears_the_conflict`: the accepted
  merge write syncs the file and clears the finding, and a later index pass agrees.
- `test_recovery_save_refused_when_the_file_changes_again_then_a_fresh_read_converges`:
  a second external edit after acceptance is refused with the file untouched, doctor
  names the new checksum, and a fresh save of the same accepted merge then converges.

Those tests run on SQLite here; CI runs the Postgres matrix.
