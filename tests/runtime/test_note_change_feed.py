"""Committed journal rows reach the note change feed; rolled-back ones never do (#2244)."""

from datetime import UTC, datetime
from typing import Any

import anyio
import pytest
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory.runtime.note_change_feed import open_note_change_feed, stash_note_changes
from basic_memory.runtime.project_partition import (
    RuntimeAcceptedProjectNoteChange,
    RuntimeProjectNoteOperation,
)


def change_at(position: int) -> RuntimeAcceptedProjectNoteChange:
    return RuntimeAcceptedProjectNoteChange(
        project_id=1,
        project_external_id="project-1",
        partition_position=position,
        entity_id=1,
        note_external_id="note-1",
        permalink="notes/n",
        title="N",
        operation=RuntimeProjectNoteOperation.updated,
        file_path="notes/n.md",
        accepted_at=datetime(2026, 12, 7, tzinfo=UTC),
        source="api",
    )


@pytest.mark.asyncio
async def test_a_commit_hands_over_its_rows_and_a_rollback_drops_them(
    session_maker: async_sessionmaker[AsyncSession],
):
    async with open_note_change_feed() as batches, batches:
        async with session_maker() as session:
            # The repository stashes rows after its INSERT, inside a transaction.
            await session.execute(text("SELECT 1"))
            stash_note_changes(session, [change_at(1)])
            await session.rollback()
            stash_note_changes(session, [change_at(2), change_at(3)])
            stash_note_changes(session, [])
            await session.commit()

        with anyio.fail_after(1):
            batch = await batches.receive()
        assert [change.partition_position for change in batch] == [2, 3]
        # The rolled-back row never arrives.
        with pytest.raises(anyio.WouldBlock):
            batches.receive_nowait()


@pytest.mark.asyncio
async def test_a_commit_with_no_feed_open_forgets_its_rows(
    session_maker: async_sessionmaker[AsyncSession],
):
    async with session_maker() as session:
        stash_note_changes(session, [change_at(1)])
        await session.commit()
        assert session.info == {}


@pytest.mark.asyncio
async def test_a_full_feed_drops_the_batch_and_the_commit_still_succeeds(
    session_maker: async_sessionmaker[AsyncSession],
):
    warnings: list[Any] = []
    sink = logger.add(lambda message: warnings.append(message.record), level="WARNING")
    try:
        # No buffer and no reader waiting: the feed cannot take anything.
        async with open_note_change_feed(max_pending_batches=0) as batches, batches:
            async with session_maker() as session:
                stash_note_changes(session, [change_at(4)])
                await session.commit()
    finally:
        logger.remove(sink)

    [warning] = warnings
    assert warning["extra"]["positions"] == [4]


@pytest.mark.asyncio
async def test_one_feed_per_process():
    async with open_note_change_feed() as batches, batches:
        with pytest.raises(RuntimeError, match="already open"):
            async with open_note_change_feed():
                pass  # pragma: no cover
