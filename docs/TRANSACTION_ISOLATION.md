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
carry no retry of their own. Recorded while a second connection held `BEGIN IMMEDIATE`
plus an `UPDATE note_content`, on file-backed databases:

| Path | Budget | Recorded wait | End state |
| --- | --- | --- | --- |
| Claim, writer releases once the contended UPDATE is issued | 10 s | 336.7 / 337.9 / 339.1 ms | claim commits |
| Publish, writer releases once the contended UPDATE is issued | 10 s | 341.7 / 343.2 / 346.1 ms | `written` |
| `run_note_materialization`, writer holds throughout | 200 ms | 413.4 / 416.0 / 416.1 ms | `writing` |
| `run_note_materialization`, writer holds throughout | 10 s | 20043.2 / 20047.6 ms | `writing` |
| `run_note_materialization`, release on entry to the failure-status publisher | 200 ms | 224.3 / 225.9 ms | `failed` |
| `run_note_materialization`, release on entry to the failure-status publisher | 10 s | 10035.1 / 10032.2 ms | `failed` |

The waits are recorded probe numbers, not assertions. The claim and publish rows come from
three runs of the test bodies at the production budget. The two `failed` rows were
measured with the committed synchronized flow, two probe runs each: the failure handler's
status-publisher wrapper frees and joins the holder on entry, so the status `UPDATE` never
waits. An earlier sleep-timed release measured 316.5 / 318.7 / 316.0 ms at the 200 ms
override and 15065.9 / 15067.0 ms at the production budget; those numbers described a
release *after* entry and are superseded. The two "holds throughout" rows at the
production budget come from two probe runs, which CI should not spend twenty seconds
repeating.

The committed tests assert no elapsed bound at all. The claim and publish tests prove
contention where the statement actually executes: a `SQLITE_TRACE_STMT` callback on the
contending connection records, on aiosqlite's worker thread, whether the holder was still
alive as the `UPDATE note_content` began, the test asserts the task is not done, and only
then releases the holder. `SQLITE_TRACE_STMT` fires before the statement requests its write
lock, so the record is genuine contention rather than a queued statement: a SQLAlchemy
`before_cursor_execute` listener fires earlier, on the event-loop thread before the call is
handed to that worker, and a flag set there proves nothing. Both tests also run once with a
200 ms delay injected on the worker thread between registering the callback and handing the
statement to SQLite, and `test_claim_barrier_records_no_contention_without_a_holder`, which
runs no holder at all, records `False`; a signal from anywhere earlier would free the holder
during the delay and record `False` too. The exhausted-lock test counts the two real
`SQLITE_BUSY` attempts rather than timing the two budgets, and the late-release test
synchronizes with the failure handler instead of racing the holder's wake. Of the PRAGMAs
those tests change, only `busy_timeout` matters to lock timing; the second engine is also
built without the config object, so its `mmap_size`/`page_size` differ from the default
connection's, which does not affect waiting.

End to end, a lock that outlives the budget costs **two** budgets, not one. The failing
write is the publish, and `run_note_materialization`'s failure handler answers it by
publishing a `failed` status from a new session; that second UPDATE waits its own budget
while the lock is still held, and it too raises. With the default budget a persistently
locked note therefore holds a materialization worker for roughly 20 s, and the
`OperationalError` that escapes is the status write's rather than the publish's — the
committed test pins that with `attempts[1] is escaped.value`. If the holder lets go before
the status write, the status write commits with nothing left to wait for and the row ends
`failed` after about one budget, the publish's own `SQLITE_BUSY` being what escapes. The
two scenarios are alternatives in the table, never additions. Neither retries: the second
wait is the failure path's single status write.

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

### Move/Vacate Under Lock Pressure

Two different transactions can meet a lock during a move, and they fail differently.
`test_source_marker_clear_lock_keeps_the_source_delete_and_the_stale_marker` in
`test-int/test_sqlite_materialization_lock_recovery.py` pins the second one.

The destination publish owns the first. That session already holds SQLite's write lock
from its NoteContent CAS `UPDATE`, so contention surfaces there and rolls the whole
publish back; the end state is the one described above, not a separate one. The row stays
`writing` when the failure handler's status write also expires, and ends `failed` when the
holder lets go before that write lands; the sweep repairs either. `clear_vacate_path`,
which retires a *destination*-path marker, runs inside that same session
(`RepositoryNoteMaterializationPublisher.publish_written_file_state`), so it cannot fail
on its own: a lock that reaches it takes the publish with it.

The source marker runs after commit, in a transaction of its own. `run_note_file_delete`
(`src/basic_memory/indexing/note_file_delete_runner.py`) performs the checksum-guarded
storage delete first and only then calls `RepositoryMoveVacateClearer.clear_move_vacate` →
`NoteFileVacateRepository.clear_vacate`, a checksum-guarded `DELETE`, through
`db.scoped_session`. Every guarded outcome — deleted, already absent, or changed before
the delete — is evidence the source object is no longer pending, so a lock that outlives
the budget at the marker `DELETE` leaves the source **already deleted** and the marker row
intact. `enqueue_cleanup_file` catches that `OperationalError` and records it as
`cleanup_enqueue_failed=True` on an otherwise `written` result: one budget, paid after the
materialization is durable, and no retry.

