"""Hand committed journal rows to a publisher, after their transaction commits (#2244).

Every accepted note change takes a row in the project change journal
(`accepted_project_note_change`), written through `ProjectRepository` by the API
mutation runner, the storage index, and folder deletes. MCP Events tells subscribers
about those rows, but only once they are committed, and never by failing the write.

The repository stashes each row it writes in the session's `info`. When the session
commits, a SQLAlchemy `after_commit` listener moves the stashed rows into the installed
feed, a bounded in-process queue; a rollback drops them. A publisher task reads the
feed and emits events. With no feed installed (the CLI, tests that do not subscribe),
committed rows are simply forgotten: the journal stays the record either way.

Invariant: no savepoint wraps a journal write. A row written inside a savepoint that
rolls back while its outer transaction commits would still be handed over.
"""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from loguru import logger
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from basic_memory.runtime.project_partition import RuntimeAcceptedProjectNoteChange

type NoteChangeBatch = tuple[RuntimeAcceptedProjectNoteChange, ...]

_PENDING_KEY = "basic_memory.pending_note_changes"
DEFAULT_MAX_PENDING_BATCHES = 1000

_feed: MemoryObjectSendStream[NoteChangeBatch] | None = None


def stash_note_changes(
    session: AsyncSession, changes: Sequence[RuntimeAcceptedProjectNoteChange]
) -> None:
    """Remember journal rows written in `session`, to hand over when it commits."""
    if changes:
        session.info.setdefault(_PENDING_KEY, []).extend(changes)


@asynccontextmanager
async def open_note_change_feed(
    max_pending_batches: int = DEFAULT_MAX_PENDING_BATCHES,
) -> AsyncIterator[MemoryObjectReceiveStream[NoteChangeBatch]]:
    """Install the process's feed and yield the stream committed batches arrive on.

    The caller owns the receive stream and closes it. Leaving the context uninstalls
    the feed and closes its sending end, so a reader still drains what was queued and
    then sees the stream end.

    One feed per process: a second one while the first is open is a wiring mistake.
    """
    global _feed
    if _feed is not None:
        raise RuntimeError("A note change feed is already open in this process")
    send, receive = anyio.create_memory_object_stream[NoteChangeBatch](max_pending_batches)
    _feed = send
    try:
        yield receive
    finally:
        _feed = None
        send.close()


@event.listens_for(Session, "after_commit")
def _hand_over_committed_changes(session: Session) -> None:
    changes = session.info.pop(_PENDING_KEY, None)
    if not changes or _feed is None:
        return
    # Trigger: the publisher has fallen this far behind, or has stopped.
    # Why: the write has committed; a slow publisher must not block or fail it.
    # Outcome: the batch is dropped and logged. Subscribers see the gap in journal
    #   positions and catch up from the journal.
    try:
        _feed.send_nowait(tuple(changes))
    except (anyio.WouldBlock, anyio.BrokenResourceError, anyio.ClosedResourceError):
        logger.warning(
            "Note change feed did not take committed journal rows; events for them are lost",
            positions=[change.partition_position for change in changes],
        )


@event.listens_for(Session, "after_rollback")
def _drop_rolled_back_changes(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)
