"""A note write gives up waiting on a held lock and answers a retryable 503.

Every accepted note change claims its project's next change-journal position with
an ``UPDATE project ... RETURNING``, so a transaction that stalls after that claim
makes every other write to the project wait on the project row. Without a limit
the wait lasted until asyncpg's 32 s client timeout and failed with a bare
``TimeoutError``. Each write's accept transaction now sets a ``lock_timeout`` on
PostgreSQL, so the wait ends at the configured limit with a 503 the caller can
retry, and a warning names the long-running transactions that may hold the lock.

Each Postgres test holds a lock from a second session, the way a stalled writer
would, and writes through the v2 knowledge API.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any, cast

import pytest
from httpx import AsyncClient, Response
from logfire.testing import CaptureLogfire, capfire as capfire
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import basic_memory.services.note_write_lock_timeout as note_write_lock_timeout
from basic_memory.config import BasicMemoryConfig
from basic_memory.models import Project
from basic_memory.read_cache import ReadCacheChange
from basic_memory.services.note_content_writes import NoteContentMutationService

# Small, so a test that waits it out stays fast; the production default is 10 s.
LOCK_TIMEOUT_SECONDS = 0.5
# The criterion: the 503 arrives within the lock timeout plus 2 s.
FAIL_FAST_BUDGET_SECONDS = LOCK_TIMEOUT_SECONDS + 2
# A write the limit fails to bound must fail the test, not hang it.
REQUEST_GUARD_SECONDS = 15

LOCK_TIMEOUT_EVENT = "note write lock timeout"
DIAGNOSTIC_FAILED_EVENT = "note write lock timeout diagnostic failed"

# A stalled writer holds the project row through its journal-position claim, an
# UPDATE of a non-key column. That lock blocks the next claim but, unlike
# SELECT ... FOR UPDATE, not the foreign-key checks of unrelated entity updates.
HOLD_PROJECT_ROW = text(
    "UPDATE project SET partition_position = partition_position + 1 "
    "WHERE id = :project_id RETURNING id"
)
HOLD_NOTE_CONTENT_ROW = text(
    """
    SELECT note_content.entity_id
    FROM note_content
    JOIN entity ON entity.id = note_content.entity_id
    WHERE entity.external_id = :external_id
    FOR UPDATE OF note_content
    """
)


@pytest.fixture
def require_postgres(db_backend: str) -> None:
    if db_backend != "postgres":
        pytest.skip("lock_timeout is PostgreSQL-only; set BASIC_MEMORY_TEST_POSTGRES=1")


def postgres_only[T](test: T) -> T:
    """Mark a test as needing PostgreSQL, and skip it on the SQLite backend."""
    return cast(T, pytest.mark.postgres(pytest.mark.usefixtures("require_postgres")(test)))


@pytest.fixture(autouse=True)
def forward_loguru_to_logfire(loguru_to_logfire: None) -> None:
    """The warnings reach Logfire through Loguru, as in a deployed process."""


@pytest.fixture
def lock_timeout(app_config: BasicMemoryConfig) -> BasicMemoryConfig:
    """Give the API's note writes a small lock timeout."""
    app_config.note_write_lock_timeout_seconds = LOCK_TIMEOUT_SECONDS
    return app_config


@asynccontextmanager
async def held_row(
    session_maker: async_sessionmaker[AsyncSession],
    statement: Any,
    params: dict[str, Any],
) -> AsyncIterator[int]:
    """Hold a row lock in an open transaction, as a stalled writer would.

    Yields the holding session's backend pid. The transaction rolls back on exit.
    """
    async with session_maker() as session:
        try:
            pid = (await session.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            held = (await session.execute(statement, params)).all()
            assert held, "the lock target row must exist"
            yield int(pid)
        finally:
            await session.rollback()


async def timed(request: Awaitable[Response]) -> tuple[Response, float]:
    started = time.monotonic()
    response = await asyncio.wait_for(request, timeout=REQUEST_GUARD_SECONDS)
    return response, time.monotonic() - started


async def create_note(client: AsyncClient, v2_project_url: str, title: str) -> dict[str, Any]:
    created = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": title, "directory": "notes", "content": f"# {title}\n\nFirst"},
        params={"fast": False},
    )
    assert created.status_code == 202, created.text
    return created.json()


def lock_timeout_events(capfire: CaptureLogfire, name: str) -> list[dict[str, Any]]:
    return [span for span in capfire.exporter.exported_spans_as_dict() if span["name"] == name]


def holders_of(record: dict[str, Any]) -> list[dict[str, Any]]:
    holders = record["attributes"]["holders"]
    return json.loads(holders) if isinstance(holders, str) else holders


