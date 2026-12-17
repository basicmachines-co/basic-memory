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
bm tool read notes/conflict.md --project work --json \
  | jq -r .content > ~/note-recovery/conflict.accepted.md
# edit ~/note-recovery/conflict.merged.md by hand, keeping both sides
bm tool write --identifier notes/conflict.md --overwrite \
  --expected-checksum <checksum from the read> --project work \
  < ~/note-recovery/conflict.merged.md
```

The accepted revision is the precondition: if the note changed since the read the
write is refused with `REVISION_CONFLICT` and nothing is replaced. Re-read and
repeat in that case.

A refused save changes nothing on disk. The guard compares the file with the
checksum recorded when the conflict was published, and that recorded checksum is
what lets a later accepted write replace the file it refused to overwrite. One
case still needs a second attempt: the write's own indexing pass may rewrite the
note's frontmatter (a hand-edited file with none gets one), so the file's bytes
change after the conflict recorded them. The command reports the accepted write,
`bm doctor` reports the same error with a new `found` checksum, and running the
same command once more with the freshly read checksum converges. Nothing was
written by the refused attempt.

Confirm the outcome with all three:

```bash
diff ~/note-recovery/conflict.merged.md ~/basic-memory/notes/conflict.md
sha256sum ~/basic-memory/notes/conflict.md
bm tool read notes/conflict.md --project work --json | jq -r .checksum
bm doctor --project work --skip-self-test
```

The file must equal the merge, `bm inspect chunks notes/conflict.md --project work`
must report `freshness: fresh`, the read's checksum must equal `sha256sum` of the
file, and doctor must pass. Repeating the recovery write with the stale
`--expected-checksum` is a revision conflict and changes nothing. `bm project
index` and `bm reindex --search --project work` leave the recovered note alone.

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

The behaviour above was reproduced on a disposable local project with real
acceptance, the real guarded file save and real indexing. A synced note was
written through `bm tool write`, a second write was accepted, and the file was
replaced with a hand edit between the write's freshen step and its file save.
The accepted Markdown stayed in the database (`bm tool read` returned it with its
own checksum), the hand edit stayed on disk, and doctor reported the error quoted
above with no `fix:` line. `bm tool read` before and after `bm doctor --json`
produced identical reports, so reading changes no state. The merge was applied
with the accepted checksum as `--expected-checksum`; the file then equalled the
merge, the read's checksum equalled `sha256sum` of the file, and doctor passed.
Repeating the write with the stale checksum was refused, and `bm project index`
and `bm reindex --search` left the recovered file unchanged.

`tests/indexing/test_note_materialization_conflict_recovery.py` pins the two facts
this procedure relies on: an index pass leaves the accepted version and the
conflict in place, and the next accepted write of the merged note syncs the file
and clears the finding.
