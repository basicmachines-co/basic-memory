"""Unit rules for bounding a note write's lock waits.

The behaviour against a real held lock is pinned in
``tests/api/v2/test_note_write_lock_timeout.py``. These tests pin the pieces that
need no database: which statement is issued and when, which error counts as a
lock timeout, how query text is redacted, and how the limit is configured.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.config import BasicMemoryConfig
from basic_memory.config_models import (
    DEFAULT_NOTE_WRITE_LOCK_TIMEOUT_SECONDS,
    note_write_lock_timeout_seconds_from_environment,
)
from basic_memory.services.note_content_writes import NoteContentMutationService
from basic_memory.services.note_write_lock_timeout import (
    is_lock_not_available,
    redact_query_text,
    set_note_write_lock_timeout,
)

ENV_NAME = "BASIC_MEMORY_NOTE_WRITE_LOCK_TIMEOUT_SECONDS"


class RecordingSession:
    def __init__(self, dialect: str) -> None:
        self.dialect = dialect
        self.statements: list[str] = []

    def get_bind(self) -> SimpleNamespace:
        return SimpleNamespace(dialect=SimpleNamespace(name=self.dialect))

    async def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (10, "SET LOCAL lock_timeout = '10000ms'"),
        (0.5, "SET LOCAL lock_timeout = '500ms'"),
        # Rounded up, so a tiny positive limit never becomes 0 (no limit).
        (0.0001, "SET LOCAL lock_timeout = '1ms'"),
        (1.2345, "SET LOCAL lock_timeout = '1235ms'"),
    ],
)
async def test_postgres_sets_a_transaction_scoped_lock_timeout(
    seconds: float, expected: str
) -> None:
    session = RecordingSession("postgresql")
    await set_note_write_lock_timeout(cast(AsyncSession, session), seconds)
    assert session.statements == [expected]


@pytest.mark.asyncio
async def test_zero_lock_timeout_issues_nothing() -> None:
    session = RecordingSession("postgresql")
    await set_note_write_lock_timeout(cast(AsyncSession, session), 0)
    assert session.statements == []


@pytest.mark.asyncio
async def test_sqlite_issues_nothing() -> None:
    session = RecordingSession("sqlite")
    await set_note_write_lock_timeout(cast(AsyncSession, session), 10)
    assert session.statements == []


class AdaptedError(Exception):
    """Stands in for SQLAlchemy's asyncpg adapter error, which carries sqlstate."""

    def __init__(self, sqlstate: str | None) -> None:
        super().__init__("adapted")
        self.sqlstate = sqlstate


class PsycopgStyleError(Exception):
    def __init__(self, pgcode: str) -> None:
        super().__init__("psycopg")
        self.pgcode = pgcode


def _dbapi_error(orig: BaseException) -> DBAPIError:
    return OperationalError("UPDATE project ...", {}, orig)


def test_lock_not_available_is_recognised_by_sqlstate() -> None:
    assert is_lock_not_available(_dbapi_error(AdaptedError("55P03")))
    assert is_lock_not_available(_dbapi_error(PsycopgStyleError("55P03")))


def test_lock_not_available_is_recognised_on_the_driver_cause() -> None:
    adapted = AdaptedError(None)
    adapted.__cause__ = AdaptedError("55P03")
    assert is_lock_not_available(_dbapi_error(adapted))


@pytest.mark.parametrize(
    "sqlstate",
    [
        "57014",  # statement_timeout: a different limit, not this one
        "40P01",  # deadlock
        None,
    ],
)
def test_other_database_errors_are_not_lock_timeouts(sqlstate: str | None) -> None:
    assert not is_lock_not_available(_dbapi_error(AdaptedError(sqlstate)))


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            "UPDATE note SET title = 'secret plan' WHERE id = 7",
            "UPDATE note SET title = ? WHERE id = 7",
        ),
        ("SELECT 'it''s' , E'x\\ny'", "SELECT ? , E?"),
        ("SELECT $$dollar secret$$, $tag$tagged secret$tag$", "SELECT ?, ?"),
        # pg_stat_activity truncates long queries, which can cut a literal open.
        ("INSERT INTO note VALUES ('unterminated secr", "INSERT INTO note VALUES (?"),
        # Bind parameters are not literals.
        ("UPDATE project SET partition_position=$1 WHERE id = $2", None),
        (None, None),
    ],
)
def test_query_text_loses_its_literals(query: str | None, expected: str | None) -> None:
    assert redact_query_text(query) == (query if expected is None else expected)


def test_query_text_is_cut_to_200_characters_after_redaction() -> None:
    literal = "x" * 500
    redacted = redact_query_text(f"SELECT '{literal}', " + "y" * 300)
    assert redacted is not None
    assert len(redacted) == 200
    assert redacted.startswith("SELECT ?, yyy")
    assert "x" not in redacted


def test_config_defaults_to_ten_seconds() -> None:
    assert BasicMemoryConfig().note_write_lock_timeout_seconds == 10


def test_config_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_NAME, "0")
    assert BasicMemoryConfig().note_write_lock_timeout_seconds == 0


@pytest.mark.parametrize("value", [-1, float("inf"), float("nan")])
def test_config_refuses_a_negative_or_unbounded_value(value: float) -> None:
    with pytest.raises(ValidationError):
        BasicMemoryConfig(note_write_lock_timeout_seconds=value)


def test_environment_reader_defaults_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(ENV_NAME, raising=False)
    assert note_write_lock_timeout_seconds_from_environment() == (
        DEFAULT_NOTE_WRITE_LOCK_TIMEOUT_SECONDS
    )


def test_environment_reader_parses_and_validates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_NAME, "2.5")
    assert note_write_lock_timeout_seconds_from_environment() == 2.5
    monkeypatch.setenv(ENV_NAME, "-3")
    with pytest.raises(ValidationError):
        note_write_lock_timeout_seconds_from_environment()


def test_service_takes_the_environment_limit_when_none_is_passed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A host that builds the service without its config can still turn it off."""
    monkeypatch.setenv(ENV_NAME, "0")
    from_env = NoteContentMutationService(
        session_maker=cast(Any, object()), mutation_dependencies=cast(Any, object())
    )
    explicit = NoteContentMutationService(
        session_maker=cast(Any, object()),
        mutation_dependencies=cast(Any, object()),
        lock_timeout_seconds=3,
    )
    assert from_env.lock_timeout_seconds == 0
    assert explicit.lock_timeout_seconds == 3