def assert_retryable_503(response: Response, elapsed: float) -> None:
    assert response.status_code == 503, response.text
    assert response.json()["detail"] == {
        "message": "The project is busy with another change. Retry the write.",
        "retryable": True,
        "retry_after_seconds": 2,
    }
    assert LOCK_TIMEOUT_SECONDS <= elapsed < FAIL_FAST_BUDGET_SECONDS, elapsed


type WriteCall = Callable[[AsyncClient, str, str], Awaitable[Response]]


async def create_write(client: AsyncClient, url: str, external_id: str) -> Response:
    return await client.post(
        f"{url}/knowledge/entities",
        json={"title": "Another", "directory": "notes", "content": "# Another"},
        params={"fast": False},
    )


async def update_write(client: AsyncClient, url: str, external_id: str) -> Response:
    return await client.put(
        f"{url}/knowledge/entities/{external_id}",
        json={"title": "Busy", "directory": "notes", "content": "# Busy\n\nReplaced"},
        params={"fast": False},
    )


async def edit_write(client: AsyncClient, url: str, external_id: str) -> Response:
    return await client.patch(
        f"{url}/knowledge/entities/{external_id}",
        json={"operation": "append", "content": "Appended"},
        params={"fast": False},
    )


async def move_write(client: AsyncClient, url: str, external_id: str) -> Response:
    return await client.put(
        f"{url}/knowledge/entities/{external_id}/move",
        json={"destination_path": "moved/Busy.md"},
        params={"fast": False},
    )


async def delete_write(client: AsyncClient, url: str, external_id: str) -> Response:
    return await client.delete(f"{url}/knowledge/entities/{external_id}")


WRITES: dict[str, WriteCall] = {
    "create": create_write,
    "update": update_write,
    "edit": edit_write,
    "move": move_write,
    "delete": delete_write,
}


@postgres_only
@pytest.mark.asyncio
@pytest.mark.parametrize("mutation_kind", list(WRITES))
async def test_write_behind_a_held_project_row_fails_fast_with_a_retryable_503(
    client: AsyncClient,
    v2_project_url: str,
    test_project: Project,
    session_maker: async_sessionmaker[AsyncSession],
    lock_timeout: BasicMemoryConfig,
    capfire: CaptureLogfire,
    mutation_kind: str,
) -> None:
    note = await create_note(client, v2_project_url, "Busy")
    capfire.exporter.clear()

    async with held_row(session_maker, HOLD_PROJECT_ROW, {"project_id": test_project.id}) as pid:
        response, elapsed = await timed(
            WRITES[mutation_kind](client, v2_project_url, note["external_id"])
        )

    assert_retryable_503(response, elapsed)

    [warning] = lock_timeout_events(capfire, LOCK_TIMEOUT_EVENT)
    attributes = warning["attributes"]
    assert attributes["mutation_kind"] == mutation_kind
    assert attributes["project_external_id"] == test_project.external_id
    assert attributes["lock_timeout_seconds"] == LOCK_TIMEOUT_SECONDS
    holder = next(holder for holder in holders_of(warning) if holder["pid"] == pid)
    assert holder["state"] == "idle in transaction"
    assert holder["transaction_age_seconds"] >= LOCK_TIMEOUT_SECONDS
    assert holder["query"].startswith("UPDATE project SET partition_position")

    # The refused write left the note as it was.
    current = await client.get(f"{v2_project_url}/knowledge/entities/{note['external_id']}")
    assert current.status_code == 200, current.text
    assert current.json()["file_path"] == note["file_path"]


