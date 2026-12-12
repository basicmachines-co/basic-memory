"""Committed journal rows reach the note change feed; rolled-back ones never do (#2244)."""

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import anyio
import pytest
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory.read_cache import (
    ReadCacheChange,
    ReadCacheInvalidationStatus,
    invalidate_recorded_change,
)
from basic_memory.runtime.note_change_feed import (
    holding_note_changes,
    open_note_change_feed,
    stash_note_changes,
)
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


async def commit_rows(session_maker: async_sessionmaker[AsyncSession], *positions: int) -> None:
    async with session_maker() as session:
        stash_note_changes(session, [change_at(position) for position in positions])
        await session.commit()


@pytest.mark.asyncio
async def test_a_hold_hands_over_its_commits_only_when_it_exits(
    session_maker: async_sessionmaker[AsyncSession],
):
    async with open_note_change_feed() as batches, batches:
        with holding_note_changes():
            await commit_rows(session_maker, 1)
            # A nested hold leaves the hand-over to the outer one.
            with holding_note_changes():
                await commit_rows(session_maker, 2)
            with pytest.raises(anyio.WouldBlock):
                batches.receive_nowait()

        received = [batches.receive_nowait(), batches.receive_nowait()]
        assert [[change.partition_position for change in batch] for batch in received] == [
            [1],
            [2],
        ]


@pytest.mark.asyncio
async def test_a_hold_hands_over_its_commits_when_the_block_fails(
    session_maker: async_sessionmaker[AsyncSession],
):
    async with open_note_change_feed() as batches, batches:
        with pytest.raises(RuntimeError, match="after commit"):
            with holding_note_changes():
                await commit_rows(session_maker, 1)
                raise RuntimeError("after commit")

        assert [change.partition_position for change in batches.receive_nowait()] == [1]


@pytest.mark.asyncio
async def test_a_commit_after_its_hold_closed_goes_out_at_once(
    session_maker: async_sessionmaker[AsyncSession],
):
    async with open_note_change_feed() as batches, batches:
        # A child task copies the context, and the hold with it, then commits after
        # the hold has exited.
        hold_closed = anyio.Event()
        async with anyio.create_task_group() as tg:
            with holding_note_changes():

                async def commit_later() -> None:
                    await hold_closed.wait()
                    await commit_rows(session_maker, 1)

                tg.start_soon(commit_later)
            hold_closed.set()

        assert [change.partition_position for change in batches.receive_nowait()] == [1]


@dataclass
class RecordingInvalidator:
    """Notes, at each retire, how many batches the feed had already received."""

    batches: Any
    received_at_retire: list[int] = field(default_factory=list)

    async def invalidate(
        self, project_id: str, change: ReadCacheChange
    ) -> ReadCacheInvalidationStatus:
        self.received_at_retire.append(self.batches.statistics().current_buffer_used)
        return ReadCacheInvalidationStatus.invalidated

    async def invalidate_project(self, project_id: str) -> ReadCacheInvalidationStatus:
        raise NotImplementedError  # pragma: no cover


@pytest.mark.asyncio
async def test_a_recorded_change_is_retired_before_its_rows_are_handed_over(
    session_maker: async_sessionmaker[AsyncSession],
):
    async with open_note_change_feed() as batches, batches:
        cache = RecordingInvalidator(batches)
        async with invalidate_recorded_change(cache, "project-1") as recorder:
            await commit_rows(session_maker, 1)
            recorder.record(ReadCacheChange.search_index())

        assert cache.received_at_retire == [0]
        assert [change.partition_position for change in batches.receive_nowait()] == [1]
