"""Maintenance of the SQLite FTS5 index after rows are deleted from it (#2405).

``PRAGMA secure_delete=ON`` (see ``basic_memory.db``) zeroes pages that SQLite frees.
FTS5 is different: deleting a row only adds a tombstone to the segment that holds the
row's tokens, and the tokens themselves stay in ``search_index_data`` until the
segments are merged. Merging them with FTS5's ``optimize`` command removes the
deleted tokens from the database file.

``optimize`` is safe on every SQLite version: the index-corruption bug in SQLite
3.42-3.54 only affects the FTS5 ``secure-delete`` option, which this does not use.
It keeps the on-disk format version unchanged and the index stays searchable while it
runs. Its cost grows with the index size, so callers run it only when a statement
actually deleted rows.
"""

from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: FTS5 command that merges every segment of the index into one.
FTS5_OPTIMIZE_SQL = "INSERT INTO search_index(search_index) VALUES('optimize')"


def is_sqlite_session(session: AsyncSession) -> bool:
    """Whether *session* talks to SQLite (where the ``search_index`` table is FTS5)."""
    bind = session.get_bind()
    dialect = getattr(bind, "dialect", None)
    return getattr(dialect, "name", None) == "sqlite"


def delete_removed_rows(result: object) -> bool:
    """Whether a DELETE result removed at least one row.

    Only a positive driver-reported ``rowcount`` counts. DB-API drivers report
    ``-1`` when the count is unavailable, and test doubles report nothing; in those
    cases the cheap path wins and no merge is attempted.
    """
    rowcount = getattr(result, "rowcount", None)
    return isinstance(rowcount, int) and rowcount > 0


async def optimize_fts_index(session: AsyncSession) -> None:
    """Merge the FTS5 segments so tokens deleted in this transaction leave the file.

    Runs inside the caller's transaction. A failure is logged and never raised: the
    delete has already happened, and a skipped merge only leaves old tokens behind.
    """
    try:
        await session.execute(text(FTS5_OPTIMIZE_SQL))
    except Exception as exc:  # pragma: no cover - FTS5 is always present on SQLite
        logger.debug(f"FTS5 optimize after delete failed: {exc}")
