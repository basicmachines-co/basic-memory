"""Unit tests for the per-entity vector chunk advisory lock."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.repository.vector_chunk_locks import (
    entity_vector_chunk_lock_key,
    lock_entity_vector_chunks,
)


def _fake_session(dialect_name: str) -> tuple[Any, list[tuple[str, dict[str, object]]]]:
    executed: list[tuple[str, dict[str, object]]] = []

    async def execute(statement: object, params: dict[str, object] | None = None) -> Any:
        executed.append((str(statement), params or {}))
        return SimpleNamespace()

    session = SimpleNamespace(
        connection=AsyncMock(
            return_value=SimpleNamespace(dialect=SimpleNamespace(name=dialect_name)),
        ),
        execute=execute,
    )
    return session, executed


def test_lock_key_is_stable_per_entity_and_project() -> None:
    key = entity_vector_chunk_lock_key(1, 2)

    assert key == entity_vector_chunk_lock_key(1, 2)
    assert key != entity_vector_chunk_lock_key(1, 3)
    assert key != entity_vector_chunk_lock_key(2, 2)
    assert 0 <= key < 2**63


@pytest.mark.asyncio
async def test_sqlite_issues_no_advisory_lock() -> None:
    session, executed = _fake_session("sqlite")

    await lock_entity_vector_chunks(
        cast(AsyncSession, session),
        project_id=7,
        entity_ids=[3, 5],
    )

    assert executed == []


@pytest.mark.asyncio
async def test_postgres_locks_are_taken_in_ascending_entity_order() -> None:
    session, executed = _fake_session("postgresql")

    await lock_entity_vector_chunks(
        cast(AsyncSession, session),
        project_id=7,
        entity_ids=[9, 3, 5, 3],
    )

    assert [statement for statement, _params in executed] == [
        "SELECT pg_advisory_xact_lock(:lock_key)",
        "SELECT pg_advisory_xact_lock(:lock_key)",
        "SELECT pg_advisory_xact_lock(:lock_key)",
    ]
    assert [params["lock_key"] for _statement, params in executed] == [
        entity_vector_chunk_lock_key(7, 3),
        entity_vector_chunk_lock_key(7, 5),
        entity_vector_chunk_lock_key(7, 9),
    ]


@pytest.mark.asyncio
async def test_async_mock_session_issues_no_advisory_lock() -> None:
    session = AsyncMock()

    await lock_entity_vector_chunks(
        session,
        project_id=7,
        entity_ids=[3],
    )

    session.execute.assert_not_awaited()
