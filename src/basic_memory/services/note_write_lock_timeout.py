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

import asyncio
import math
import re
from typing import Any

from loguru import logger
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# PostgreSQL's lock_not_available, raised when lock_timeout fires.
LOCK_NOT_AVAILABLE_SQLSTATE = "55P03"

NOTE_WRITE_LOCK_TIMEOUT_EVENT = "note write lock timeout"
NOTE_WRITE_LOCK_TIMEOUT_DIAGNOSTIC_FAILED_EVENT = "note write lock timeout diagnostic failed"
NOTE_WRITE_LOCK_TIMEOUT_MESSAGE = "The project is busy with another change. Retry the write."
NOTE_WRITE_RETRY_AFTER_SECONDS = 2

# The diagnostic must never become a second long wait. The wall-clock budget
# covers connection checkout and the query, and keeps the caller's 503 within
# the lock timeout plus 2 s. The server-side statement timeout matches it, so
# PostgreSQL also stops the query if the client's cancel is lost.
LOCK_HOLDER_DIAGNOSTIC_BUDGET_SECONDS = 1.5
LOCK_HOLDER_QUERY_TIMEOUT = "1500ms"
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

# A dollar-quote delimiter: $$ or $tag$, where a tag is an identifier with no $.
_DOLLAR_QUOTE_DELIMITER = re.compile(
    r"\$(?:[A-Za-z_\x80-\U0010ffff][A-Za-z_0-9\x80-\U0010ffff]*)?\$"
)


def _is_identifier_char(char: str) -> bool:
    """Whether a character can continue a PostgreSQL identifier or keyword."""
    return char.isalnum() or char in "_$" or ord(char) >= 0x80


def _end_of_quoted_string(query: str, start: int, *, backslash_escapes: bool) -> int:
    """The index just past the single-quoted literal opening at ``start``.

    ``''`` is a quote inside any literal. In an escape string (``E'...'``) a
    backslash also escapes the next character, so ``\\'`` does not close it.
    An unterminated literal runs to the end of the text.
    """
    index = start + 1
    while index < len(query):
        char = query[index]
        if backslash_escapes and char == "\\":
            index += 2
        elif char == "'":
            if query.startswith("'", index + 1):
                index += 2
            else:
                return index + 1
        else:
            index += 1
    return len(query)


def _end_of_block_comment(query: str, start: int) -> int:
    """The index just past the block comment opening at ``start``; they nest."""
    depth = 0
    index = start
    while index < len(query):
        if query.startswith("/*", index):
            depth += 1
            index += 2
        elif query.startswith("*/", index):
            depth -= 1
            index += 2
            if depth == 0:
                return index
        else:
            index += 1
    return len(query)


def _end_of_quoted_identifier(query: str, start: int) -> int:
    """The index just past the double-quoted identifier opening at ``start``."""
    index = start + 1
    while index < len(query):
        if query[index] == '"':
            if query.startswith('"', index + 1):
                index += 2
            else:
                return index + 1
        else:
            index += 1
    return len(query)


def redact_query_text(query: str | None) -> str | None:
    """Replace quoted literals with ``?`` and keep the first 200 characters.

    This scans the text the way PostgreSQL's lexer does, so a quote character
    inside a comment or a quoted identifier cannot shift which text is treated
    as a literal. It redacts standard (``'...'``), escape (``E'...'``) and
    dollar-quoted (``$$...$$``, ``$tag$...$tag$``) literals. A tagged literal
    ends only at the same tag. An unterminated literal, as left by
    pg_stat_activity's own truncation, runs to the end of the text.

    Literals are replaced before truncating, so a cut can never expose part of
    one.
    """
    if query is None:
        return None
    parts: list[str] = []
    copied_up_to = 0
    index = 0
    length = len(query)
    while index < length:
        char = query[index]
        previous = query[index - 1] if index > 0 else ""
        if query.startswith("--", index):
            newline = query.find("\n", index)
            index = length if newline == -1 else newline + 1
        elif query.startswith("/*", index):
            index = _end_of_block_comment(query, index)
        elif char == '"':
            index = _end_of_quoted_identifier(query, index)
        elif char == "'":
            # E'...' is an escape string only when the E starts a token: in
            # date'...' the e ends a type name, and the literal is standard.
            backslash_escapes = previous in ("E", "e") and (
                index < 2 or not _is_identifier_char(query[index - 2])
            )
            end = _end_of_quoted_string(query, index, backslash_escapes=backslash_escapes)
            parts.append(query[copied_up_to:index])
            parts.append("?")
            copied_up_to = index = end
        elif char == "$" and not (previous and _is_identifier_char(previous)):
            # A $ that continues an identifier (foo$bar) or is a bind parameter
            # ($1) does not open a dollar-quoted literal.
            opening = _DOLLAR_QUOTE_DELIMITER.match(query, index)
            if opening is None:
                index += 1
                continue
            closing = query.find(opening.group(), opening.end())
            end = length if closing == -1 else closing + len(opening.group())
            parts.append(query[copied_up_to:index])
            parts.append("?")
            copied_up_to = index = end
        elif _is_identifier_char(char):
            # Skip the whole identifier, so a $ inside it is never read as a
            # dollar-quote opening.
            index += 1
            while index < length and _is_identifier_char(query[index]):
                index += 1
        else:
            index += 1
    parts.append(query[copied_up_to:])
    return "".join(parts)[:LOCK_HOLDER_QUERY_CHARS]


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
    context = {
        "project_external_id": project_external_id,
        "mutation_kind": mutation_kind,
        "lock_timeout_seconds": lock_timeout_seconds,
    }
    try:
        # The whole diagnostic, connection checkout included, shares one
        # wall-clock budget. Under contention the pool can make a checkout wait
        # far longer than any statement, and the caller's 503 waits on this.
        async with asyncio.timeout(LOCK_HOLDER_DIAGNOSTIC_BUDGET_SECONDS):
            holders = await load_note_write_lock_holders(
                session_maker, min_age_seconds=lock_timeout_seconds
            )
    except Exception as error:
        # Loguru is the one export path: Basic Memory and its hosted runtime
        # both forward Loguru records to Logfire, where the bound fields become
        # attributes. A second, direct Logfire call would export a duplicate.
        logger.bind(**context, error_type=type(error).__name__, error=str(error)).opt(
            exception=error
        ).warning(NOTE_WRITE_LOCK_TIMEOUT_DIAGNOSTIC_FAILED_EVENT)
        return
    logger.bind(**context, holder_count=len(holders), holders=holders).warning(
        NOTE_WRITE_LOCK_TIMEOUT_EVENT
    )