A surviving marker is stale bookkeeping, not a leftover file: the object it guarded is
gone, so it cannot produce a duplicate note on the next scan. Its only effect is
`_apply_move_orphan_gate` (`src/basic_memory/indexing/file_index_checking.py`), which
downgrades a later object at that path to `current` instead of reading it as a new note
when its bytes still match the marker's recorded checksum. It is retired by a
materialization *to* that path (`clear_vacate_path`, path-only, in the publish session) or
by `recover_move_vacates`, which re-runs the same guarded delete — bytes that no longer
match are left untouched — and then clears the marker.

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

## Per-Entity Vector Chunk Lock (PostgreSQL)

**Invariant:** at most one transaction mutates the `search_vector_chunks` rows of one
`(project_id, entity_id)` at a time. The lock is the entity, never the project.

A prepare transaction for one entity touches chunk rows in statement order: it stages stale rows
`UPDATE ... SET embedding_status = 'pending'`, repairs moved source pointers with a
`WITH moved ... UPDATE`, then upserts in `chunk_key` order with `INSERT ... ON CONFLICT DO UPDATE`.
`_finalize_prepared_vector_deletions` locks rows with `SELECT ... FOR UPDATE` and then deletes.
Two syncs of the same entity stage different chunk sets, so each ends up holding a row the other
needs; PostgreSQL resolves that cycle by killing one with `deadlock detected` (#2454). A
multi-entity prepare window that locks entity A then B in one task and B then A in another is the
same shape at entity granularity.

The fix is one transaction-scoped advisory lock per entity, taken by
`lock_entity_vector_chunks` in `src/basic_memory/repository/vector_chunk_locks.py`:

- The key is `int.from_bytes(sha256("basic-memory-vector-chunk-v1:<project_id>:<entity_id>")[:8],
  "big") & 0x7FFF_FFFF_FFFF_FFFF`. A hash collision only serializes two unrelated entities, which
  is safe; the hashed bigint avoids the `int4` range limits of the two-int
  `pg_advisory_xact_lock(project_id, entity_id)` form.
- One `SELECT pg_advisory_xact_lock(:lock_key)` per entity, never per row, so the acquisition
  order is provably ascending and the statement count stays tiny.

**Mandatory order:** project lock (`_lock_external_vector_write`) → entity advisory locks in
ascending `entity_id` → chunk statements. Taking the project lock after an entity lock would form
a new cycle with the canonical NoteContent-before-Entity protocol.

The lock is never re-acquired in a nested session. A transaction-scoped advisory lock is not
re-entrant across sessions, so a secondary session that takes it while the outer transaction holds
it waits for that transaction's own commit — a self-deadlock.
`_delete_external_entity_vectors_locked` writes its durable `pending` marker from a second session
while the caller holds the entity lock, so the caller (`delete_external_entity_vectors`) takes the
lock and the marker session must not.

Deliberately unlocked:

- Adapter delete and upsert transactions (`PgVectorIndex.upsert/delete/delete_entity`) take their
  chunk-row locks in a single leading statement inside their own transaction, so they cannot form a
  cycle with an entity-locked prepare or flush transaction.
- Project-wide sweeps — `_delete_project_vector_rows_in_session`, `reconcile_vector_index`,
  `delete_orphans` — scan a whole project and cannot take thousands of advisory locks. Reindex and
  project deletion already own the project lock for external adapters, and those paths keep their
  documented eventually-consistent repair.

SQLite is untouched: one writer at a time already serializes these transactions
(`_prepare_entity_write_scope`), so `lock_entity_vector_chunks` issues no statement there.
`test-int/test_vector_chunk_concurrent_sync.py` proves the lock is held across a sync's chunk
writes, that two syncs of one note finish without a deadlock, and that SQLite issues no lock.

## Review Checklist

For a concurrency-sensitive persistence change:

- Name the canonical invariant and the exact row(s) that protect it.
- Prefer a conditional write with row-count or `RETURNING` evidence.
- If a lock is necessary, preserve NoteContent-before-Entity order and keep the locked set narrow.
- Keep the vector chunk order project lock → entity advisory locks ascending → chunk statements, and
  never take the entity lock in a secondary session while the outer transaction holds it.
- Do not infer PostgreSQL safety from SQLite.
- On SQLite, name whether a wait is a transient writer (busy handler) or a pinned read snapshot
  (immediate `SQLITE_BUSY`) before reaching for a retry.
- Count the whole path, not one transaction: the local materialization failure handler pays a second
  `busy_timeout` for its status write, so a locked note costs two budgets.
- Treat a move's post-commit source marker clear as its own failure, separate from the destination
  publish: a stale marker suppresses byte-identical reuse, it does not leave the old file behind.
- Add a PostgreSQL test for both winner orderings and use timeouts so a lock cycle fails loudly.
- Keep network and filesystem I/O outside database transactions.