@postgres_only
@pytest.mark.asyncio
async def test_write_behind_a_held_note_content_row_fails_fast_with_a_retryable_503(
    client: AsyncClient,
    v2_project_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    lock_timeout: BasicMemoryConfig,
    capfire: CaptureLogfire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = await create_note(client, v2_project_url, "Busy")
    capfire.exporter.clear()

    # The local API re-reads the note's file before an edit, in transactions of its
    # own that lock the same row; a hosted runtime with no file to re-read skips
    # that step. Skip it here too, so the wait under test is the accept
    # transaction's own lock on the note's content row.
    async def no_freshening(self: object, **_: object) -> ReadCacheChange:
        return ReadCacheChange()

    monkeypatch.setattr(NoteContentMutationService, "freshen_existing_note_content", no_freshening)

    async with held_row(
        session_maker, HOLD_NOTE_CONTENT_ROW, {"external_id": note["external_id"]}
    ) as pid:
        response, elapsed = await timed(edit_write(client, v2_project_url, note["external_id"]))

    assert_retryable_503(response, elapsed)
    [warning] = lock_timeout_events(capfire, LOCK_TIMEOUT_EVENT)
    assert any(holder["pid"] == pid for holder in holders_of(warning))


@postgres_only
@pytest.mark.asyncio
async def test_write_that_waits_less_than_the_lock_timeout_succeeds(
    client: AsyncClient,
    v2_project_url: str,
    test_project: Project,
    session_maker: async_sessionmaker[AsyncSession],
    app_config: BasicMemoryConfig,
    capfire: CaptureLogfire,
) -> None:
    app_config.note_write_lock_timeout_seconds = 5
    note = await create_note(client, v2_project_url, "Busy")
    capfire.exporter.clear()

    async with held_row(session_maker, HOLD_PROJECT_ROW, {"project_id": test_project.id}):
        write = asyncio.create_task(edit_write(client, v2_project_url, note["external_id"]))
        # Let the write reach the lock and wait on it, then release.
        await asyncio.sleep(0.5)
        assert not write.done()

    response = await asyncio.wait_for(write, timeout=REQUEST_GUARD_SECONDS)
    assert response.status_code == 202, response.text
    assert lock_timeout_events(capfire, LOCK_TIMEOUT_EVENT) == []


@postgres_only
@pytest.mark.asyncio
async def test_zero_lock_timeout_waits_for_the_holder_as_before(
    client: AsyncClient,
    v2_project_url: str,
    test_project: Project,
    session_maker: async_sessionmaker[AsyncSession],
    app_config: BasicMemoryConfig,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    app_config.note_write_lock_timeout_seconds = 0
    note = await create_note(client, v2_project_url, "Busy")

    with recorded_statements(engine_factory[0]) as statements:
        async with held_row(session_maker, HOLD_PROJECT_ROW, {"project_id": test_project.id}):
            write = asyncio.create_task(edit_write(client, v2_project_url, note["external_id"]))
            # Longer than the small timeout the other tests use: no limit applies.
            await asyncio.sleep(LOCK_TIMEOUT_SECONDS * 3)
            assert not write.done()
        response = await asyncio.wait_for(write, timeout=REQUEST_GUARD_SECONDS)

    assert response.status_code == 202, response.text
    assert not any("lock_timeout" in statement for statement in statements)


@postgres_only
@pytest.mark.asyncio
async def test_failed_diagnostic_still_answers_the_retryable_503(
    client: AsyncClient,
    v2_project_url: str,
    test_project: Project,
    session_maker: async_sessionmaker[AsyncSession],
    lock_timeout: BasicMemoryConfig,
    capfire: CaptureLogfire,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        note_write_lock_timeout,
        "LOCK_HOLDER_QUERY",
        text("SELECT * FROM table_that_does_not_exist"),
    )
    note = await create_note(client, v2_project_url, "Busy")
    capfire.exporter.clear()

    async with held_row(session_maker, HOLD_PROJECT_ROW, {"project_id": test_project.id}):
        response, elapsed = await timed(edit_write(client, v2_project_url, note["external_id"]))

    assert_retryable_503(response, elapsed)
    assert lock_timeout_events(capfire, LOCK_TIMEOUT_EVENT) == []
    [failure] = lock_timeout_events(capfire, DIAGNOSTIC_FAILED_EVENT)
    assert failure["attributes"]["mutation_kind"] == "edit"
    assert failure["attributes"]["error_type"] == "ProgrammingError"


@pytest.mark.asyncio
async def test_lock_timeout_is_set_only_on_postgres(
    client: AsyncClient,
    v2_project_url: str,
    lock_timeout: BasicMemoryConfig,
    db_backend: str,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """SQLite has no lock_timeout, so its writes issue no SET LOCAL at all."""
    with recorded_statements(engine_factory[0]) as statements:
        note = await create_note(client, v2_project_url, "Plain")
        edited = await edit_write(client, v2_project_url, note["external_id"])
    assert edited.status_code == 202, edited.text

    set_local = [statement for statement in statements if "SET LOCAL" in statement]
    if db_backend == "postgres":
        # One for the create's accept transaction and one for the edit's.
        assert set_local.count("SET LOCAL lock_timeout = '500ms'") == 2, set_local
    else:
        assert set_local == []


class recorded_statements:
    """Record every SQL statement an engine sends while the block runs."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine.sync_engine
        self.statements: list[str] = []

    def _record(self, conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        self.statements.append(statement)

    def __enter__(self) -> list[str]:
        event.listen(self._engine, "before_cursor_execute", self._record)
        return self.statements

    def __exit__(self, *exc: object) -> None:
        event.remove(self._engine, "before_cursor_execute", self._record)
