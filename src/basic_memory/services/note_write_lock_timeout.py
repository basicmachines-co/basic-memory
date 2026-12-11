"""Fail an accepted note write fast when it waits too long on a database lock.

Every accepted note change claims its project's next change-journal position
with an ``UPDATE project ... RETURNING``, so it holds the project row until it
commits. A writer that stalls after its claim makes every other write to that
project wait. Without a limit the wait lasts until a client or server timeout
fires, and nothing records who held the lock.

This module supplies the three pieces of the fix:

- ``set_note_write_lock_timeout`` bounds the wait with a transaction-scoped
  ``lock_timeout`` on PostgreSQL. ``SET LOCAL`` lasts only for the transaction,
  so it is safe behind a transaction-pooling proxy such as PgBouncer.
- ``is_lock_not_available`` recognises the error PostgreSQL raises when that
  limit fires (SQLSTATE 55P03).
- ``log_note_write_lock_holders`` logs the database's long-running transactions,
  so the holder can be found after the fact.
"""

from __future__ import annotations

import math
import re
from typing import Any

import logfire
from loguru import logger
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# PostgreSQL's lock_not_available, raised when lock_timeout fires.
LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"

NOTE_WRITE_LOCK_TIMEOUT_EVENT = "note write lock timeout"
NOTE_WRITE_LOCK_TIMEOUT_MESSAGE = "The project is busy with another change. Retry the write."
NOTE_WRITE_RETRY_AFTER_SECONDS = 2

# The diagnostic must never become a second long wait.
LOCK_HOLDER_QUERY_TIMEOUT = "2s"
LOCK_HOLDER_LIMIT = 5
LOCK_HOLDER_QUERY_CHARS = 200

# Transactions in this database, other than the diagnostic's own, that began at
# least `min_age_seconds` ago. Any transaction that held the lock for the whole
# lock timeout is in this list by definition, so no pg_blocking_pids call is
# needed (it would only work while the write was still waiting).
LOCK_HOLDER_QUERY = text(
    """
    SELECT
        pid,
        state,
        wait_event_type,
        wait_event,
        application_name,
        EXTRACT(EPOCH FROM (clock_timestamp() - xact_start))::float8
            AS transaction_age_seconds,
        query
    FROM pg_stat_activity
    WHERE datname = current_database()
      AND pid <> pg_backend_pid()
      AND xact_start IS NOT NULL
      AND xact_start <= clock_timestamp() - make_interval(secs => :min_age_seconds)
    ORDER BY xact_start
    LIMIT :limit
    """
)

# A single-quoted literal ('' escapes a quote, E'' strings included), or a
# dollar-quoted one ($$...$$ or $tag$...$tag$). An unterminated literal, as left
# by pg_stat_activity's own truncation, runs to the end of the text.
_QUOTED_LITERAL = re.compile(
    r"'(?:[^']|'')*(?:'|$)|\$(?P<tag>[A-Za-z_][A-Za-z_0-9]*)?\$.*?(?:\$(?P=tag)\$|\$\$|$)",
    re.DOTALL,
)


def redact_query_text(query: str | None) -> str | None:
    """Replace quoted literals with ``?`` and keep the first 200 characters.

    Literals are replaced before truncating, so a cut can never expose part of
    one.
    """
    if query is None:
        return None
    return _QUOTED_LITERAL.sub("?", query)[:LOCK_HOLDER_QUERY_CHARS]


def is_postgres_session(session: AsyncSession) -> bool:
    """Whether the session talks to PostgreSQL."""
    return session.get_bind().dialect.name == "postgresql"


async def set_note_write_lock_timeout(session: AsyncSession, lock_timeout_seconds: float) -> None:
    """Bound every lock wait in the session's current transaction on PostgreSQL.

    A value of 0 or less leaves the wait unbounded, and SQLite has no
    lock_timeout, so both issue nothing.
    """
    if lock_timeout_seconds <= 0 or not is_postgres_session(session):
        return
    # SET cannot take a bind parameter. The value is a validated float rendered
    # as whole milliseconds, never caller text. Round up so a positive timeout
    # never becomes 0, which PostgreSQL reads as no limit.
    milliseconds = max(1, math.ceil(lock_timeout_seconds * 1000))
    await session.execute(text(f"SET LOCAL lock_timeout = '{milliseconds}ms'"))


def is_lock_not_available(error: DBAPIError) -> bool:
    """Whether a database error is PostgreSQL's lock_timeout firing (55P03)."""
    original = error.orig
    for candidate in (original, getattr(original, "__cause__", None)):
        if candidate is None:
            continue
        sqlstate = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if sqlstate == LOCK_NOT_AVAILABLE_SQLSTATE:
            return True
    return False


def note_write_lock_timeout_detail() -> dict[str, str | int | bool | None]:
    """The 503 detail a caller sees when a note write gave up waiting on a lock."""
    return {
        "message": NOTE_WRITE_LOCK_TIMEOUT_MESSAGE,
        "retryable": True,
        "retry_after_seconds": NOTE_WRITE_RETRY_AFTER_SECONDS,
    }


async def load_note_write_lock_holders(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    min_age_seconds: float,
) -> list[dict[str, Any]]:
    """Read the oldest open transactions that began at least ``min_age_seconds`` ago."""
    async with session_maker() as session:
        async with session.begin():
            await session.execute(
                text(f"SET LOCAL statement_timeout = '{LOCK_HOLDER_QUERY_TIMEOUT}'")
            )
            rows = (
                await session.execute(
                    LOCK_HOLDER_QUERY,
                    {"min_age_seconds": min_age_seconds, "limit": LOCK_HOLDER_LIMIT},
                )
            ).mappings()
            return [
                {
                    "pid": row["pid"],
                    "state": row["state"],
                    "wait_event_type": row["wait_event_type"],
                    "wait_event": row["wait_event"],
                    "application_name": row["application_name"],
                    "transaction_age_seconds": round(float(row["transaction_age_seconds"]), 3),
                    "query": redact_query_text(row["query"]),
                }
                for row in rows
            ]


async def log_note_write_lock_holders(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    project_external_id: str,
    mutation_kind: str,
    lock_timeout_seconds: float,
) -> None:
    """Log the transactions that may have held the lock a note write gave up on.

    Best effort: the caller raises its retryable error whatever happens here, so
    a failure is logged and swallowed. Run it after the failed transaction has
    rolled back, on a fresh session, so the write's own locks are gone.
    """
    try:
        holders = await load_note_write_lock_holders(
            session_maker, min_age_seconds=lock_timeout_seconds
        )
    except Exception as error:
        logger.opt(exception=error).warning(
            "Note write lock timeout diagnostic failed: project_external_id={} mutation_kind={}",
            project_external_id,
            mutation_kind,
        )
        logfire.warn(
            "note write lock timeout diagnostic failed",
            project_external_id=project_external_id,
            mutation_kind=mutation_kind,
            lock_timeout_seconds=lock_timeout_seconds,
            error_type=type(error).__name__,
            error=str(error),
        )
        return
    logfire.warn(
        NOTE_WRITE_LOCK_TIMEOUT_EVENT,
        project_external_id=project_external_id,
        mutation_kind=mutation_kind,
        lock_timeout_seconds=lock_timeout_seconds,
        holder_count=len(holders),
        holders=holders,
    )
    logger.warning(
        "Note write gave up waiting on a lock: project_external_id={} mutation_kind={} "
        "lock_timeout_seconds={} holders={}",
        project_external_id,
        mutation_kind,
        lock_timeout_seconds,
        holders,
    )
