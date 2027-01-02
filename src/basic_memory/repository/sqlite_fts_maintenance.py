"""Maintenance of the SQLite search index after rows are deleted from it (#2405).

``PRAGMA secure_delete=ON`` (see ``basic_memory.db``) zeroes pages that SQLite frees.
Two other places keep a deleted note's text until they are cleaned up:

- FTS5: deleting a row only adds a tombstone to the segment that holds the row's
  tokens, and the tokens themselves stay in ``search_index_data`` until the segments
  are merged. Merging them with FTS5's ``optimize`` command removes the deleted
  tokens from the database file.
- The write-ahead log: the original ``INSERT`` frames stay verbatim in ``-wal`` until
  a ``TRUNCATE`` checkpoint moves the current pages into the database and empties the
  file. PASSIVE, FULL and RESTART checkpoints leave those frames in place.

``optimize`` is safe on every SQLite version: the index-corruption bug in SQLite
before 3.55.0 only affects the FTS5 ``secure-delete`` option, which this does not use
(https://sqlite.org/bugs/info/e86d30379622da2333367779d33459bd6a625688997b50d9c47a1dd6dadf571b).
It keeps the on-disk format version unchanged and the index stays searchable while it
runs. Its cost grows with the index size, so callers run it only on deletion paths
and only when a statement actually deleted rows.

The work is deferred until the delete transaction has committed:

- a deleted-row count > 0 schedules the purge on the session (``session.info``),
- the owner of the commit calls :func:`run_pending_fts_purge` right after the commit,
  while the session is still open.

That keeps the index-wide merge and the checkpoint outside the delete transaction, so
neither extends the time SQLite's write lock is held inside it, and a rolled-back
delete never merges. Failures propagate: the delete has committed, but a failed merge
means its tokens may still be in the index, so the caller must see the failure rather
than believe the purge completed. A busy checkpoint (a reader holding a WAL snapshot)
is not an error: it is logged at DEBUG and retried by the next purge.
"""

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: FTS5 command that merges every segment of the index into one.
FTS5_OPTIMIZE_SQL = "INSERT INTO search_index(search_index) VALUES('optimize')"
#: Checkpoint that moves committed WAL frames into the database and empties ``-wal``.
WAL_CHECKPOINT_SQL = "PRAGMA wal_checkpoint(TRUNCATE)"
#: ``session.info`` key set by a delete that still needs its post-commit purge.
_PENDING_PURGE_KEY = "basic_memory.pending_sqlite_fts_purge"


def is_sqlite_session(session: AsyncSession) -> bool:
    """Whether *session* talks to SQLite (where the ``search_index`` table is FTS5)."""
    return session.get_bind().dialect.name == "sqlite"


def delete_removed_rows(result: object) -> bool:
    """Whether a DELETE result removed at least one row.

    Only a positive driver-reported ``rowcount`` counts. DB-API drivers report
    ``-1`` when the count is unavailable, and test doubles report nothing; in those
    cases the cheap path wins and no purge is scheduled.
    """
    rowcount = getattr(result, "rowcount", None)
    return isinstance(rowcount, int) and rowcount > 0


def schedule_fts_purge(session: AsyncSession) -> None:
    """Schedule the post-commit purge of deleted search rows for *session*'s transaction.

    The purge runs when the transaction commits, from the code that owns the commit
    (``db.scoped_session``, ``accepted_note_transaction``). A rollback drops the
    schedule with the session. Sessions without an ``info`` mapping (test doubles)
    ignore the request.
    """
    info = getattr(session, "info", None)
    if isinstance(info, dict):
        info[_PENDING_PURGE_KEY] = True


async def optimize_fts_index(session: AsyncSession) -> None:
    """Merge the FTS5 segments so tokens deleted from them leave the file.

    Runs after the delete committed. Errors propagate: SQLITE can fail an ``optimize``
    (for example ``SQLITE_FULL``), and the merge is what removes the deleted tokens
    from ``search_index_data``, so the caller must see that the purge did not finish.
    """
    await session.execute(text(FTS5_OPTIMIZE_SQL))


async def checkpoint_sqlite_wal(session: AsyncSession) -> bool:
    """Truncate the WAL so ``-wal`` no longer holds the deleted rows' old frames.

    Only a WAL-mode database needs it; other journal modes (an in-memory database
    reports ``memory``) keep no such file. ``busy_timeout`` is dropped to 0 for the
    checkpoint because it is best-effort: waiting behind a reader's snapshot would
    stall the completed delete, and a busy checkpoint simply leaves the truncation to
    the next purge. Returns whether the WAL was truncated.
    """
    journal_mode = (await session.execute(text("PRAGMA journal_mode"))).scalar()
    if str(journal_mode).lower() != "wal":
        return False
    busy_timeout = (await session.execute(text("PRAGMA busy_timeout"))).scalar()
    try:
        await session.execute(text("PRAGMA busy_timeout=0"))
        row = (await session.execute(text(WAL_CHECKPOINT_SQL))).one()
    finally:
        await session.execute(text(f"PRAGMA busy_timeout={int(busy_timeout or 0)}"))
    if row[0]:
        logger.debug(
            "WAL checkpoint after delete was busy; deleted frames stay in -wal until the next purge"
        )
        return False
    return True


async def run_pending_fts_purge(session: AsyncSession) -> None:
    """Run the purge scheduled by a committed delete, before *session* closes.

    Called by the owner of the commit after the commit succeeded. Merges the FTS5
    segments first, then truncates the WAL so the merge's frames and the original
    ``INSERT`` frames both leave ``-wal``. Does nothing when no delete scheduled a
    purge on *session* (every non-delete write, Postgres sessions, rolled-back deletes).
    """
    info = getattr(session, "info", None)
    if not isinstance(info, dict) or not info.pop(_PENDING_PURGE_KEY, False):
        return
    if not is_sqlite_session(session):
        return
    await optimize_fts_index(session)
    # The checkpoint has to see the merge's committed pages; an uncommitted merge
    # would leave its own frames behind the truncation point.
    await session.commit()
    await checkpoint_sqlite_wal(session)
    await session.commit()


async def commit_with_fts_purge(session: AsyncSession) -> None:
    """Commit *session*, then run any FTS5 purge its delete scheduled (#2405).

    For callers that commit a delete they own explicitly instead of through
    ``db.scoped_session`` or ``accepted_note_transaction``.
    """
    await session.commit()
    await run_pending_fts_purge(session)
