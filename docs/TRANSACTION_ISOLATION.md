# Transaction Isolation And Concurrency

Basic Memory's PostgreSQL code assumes the database's default **Read Committed** isolation level.
SQLite remains a supported local/test backend, but its single-writer behavior is not evidence that
a PostgreSQL row-lock protocol is correct. Any design that depends on concurrent row behavior must
have a PostgreSQL regression test.

This document records the specific guarantees repository code may use. It is not permission to add
broad locks: optimistic compare-and-swap remains the default, and canonical note safety is the main
case where a narrow lock is justified.

## Read Committed Statement Model

Under PostgreSQL Read Committed:

- Each command sees rows committed before that command began, plus changes already made by its own
  transaction. Two commands in one transaction can therefore observe different committed state.
- `UPDATE`, `DELETE`, and locking `SELECT` statements wait when a target row is concurrently
  updated, deleted, or locked.
- After the wait, PostgreSQL applies the operation to the current row version and re-evaluates the
  command's `WHERE` predicate. If the row was deleted or no longer matches, the command affects no
  row.
- Row locks last until transaction end. `FOR UPDATE` conflicts with the weaker `FOR KEY SHARE`
  lock used to protect referenced keys, which is relevant when a child row is inserted through a
  foreign key.

The authoritative references are PostgreSQL's
[Transaction Isolation](https://www.postgresql.org/docs/current/transaction-iso.html) and
[Explicit Locking](https://www.postgresql.org/docs/current/explicit-locking.html) chapters.

Read Committed is deliberately not a transaction-wide snapshot. Never assume an earlier plain
`SELECT` still describes the row when a later statement writes it.

## Preferred Guarded-Write Pattern

Put the expected lineage in the write itself and inspect whether it matched:

```sql
UPDATE note_content
SET file_write_status = 'writing',
    last_materialization_attempt_at = :attempted_at
WHERE project_id = :project_id
  AND entity_id = :entity_id
  AND db_version = :db_version
  AND db_checksum = :db_checksum
RETURNING markdown_content, file_checksum;
```

This is a compare-and-swap claim, not a read followed by an ORM flush. If a concurrent delete wins,
the statement returns no row. If the claim wins, its NoteContent row lock remains held until commit,
and a later delete must observe the changed materialization lineage. Expected contention is returned
as a typed missing or stale outcome; it is not an ORM `StaleDataError` control path.

Use this pattern when one statement can name the invariant. Do not add a pre-read lock merely to
make a later unconditional write appear safe.

## Canonical Lock Order

When a transaction must touch accepted `NoteContent` and then mutate or delete its `Entity` or
relations, it acquires locks in this order:

1. Lock every relevant `NoteContent` row, sorted by `entity_id`.
2. Lock the corresponding `Entity` rows, also in stable order, only when the operation needs an
   explicit entity fence.
3. Mutate Entity, search, relation, or vector projection rows.

The shared entry point is
`lock_note_content_before_entity_mutation` in
`src/basic_memory/repository/relation_repository.py`. Reversing this order can deadlock accepted
writes, materialization, relation publication, and cascading deletes.

The Entity lock matters for a legacy indexed row with no `NoteContent`. A concurrent accepted write
can bootstrap that child row. Locking the referenced Entity makes PostgreSQL serialize the foreign
key insertion; a subsequent Read Committed statement then either sees the committed `NoteContent`
and preserves it, or the inserter waits until deletion completes and cannot accept content for a
missing Entity.

## External Storage Is Outside The Transaction

Object storage and the local filesystem cannot participate in the database transaction. Project
index deletion therefore uses three explicit phases:

1. Snapshot only valid DB delete candidates: storage-owned entities with no `NoteContent`, or notes
   where status is `synced`, `file_version == db_version`, and
   `file_checksum == db_checksum`.
2. Outside a DB transaction, positively verify that each candidate path is still absent from the
   current storage backend. A scan listing alone is not sufficient.
3. Lock NoteContent then Entity, reload the exact candidate lineage in a new Read Committed
   statement, and delete only candidates equal to the snapshot.

The materialization-attempt timestamp is part of a synchronized note candidate. It prevents an ABA
window where a same-version materialization leaves `synced`, writes the file, and returns to
`synced` while the storage absence probe is in flight.

Do not hold database locks across the storage probe. Candidate equality bridges the two systems
without a distributed transaction and keeps transient projection lag eventually consistent.

## Local SQLite Lock Behavior

Every SQLite connection opens with WAL and `PRAGMA busy_timeout=10000`
(`_configure_sqlite_connection` in `src/basic_memory/db.py`). The local
materialization transactions in
`src/basic_memory/indexing/note_materialization_runner.py` rely on that handler and
carry no retry of their own. Measured while a second connection held `BEGIN IMMEDIATE`
plus an `UPDATE note_content`, on file-backed databases:

| Path | Budget | Measured wait | End state |
| --- | --- | --- | --- |
| Claim, writer releases after 250 ms | 10 s | 336.7 / 337.9 / 339.1 ms | claim commits |
| Publish, writer releases after 250 ms | 10 s | 341.7 / 343.2 / 346.1 ms | `written` |
| `run_note_materialization`, writer holds throughout | 200 ms | 413.4 / 416.0 / 416.1 ms | `writing` |
| `run_note_materialization`, writer holds throughout | 10 s | 20043.2 / 20047.6 ms | `writing` |
| `run_note_materialization`, writer releases inside the status write | 200 ms | 316.5 / 318.7 / 316.0 ms | `failed` |
| `run_note_materialization`, writer releases inside the status write | 10 s | 15065.9 / 15067.0 ms | `failed` |

The rows come from `test-int/test_sqlite_materialization_lock_recovery.py`: three local
runs of the committed tests at the 200 ms override and at the production budget for the
transient cases, and two runs of a throwaway probe with production `busy_timeout` for the
two 10 s `run_note_materialization` rows, which the committed tests do not repeat (they
assert bounds, not timings, and CI should not spend twenty seconds proving it). The 200 ms
override is the only deviation from production PRAGMAs anywhere in that file.

End to end, a lock that outlives the budget costs **two** budgets, not one. The failing
write is the publish, and `run_note_materialization`'s failure handler answers it by
publishing a `failed` status from a new session; that second UPDATE waits its own budget
while the lock is still held, and it too raises. With the default budget a persistently
locked note therefore holds a materialization worker for roughly 20 s, and the
`OperationalError` that escapes is the status write's rather than the publish's. If the
holder releases inside the second budget the status write commits and the row ends
`failed` (15065.9 / 15067.0 ms when the release comes 15 s in); if it does not, both
writes roll back and the row stays `writing` with the file already on disk. Neither case
retries, and
neither is a retry loop: the second wait is the failure path's single status write.

An ordinary transient writer inside the budget is absorbed because pysqlite's legacy
transaction mode emits no `BEGIN` for a `SELECT`: the planning reads in
`publish_written_file_state` run in autocommit, so the following `UPDATE` opens a fresh
deferred transaction and the busy handler applies. A pinned read snapshot behaves
differently: `pin_sqlite_read_snapshot` holds an explicit `BEGIN` for multi-statement
read consistency (relation publication,
`src/basic_memory/repository/relation_repository.py`), and a write attempted from that
snapshot fails immediately with `SQLITE_BUSY` without invoking the handler, because no
amount of waiting makes that upgrade legal. That is why pinning stays confined to
read-only snapshots; no materialization transaction pins one.

### Convergence After Exhaustion

No retry is added inside the request. A bounded retry cannot outlast a persistent holder,
and every extra attempt would add its own budget on top of the two the failure path
already pays. The row is repaired by the existing sweep instead.
`recover_stuck_materializations` (`src/basic_memory/index/note_content_materialization.py`)
finds `writing`/`pending`/`failed` rows (`find_stuck_materializations` in
`src/basic_memory/repository/note_content_repository.py`), re-drives them through the same
db_version-guarded preflight/publisher, writes the file, and marks the note `synced`. It
runs at startup (`recover_project_materializations` in
`src/basic_memory/services/initialization.py`) and from `bm reindex --search`. The
recovery request is rebuilt from the row's own accepted `db_version`/`db_checksum`, so a
newer accepted write still wins the compare-and-swap and the older attempt no-ops as
`stale`.

This section is local-SQLite only; PostgreSQL behavior and its lock protocol are
unchanged.

## Review Checklist

For a concurrency-sensitive persistence change:

- Name the canonical invariant and the exact row(s) that protect it.
- Prefer a conditional write with row-count or `RETURNING` evidence.
- If a lock is necessary, preserve NoteContent-before-Entity order and keep the locked set narrow.
- Do not infer PostgreSQL safety from SQLite.
- On SQLite, name whether a wait is a transient writer (busy handler) or a pinned read snapshot
  (immediate `SQLITE_BUSY`) before reaching for a retry.
- Count the whole path, not one transaction: the local materialization failure handler pays a second
  `busy_timeout` for its status write, so a locked note costs two budgets.
- Add a PostgreSQL test for both winner orderings and use timeouts so a lock cycle fails loudly.
- Keep network and filesystem I/O outside database transactions.
