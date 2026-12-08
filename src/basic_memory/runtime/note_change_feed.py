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

A writer that keeps a read cache retires the cached reads a write made stale only
after the commit. An event sent at commit could reach a subscriber whose read still
gets the previous revision from the cache (#2248). Such a writer runs inside
`holding_note_changes()`, which keeps the rows committed in its context and hands them
over when the block exits, after the retire step, whether the block succeeded or not.

Invariant: no savepoint wraps a journal write. A row written inside a savepoint that
rolls back while its outer transaction commits would still be handed over.
"""

from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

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


@dataclass(slots=True)
class _HeldNoteChanges:
    batches: list[NoteChangeBatch] = field(default_factory=list)
    open: bool = True


_held: ContextVar[_HeldNoteChanges | None] = ContextVar(
    "basic_memory_held_note_changes", default=None
)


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


@contextmanager
def holding_note_changes() -> Iterator[None]:
    """Hand over rows committed in this context only when the block exits.

    Wrap a write and the read-cache retire step that follows its commit, so an event
    never reaches a subscriber before a read would return the revision it names. The
    held rows go out even when the block raises: a failed retire retires the whole
    project, and the write committed regardless.

    Inside an open hold this does nothing; the outermost hold hands everything over.
    """
    if _held.get() is not None:
        yield
        return
    held = _HeldNoteChanges()
    token = _held.set(held)
    try:
        yield
    finally:
        _held.reset(token)
        held.open = False
        for batch in held.batches:
            _hand_over(batch)


def _hand_over(batch: NoteChangeBatch) -> None:
    if _feed is None:
        return
    # Trigger: the publisher has fallen this far behind, or has stopped.
    # Why: the write has committed; a slow publisher must not block or fail it.
    # Outcome: the batch is dropped and logged. Subscribers see the gap in journal
    #   positions and catch up from the journal.
    try:
        _feed.send_nowait(batch)
    except (anyio.WouldBlock, anyio.BrokenResourceError, anyio.ClosedResourceError):
        logger.warning(
            "Note change feed did not take committed journal rows; events for them are lost",
            positions=[change.partition_position for change in batch],
        )


@event.listens_for(Session, "after_commit")
def _hand_over_committed_changes(session: Session) -> None:
    changes = session.info.pop(_PENDING_KEY, None)
    if not changes:
        return
    # SQLAlchemy runs this listener in the committing task's context, so a hold the
    # writer opened is visible here. A hold that has closed (a commit from a child
    # task that outlived it) no longer holds anything.
    held = _held.get()
    if held is not None and held.open:
        held.batches.append(tuple(changes))
        return
    _hand_over(tuple(changes))


@event.listens_for(Session, "after_rollback")
def _drop_rolled_back_changes(session: Session) -> None:
    session.info.pop(_PENDING_KEY, None)
