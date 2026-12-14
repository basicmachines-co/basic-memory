"""Runtime-neutral note-content mutation service facade."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, replace
from functools import partial
from types import TracebackType
from typing import Any, Literal, Protocol, assert_never
from uuid import UUID

import logfire
from loguru import logger
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.config_models import note_write_lock_timeout_seconds_from_environment
from basic_memory.file_utils import (
    ParseError,
    has_frontmatter,
    parse_frontmatter,
    remove_frontmatter,
)

from basic_memory.indexing.accepted_note_mutation_runner import (
    ACCEPTED_NOTE_DELETE_SOURCE,
    AcceptedNoteBaseChecksumConflict,
    AcceptedNoteCreateMutation,
    AcceptedNoteDeleteMutation,
    AcceptedNoteEditMutation,
    AcceptedNoteMoveMutation,
    AcceptedNoteMutationActor,
    AcceptedNoteMutationChange,
    AcceptedNoteMutationDependencies,
    AcceptedNoteMutationRejected,
    AcceptedNoteMutationRejection,
    AcceptedNoteMutationResult,
    AcceptedNoteUpdateMutation,
    load_accepted_note_mutation_project,
    resolve_accepted_note_schema_directory,
    run_accepted_note_create,
    run_accepted_note_delete,
    run_accepted_note_edit,
    run_accepted_note_move,
    run_accepted_note_update,
)
from basic_memory.indexing.accepted_note_write_runner import (
    refresh_accepted_note_search_index,
)
from basic_memory.markdown.note_lock import AGENT_WRITER, NoteLockAuthority
from basic_memory.indexing.relation_persistence import (
    RelationGenerationPublication,
    RelationGenerationPublisher,
)
from basic_memory.runtime.note_content import (
    RuntimeAcceptedNoteChange,
    RuntimeNoteContentResponsePayload,
)
from basic_memory.runtime.note_change_feed import holding_note_changes
from basic_memory.runtime.project_partition import RuntimeProjectNoteOperation
from basic_memory.read_cache import (
    ReadCacheChange,
    ReadCacheChangeRecorder,
    ReadCacheInvalidator,
    finish_project_read_cache_invalidation,
    finish_read_cache_invalidation,
)
from basic_memory.services.read_cache_changes import accepted_note_read_cache_change
from basic_memory.services.note_write_lock_timeout import (
    is_lock_not_available,
    log_note_write_lock_holders,
    note_write_lock_timeout_detail,
    set_note_write_lock_timeout,
)
from basic_memory.schemas.base import Entity as EntitySchema
from basic_memory.schemas.request import EditEntityRequest
from basic_memory.indexing.note_content_read_repair_runner import (
    NoteContentReadView,
    note_content_response_payload_from_read_view,
)
from basic_memory.models import Entity
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.repository.note_content_repository import NoteContentRepository
from basic_memory.services.note_write_outcomes import (
    AlreadyExists,
    Created,
    Updated,
    Unchanged,
    TargetMoved,
    Locked,
    Rejected,
    RevisionConflict,
    NoteLocation,
    WriteOutcome,
)

AcceptedNoteChange = RuntimeAcceptedNoteChange[RuntimeNoteContentResponsePayload]
# The dataclass uses slots, so its default lives on instances, not the class.
STALE_BASE_CHECKSUM_MESSAGE = AcceptedNoteBaseChecksumConflict(db_checksum=None).message


type NoteFinishKey = tuple[int, int]
"""The (project_id, entity_id) of the note whose post-commit work is scheduled."""

type DeferredNoteFinish = Callable[[async_sessionmaker[AsyncSession]], Awaitable[None]]
"""One accepted note's post-commit work, run with a session maker its scheduler owns."""


class NoteFinishScheduler(Protocol):
    """Decide when an accepted note's post-commit derived work runs.

    That work is the hot search refresh, the relation publication, the linked-note
    read, and retiring the cached reads they made stale. None of it changes the save's
    response, so a runtime may run it after the response returns. Work for one note
    must run in the order it was scheduled (``key`` names the note), so a scheduler
    that runs it later runs one note's work one item at a time.

    The scheduler passes the work the session maker to use, and keeps it open until
    the work returns: a request-scoped session maker can be gone by then.
    """

    async def schedule_note_finish(self, work: DeferredNoteFinish, *, key: NoteFinishKey) -> None:
        """Run ``work`` now, or queue it and return."""
        ...


class NoteContentMutationFreshener(Protocol):
    """Refresh current runtime file state before mutating an existing note."""

    async def freshen_note_content(
        self,
        *,
        project_external_id: str,
        entity_external_id: str,
    ) -> ReadCacheChange:
        """Converge the note's observed file state; return the reads that made stale."""
        ...


type NoteContentMutationKind = Literal["create", "update", "edit", "move", "delete"]

# A durable record a caller must write with the accepted mutation rather than after it, such
# as the receipt that makes a retried write land once. Running it inside the accept
# transaction is the point: a row written after the commit leaves a window where the change
# landed and its record did not, and a retry of that call applies the change a second time.
type AcceptCompletion = Callable[
    [AsyncSession, NoteContentMutationKind, AcceptedNoteMutationChange], Awaitable[None]
]


@dataclass(frozen=True, slots=True)
class NoteContentMutationActorContext:
    """Who and what originated one accepted note mutation."""

    user_profile_id: UUID | None
    source: str
    actor_kind: str | None = None
    actor_name: str | None = None
    # Display name stamped into created_by/updated_by frontmatter. Routes never
    # set it; only a resolver that authenticated the caller can supply it.
    author: str | None = None
    # Whether the caller may remove a note's lock. Routes never set it; only a
    # resolver that authenticated a person can.
    lock_authority: NoteLockAuthority = AGENT_WRITER


class NoteContentMutationActorResolver(Protocol):
    """Resolve the actor context for one mutation at the runtime boundary.

    Routes pass through whatever actor values they were called with; a runtime
    adapter (e.g. cloud) can replace them with request-derived identity — user
    profile, source header, MCP actor headers — without subclassing the service.
    """

    def resolve_mutation_actor(
        self,
        *,
        mutation_kind: NoteContentMutationKind,
        requested: NoteContentMutationActorContext,
    ) -> NoteContentMutationActorContext: ...


# Route adapters place error.detail directly into the HTTP response body, so it
# is either a plain message string or an already-serialized structured detail:
# the base-checksum conflict wire dict (issue #1445), or the retryable 503 a
# write returns when it gives up waiting on a database lock.
# A Mapping, not a dict: its value type is covariant, so a detail built as
# dict[str, str | None] is still one.
type NoteContentMutationErrorDetail = str | Mapping[str, str | int | bool | None]


class NoteContentMutationServiceError(Exception):
    """Structured note-content mutation service error for route adapters."""

    def __init__(self, status_code: int, detail: NoteContentMutationErrorDetail) -> None:
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


def note_content_mutation_error_from_rejection(
    rejection: AcceptedNoteMutationRejection,
) -> NoteContentMutationServiceError:
    """Map core accepted-note mutation rejections into route-facing errors."""
    detail = rejection.detail
    # This mapping is the wire boundary: typed rejection details serialize to the
    # JSON dict that HTTP routes place verbatim into the 4xx response body.
    return NoteContentMutationServiceError(
        rejection.kind.http_status_code,
        detail if isinstance(detail, str) else detail.as_json_dict(),
    )


def accepted_note_mutation_actor(
    *,
    user_profile_id: UUID | None,
    actor_kind: str | None,
    actor_name: str | None,
    author: str | None = None,
    lock_authority: NoteLockAuthority = AGENT_WRITER,
) -> AcceptedNoteMutationActor:
    """Build the typed accepted-note actor passed to core mutation runners."""
    return AcceptedNoteMutationActor(
        user_profile_id=user_profile_id,
        kind=actor_kind,
        name=actor_name,
        author=author,
        lock_authority=lock_authority,
    )


class _TimedCommit[T]:
    """Time a transaction context's commit in its own span.

    A transaction context commits when its block exits cleanly and rolls back
    when the block raises. Only the clean exit is a commit, so only it is timed;
    a rollback exits exactly as before.
    """

    def __init__(self, transaction: AbstractAsyncContextManager[T]) -> None:
        self._transaction = transaction

    async def __aenter__(self) -> T:
        return await self._transaction.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> bool | None:
        if exc_type is not None:
            return await self._transaction.__aexit__(exc_type, exc, traceback)
        with logfire.span("note write commits accepted transaction"):
            return await self._transaction.__aexit__(None, None, None)


@asynccontextmanager
async def accepted_note_transaction(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    lock_timeout_seconds: float = 0,
) -> AsyncIterator[AsyncSession]:
    """Open one DB transaction for an accepted note mutation.

    The commit is timed in its own span, so a slow commit can be told apart
    from the mutation work done before it.

    A positive ``lock_timeout_seconds`` bounds every lock wait in the
    transaction on PostgreSQL: the project row the journal-position claim
    updates, the note's ``note_content`` row, and advisory locks. A wait past it
    raises SQLSTATE 55P03 (see ``note_write_lock_timeout``). 0 waits without a
    limit, and SQLite issues nothing.
    """
    async with session_maker() as session:
        async with _TimedCommit(session.begin()):
            await set_note_write_lock_timeout(session, lock_timeout_seconds)
            yield session


def _canonical_frontmatter_value(value: Any) -> Any:
    """Reduce a frontmatter value to a form both sides of a comparison agree on.

    A stored note round-trips its frontmatter through YAML, which turns dates, numbers and
    nested maps into Python objects, while a request carries the JSON a tool received.
    Comparing canonical forms keeps a date or an integer from reading as a change.
    """
    match value:
        case None | bool() | str():
            return value
        case Mapping() as mapping:
            return {str(key): _canonical_frontmatter_value(item) for key, item in mapping.items()}
        case list() | tuple() as items:
            return [_canonical_frontmatter_value(item) for item in items]
        case _:
            return str(value)


def note_write_would_change_nothing(
    data: EntitySchema,
    stored_markdown: str,
    *,
    stored_permalink: str | None,
) -> bool:
    """Whether writing ``data`` over ``stored_markdown`` would leave the note as it is.

    An agent whose write succeeded but whose response was lost retries with the same
    content. The refusal a path that already holds a note used to get reads as "the note is
    not there", so the agent appends what it already wrote. The write changes nothing when
    the body is byte-identical and every frontmatter key the request supplies -- from the
    content, ``title``, ``note_type``, ``tags`` and ``metadata`` -- already has that value
    in the stored note.

    A content-supplied ``permalink`` is compared too, against the note's stored permalink: a
    write that renames the note is a change even when the body is identical, so it must keep
    the refusal that makes the caller overwrite.

    A key this cannot compare counts as a difference, so the caller still gets the refusal
    it would get without this check.
    """
    if not has_frontmatter(stored_markdown):
        return False

    request_markdown = data.content or ""
    has_request_frontmatter = has_frontmatter(request_markdown)
    request_body = (
        remove_frontmatter(request_markdown, strip=False)
        if has_request_frontmatter
        else request_markdown
    )
    # The written document puts the body after the closing fence separated by a blank line
    # when the content carries no frontmatter of its own, and directly after it when it does
    # (`schema_to_markdown`'s body separator). An empty body has no separator at all
    # (`dump_frontmatter` omits it), so compare the body the way the write renders it.
    written_body = (
        "" if not request_body else request_body if has_request_frontmatter else f"\n{request_body}"
    )
    if written_body != remove_frontmatter(stored_markdown, strip=False):
        return False

    content_frontmatter = parse_frontmatter(request_markdown) if has_request_frontmatter else {}

    # The written frontmatter is title and the note type, then the content's own keys, then
    # ``metadata``. A content-supplied ``type:`` is what the write stores -- preparation lets
    # it win over the argument -- so the effective type is compared, not the argument alone.
    supplied: dict[str, Any] = {
        "title": data.title,
        "type": content_frontmatter.get("type", data.note_type),
    }
    # The content's title is not a frontmatter key of the write (title and type are
    # compared separately), and its permalink is compared against the stored permalink
    # below rather than against a stored key of the same name.
    supplied.update(
        {
            key: value
            for key, value in content_frontmatter.items()
            if key not in ("title", "type", "permalink")
        }
    )
    supplied.update(data.entity_metadata or {})

    # Trigger: the content supplies a permalink of its own.
    # Why: preparation resolves that permalink as the note's identity, so a write that names
    # another permalink would store a different value; reporting it unchanged would leave the
    # old permalink in place.
    # Outcome: a different permalink is a change, and the caller gets the usual refusal.
    content_permalink = content_frontmatter.get("permalink")
    if content_permalink is not None and content_permalink != stored_permalink:
        return False

    stored_frontmatter = parse_frontmatter(stored_markdown)
    return all(
        key in stored_frontmatter
        and _canonical_frontmatter_value(stored_frontmatter[key])
        == _canonical_frontmatter_value(value)
        for key, value in supplied.items()
    )


class NoteContentMutationService:
    """Accept note mutations into DB state through core-owned mutation runners."""

    def __init__(
        self,
        *,
        session_maker: async_sessionmaker[AsyncSession],
        mutation_dependencies: AcceptedNoteMutationDependencies,
        content_freshener: NoteContentMutationFreshener | None = None,
        actor_resolver: NoteContentMutationActorResolver | None = None,
        read_cache: ReadCacheInvalidator | None = None,
        finish_scheduler: NoteFinishScheduler | None = None,
        lock_timeout_seconds: float | None = None,
    ) -> None:
        """``finish_scheduler`` decides when post-commit work runs.

        Without one, a save runs that work before it returns and retires its cached
        reads once, as it always has. A runtime that wants saves to return at commit
        passes a scheduler that runs the work afterwards.

        ``lock_timeout_seconds`` bounds how long an accept transaction waits on
        a PostgreSQL lock before the write fails with a retryable 503. ``None``
        reads ``BASIC_MEMORY_NOTE_WRITE_LOCK_TIMEOUT_SECONDS`` (10 s when unset),
        so a host that does not pass its config can still turn it off; 0 turns
        it off.
        """
        self.session_maker = session_maker
        self.mutation_dependencies = mutation_dependencies
        self.content_freshener = content_freshener
        self.actor_resolver = actor_resolver
        self.read_cache = read_cache
        self.finish_scheduler = finish_scheduler
        self.lock_timeout_seconds = (
            note_write_lock_timeout_seconds_from_environment()
            if lock_timeout_seconds is None
            else lock_timeout_seconds
        )

    @asynccontextmanager
    async def accept_transaction(
        self,
        *,
        project_external_id: str,
        mutation_kind: NoteContentMutationKind,
    ) -> AsyncIterator[AsyncSession]:
        """Open the accept transaction of one note write, with its lock timeout.

        A write that waits past the lock timeout fails with a retryable 503
        instead of hanging until a client timeout. Before raising, a fresh
        session logs the database's long-running transactions, so the holder can
        be found; the failed transaction has rolled back by then. Every other
        error passes through unchanged.
        """
        try:
            async with accepted_note_transaction(
                self.session_maker, lock_timeout_seconds=self.lock_timeout_seconds
            ) as session:
                yield session
        except DBAPIError as error:
            if not is_lock_not_available(error):
                raise
            await log_note_write_lock_holders(
                self.session_maker,
                project_external_id=project_external_id,
                mutation_kind=mutation_kind,
                lock_timeout_seconds=self.lock_timeout_seconds,
            )
            raise NoteContentMutationServiceError(503, note_write_lock_timeout_detail()) from error

    async def on_accepted_mutation(
        self,
        session: AsyncSession,
        *,
        project_external_id: str,
        change: AcceptedNoteMutationChange,
        mutation_kind: NoteContentMutationKind,
        source: str,
    ) -> None:
        """Contribute to the accept transaction, before it commits.

        A no-op here, and the only supported way to write a row atomically with
        an accepted note. `accepted_note_transaction` opens and closes inside the
        mutation methods, so a caller that needs its own row to land with the
        note -- a hosted deployment recording a durable marker, say -- otherwise
        has to re-implement the whole method body to reach inside the
        transaction, and then silently owns a copy of it.

        The mutation's own identifying context is passed in rather than left for
        the subclass to re-derive: the project is addressed by external id here,
        while the accepted change carries only the tenant-internal integer, and
        the source has already been through the actor resolver.

        Raising rolls the accepted mutation back with it, which is the intended
        behaviour: a marker that cannot be written must not leave a note
        accepted as though it had been.
        """
        return None

    async def _publish_relation_generation(
        self,
        publication: RelationGenerationPublication | None,
        *,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> frozenset[str]:
        """Publish accepted graph intent after note-content commit.

        Returns the other notes whose incoming links the publication rewrote.
        """
        if publication is None:
            return frozenset()

        repository = self.mutation_dependencies.write_repositories.relation_repository(
            publication.project_id
        )
        observation_repository = (
            self.mutation_dependencies.write_repositories.observation_repository(
                publication.project_id
            )
        )
        section_repository = self.mutation_dependencies.write_repositories.section_repository(
            publication.project_id
        )
        temporal_repository = self.mutation_dependencies.write_repositories.temporal_repository(
            publication.project_id
        )
        publisher = RelationGenerationPublisher(
            relation_repository=repository,
            observation_repository=observation_repository,
            section_repository=section_repository,
            temporal_repository=temporal_repository,
            session_maker=session_maker,
        )
        outcome = await publisher.publish(
            entity_id=publication.entity_id,
            generation=publication.generation,
            relations=publication.relations,
            observations=publication.observations,
            sections=publication.sections,
        )
        return outcome.detached_note_ids

    # --- Post-commit finish ---
    # The accept transaction has committed and built the response. What follows is
    # derived state: the hot search row, the published graph, and the cached reads
    # they make stale. With a finish scheduler the save returns before that work runs.
    # Nothing new is needed to repair the work if it never runs. The pending
    # publication marker written at accept keeps readers from drawing graph
    # conclusions, and the note's materialization index republishes the graph and
    # rewrites its search rows.

    async def _finish_mutation(
        self,
        result: AcceptedNoteMutationResult,
        cache_change: ReadCacheChangeRecorder,
    ) -> AcceptedNoteChange:
        """Record what the save made stale, run or schedule its post-commit work, respond.

        The response was built inside the accept transaction, and no post-commit step
        changes it.
        """
        with logfire.span("note write finishes accepted mutation"):
            project_change = result.change.project_change
            scheduler = self.finish_scheduler
            # Trigger: no scheduler, or a mutation with no graph to publish (a delete
            #   removed its search rows inside the accept transaction).
            # Why: there is nothing worth deferring, and the inline path keeps the one
            #   retire step these saves have always had.
            # Outcome: the work runs now, and the cache scope retires all it touched.
            if scheduler is None or project_change is None or result.relation_publication is None:
                cache_change.record(await self._run_post_commit_work(result, self.session_maker))
                return result.change

            # The note's own cached reads are retired when the cache scope exits, before
            # the response. The notes whose links the deferred work rewrites, and the
            # note again, are retired when that work ends.
            cache_change.record(
                accepted_note_read_cache_change(
                    project_change,
                    identity_changed=result.identity_changed,
                    linked_note_ids=frozenset(),
                )
            )
            await scheduler.schedule_note_finish(
                partial(self._finish_after_response, result, project_change.project_external_id),
                key=(project_change.project_id, project_change.entity_id),
            )
            return result.change

    async def _finish_after_response(
        self,
        result: AcceptedNoteMutationResult,
        project_external_id: str,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> None:
        """Run one save's post-commit work for a scheduler, then retire what it changed.

        ``session_maker`` is the scheduler's, not the service's: the request that built
        the service may have ended and released its own.
        """
        with logfire.span("note write runs deferred finish"):
            read_cache = self.read_cache
            if read_cache is None:
                await self._run_post_commit_work(result, session_maker)
                return
            # A raise can follow a commit that no recorded change describes, so a failed
            # run retires the whole project.
            change = ReadCacheChange.whole_project()
            try:
                change = await self._run_post_commit_work(result, session_maker)
            finally:
                with logfire.span("note write invalidates read cache"):
                    await finish_read_cache_invalidation(read_cache, project_external_id, change)

    async def _run_post_commit_work(
        self,
        result: AcceptedNoteMutationResult,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> ReadCacheChange:
        """Refresh the hot search row, publish the graph, and return what that made stale."""
        publication = result.relation_publication
        if result.search_row is not None:
            if publication is None:  # pragma: no cover - the runners set both or neither
                raise RuntimeError("An accepted search row needs its publication's version")
            try:
                with logfire.span("note write refreshes search index"):
                    await refresh_accepted_note_search_index(
                        session_maker,
                        row=result.search_row,
                        accepted_version=publication.generation,
                        repositories=self.mutation_dependencies.write_repositories,
                    )
            except Exception:
                # Trigger: the hot search refresh fails after accepted content committed.
                # Why: the row is derived state, rewritten by the note's materialization
                #   index; failing the response would report a committed write as failed
                #   and strand that materialization (#1681).
                # Outcome: preserve the accepted change and log the repairable failure.
                logger.exception(
                    "Search refresh failed after accepted note commit; continuing "
                    "materialization: entity_id={}",
                    result.search_row.entity_id,
                )
        try:
            with logfire.span("note write publishes relations"):
                detached_note_ids = await self._publish_relation_generation(
                    publication, session_maker=session_maker
                )
        except Exception:
            # Trigger: derived graph publication fails after accepted content committed.
            # Why: failing the response would strand file materialization even though the
            # canonical DB write succeeded; a later index pass can republish the same generation.
            # Outcome: preserve the accepted change and surface the repairable failure in logs.
            # Publication may have rewritten some links before failing, and which notes it
            # reached is unknown, so the whole project is retired.
            logger.exception(
                "Graph publication failed after accepted note commit; continuing "
                "materialization: entity_id={} generation={}",
                publication.entity_id if publication is not None else None,
                publication.generation if publication is not None else None,
            )
            return ReadCacheChange.whole_project()
        with logfire.span("note write reads linked notes"):
            linked_note_ids = await self._linked_note_ids(result, session_maker)
        return accepted_note_read_cache_change(
            result.change.project_change,
            identity_changed=result.identity_changed,
            detached_note_ids=detached_note_ids,
            linked_note_ids=linked_note_ids,
        )

    async def _linked_note_ids(
        self,
        result: AcceptedNoteMutationResult,
        session_maker: async_sessionmaker[AsyncSession],
    ) -> frozenset[str] | None:
        """The notes whose rendered links show this note's old name or path.

        Only a move, a delete or a renaming update needs them. A delete captured
        them before its commit; the others still have their links and are read
        after it, so a link committed while the mutation ran is seen too.
        """
        project_change = result.change.project_change
        if project_change is None:
            return None
        operation = project_change.operation
        if operation is RuntimeProjectNoteOperation.deleted:
            return result.deleted_linked_note_ids
        renamed = operation is RuntimeProjectNoteOperation.updated and result.identity_changed
        if operation is not RuntimeProjectNoteOperation.moved and not renamed:
            return frozenset()
        repository = self.mutation_dependencies.write_repositories.relation_repository(
            project_change.project_id
        )
        async with db.scoped_session(session_maker) as session:
            return await repository.linked_note_ids(session, entity_id=project_change.entity_id)

    @asynccontextmanager
    async def _mutation_cache_scope(
        self,
        project_external_id: str,
        *,
        freshen_entity_external_id: str | None,
    ) -> AsyncIterator[ReadCacheChangeRecorder]:
        """Retire what the mutation recorded once it can publish authoritative state.

        An existing note's file state converges first; what that made stale is retired
        whether or not the mutation is accepted. Both commit journal rows, and their
        note.changed events wait until the retire step has run (#2248).
        """
        with holding_note_changes():
            freshened = ReadCacheChange()
            if freshen_entity_external_id is not None:
                freshened = await self.freshen_existing_note_content(
                    project_external_id=project_external_id,
                    entity_external_id=freshen_entity_external_id,
                )
            recorder = ReadCacheChangeRecorder()
            read_cache = self.read_cache
            if read_cache is None:
                yield recorder
                return

            try:
                yield recorder
            except AcceptedNoteMutationRejected:
                # A rejection commits nothing of its own.
                with logfire.span("note write invalidates read cache"):
                    await finish_read_cache_invalidation(read_cache, project_external_id, freshened)
                raise
            except BaseException:
                # Transaction exit can raise after its commit reached the database, and
                # nothing describes that commit, so retire the whole project.
                with logfire.span("note write invalidates read cache"):
                    await finish_project_read_cache_invalidation(read_cache, project_external_id)
                raise
            change = recorder.change
            if change.is_empty:
                # Every accepted mutation records itself in _finish_mutation; one that did
                # not is a gap in this service, and must not leave older reads visible.
                change = ReadCacheChange.whole_project()
            with logfire.span("note write invalidates read cache"):
                await finish_read_cache_invalidation(
                    read_cache, project_external_id, change | freshened
                )

    def _resolve_actor(
        self,
        mutation_kind: NoteContentMutationKind,
        *,
        user_profile_id: UUID | None,
        source: str,
        actor_kind: str | None,
        actor_name: str | None,
    ) -> NoteContentMutationActorContext:
        requested = NoteContentMutationActorContext(
            user_profile_id=user_profile_id,
            source=source,
            actor_kind=actor_kind,
            actor_name=actor_name,
        )
        if self.actor_resolver is None:
            return requested
        with logfire.span("note write resolves actor"):
            return self.actor_resolver.resolve_mutation_actor(
                mutation_kind=mutation_kind,
                requested=requested,
            )

    async def freshen_existing_note_content(
        self,
        *,
        project_external_id: str,
        entity_external_id: str,
    ) -> ReadCacheChange:
        """Converge observed file state and return the reads that made stale."""
        if self.content_freshener is None:
            return ReadCacheChange()

        try:
            with logfire.span("note write freshens existing note content"):
                return await self.content_freshener.freshen_note_content(
                    project_external_id=project_external_id,
                    entity_external_id=entity_external_id,
                )
        except BaseException:
            # Freshening can commit entity and note-content state before a later
            # indexing follow-up raises. Invalidate before propagating so those
            # partial publications cannot stay hidden behind older cached reads.
            if self.read_cache is not None:
                await finish_project_read_cache_invalidation(
                    self.read_cache,
                    project_external_id,
                )
            raise

    async def write_note(
        self,
        *,
        project_external_id: str,
        data: EntitySchema,
        overwrite: bool,
        entity_repository: EntityRepository,
        permalink_candidates: Sequence[str],
        user_profile_id: UUID | None,
        source: str,
        expected_checksum: str | None = None,
        replace_frontmatter: bool = False,
        accept_completion: AcceptCompletion | None = None,
    ) -> WriteOutcome:
        """Create at a path or replace its current owner, without search resolution.

        Retained exact permalinks only identify a moved target when the requested
        path has no owner. Rejections leave the transaction before becoming values,
        so the existing rollback, cache invalidation, and publication rules still apply.

        ``expected_checksum`` makes a replacement conditional on the accepted
        revision the caller read. It is checked inside the update transaction, so
        a write that lands after the caller's read wins and this one reports a
        revision conflict instead of replacing it.

        ``replace_frontmatter`` applies to a replacement only: the written
        frontmatter is exactly what ``data`` supplies instead of a merge with the
        current note's keys (#2242).

        ``accept_completion`` records a durable outcome inside the transaction
        that accepts the write, so a record and the note it describes land
        together or not at all. It runs for a create or a replacement; a write
        that changes nothing has no mutation to record it with.
        """
        target: NoteLocation | None = None
        try:
            async with accepted_note_transaction(self.session_maker) as session:
                project = await load_accepted_note_mutation_project(
                    session,
                    project_external_id=project_external_id,
                    dependencies=self.mutation_dependencies,
                )
                if entity_repository.project_id != project.id:
                    raise ValueError("Write repository must belong to the requested project")
                data = await resolve_accepted_note_schema_directory(
                    session,
                    project_id=project.id,
                    data=data,
                    dependencies=self.mutation_dependencies,
                )
                existing = await entity_repository.get_by_file_path(
                    session,
                    data.file_path,
                    load_relations=False,
                )
                if existing is not None:
                    existing_note = NoteLocation(
                        str(existing.external_id),
                        existing.title,
                        existing.file_path,
                        existing.permalink,
                    )
                    # The refusal names the note at the path. A permalink derived from
                    # the request can belong to a different note, such as one moved
                    # away from this path that kept its permalink (#1634).
                    if not overwrite:
                        unchanged = await self._unchanged_write_payload(
                            session,
                            project_id=project.id,
                            entity=existing,
                            data=data,
                        )
                        if unchanged is not None:
                            return Unchanged(unchanged)
                        return AlreadyExists(data.file_path, existing_note)
                    target = existing_note
                elif overwrite:
                    # A supplied frontmatter permalink is the identity preparation
                    # would use. Check it before generated path aliases to avoid
                    # creating a suffixed shadow of a moved custom-permalink note.
                    if data.content and has_frontmatter(data.content):
                        permalink = parse_frontmatter(data.content).get("permalink")
                        if isinstance(permalink, str) and permalink:
                            permalink_candidates = (permalink, *permalink_candidates)
                    for permalink in permalink_candidates:
                        moved = await entity_repository.get_by_permalink(
                            session,
                            permalink,
                            load_relations=False,
                        )
                        if moved is not None:
                            return TargetMoved(
                                NoteLocation(
                                    str(moved.external_id),
                                    moved.title,
                                    moved.file_path,
                                    moved.permalink,
                                )
                            )
                    # The caller expected to replace a revision, but no note owns the
                    # path. Creating one would resurrect a note deleted after the read.
                    if expected_checksum is not None:
                        return RevisionConflict(data.file_path, current_db_checksum=None)

            # Dispatch through the public operations so runtime overrides retain
            # their pre-acceptance work as well as the in-transaction hook.
            match target:
                case None:
                    change = await self.create_note(
                        project_external_id=project_external_id,
                        data=data,
                        user_profile_id=user_profile_id,
                        source=source,
                        accept_completion=accept_completion,
                    )
                    return Created(change)
                case NoteLocation(external_id=entity_id, file_path=target_path):
                    # A conditional replacement must still find the note at the path it
                    # was addressed by; an unconditional one keeps Core's PUT semantics.
                    change = await self.update_note(
                        project_external_id=project_external_id,
                        entity_external_id=entity_id,
                        data=data,
                        user_profile_id=user_profile_id,
                        source=source,
                        base_checksum=expected_checksum,
                        base_file_path=target_path if expected_checksum is not None else None,
                        replace_frontmatter=replace_frontmatter,
                        accept_completion=accept_completion,
                    )
                    return Updated(change)
                case _:
                    assert_never(target)
        except AcceptedNoteMutationRejected as error:
            return Rejected(error.rejection)
        except ParseError as error:
            raise NoteContentMutationServiceError(400, str(error)) from error
        except NoteContentMutationServiceError as error:
            # Legacy create/update adapters expose structured service errors.
            # Translate their recoverable outcomes once; preserve other refusals.
            match error.status_code, error.detail:
                case 423, _:
                    return Locked(str(error.detail))
                case 409, _ if target is None:
                    # A concurrent create claimed the path after the lookup above.
                    # Name the note that won it, so the refusal never falls back to
                    # an identifier derived from the request (#1634).
                    async with self.session_maker() as session:
                        winner = await entity_repository.get_by_file_path(
                            session, data.file_path, load_relations=False
                        )
                    return AlreadyExists(
                        data.file_path,
                        NoteLocation(
                            str(winner.external_id),
                            winner.title,
                            winner.file_path,
                            winner.permalink,
                        )
                        if winner is not None
                        else None,
                    )
                # update_note reports a moved base revision in the stable
                # base-checksum wire shape (issue #1445); it is an expected outcome.
                case 409, {
                    "message": str() as message,
                    "db_checksum": (str() | None) as current,
                } if expected_checksum is not None and message == STALE_BASE_CHECKSUM_MESSAGE:
                    # The pre-lock lookup can predate the winning write, which may have
                    # retitled the note, so name it as it reads now (#1719). A note
                    # deleted under the update lock has no current revision and no name.
                    current_note: NoteLocation | None = None
                    if target is not None and current is not None:
                        async with self.session_maker() as session:
                            winner = await entity_repository.get_by_external_id(
                                session, target.external_id, load_relations=False
                            )
                        if winner is not None:
                            current_note = NoteLocation(
                                str(winner.external_id),
                                winner.title,
                                winner.file_path,
                                winner.permalink,
                            )
                    return RevisionConflict(
                        data.file_path,
                        current_db_checksum=current,
                        note=current_note,
                    )
                case _:
                    raise

    async def _unchanged_write_payload(
        self,
        session: AsyncSession,
        *,
        project_id: int,
        entity: Entity,
        data: EntitySchema,
    ) -> RuntimeNoteContentResponsePayload | None:
        """The stored note's payload when this write would change nothing, else None."""
        stored = await NoteContentRepository(project_id=project_id).get_by_entity_id(
            session, entity.id
        )
        if stored is None:
            return None
        if not note_write_would_change_nothing(
            data, stored.markdown_content, stored_permalink=entity.permalink
        ):
            return None
        payload = note_content_response_payload_from_read_view(
            NoteContentReadView(entity=entity, note_content=stored)
        )
        # Trigger: the note has no accepted markdown payload to answer with.
        # Why: only a projected note can be reported as already written.
        # Outcome: the write refuses as it did before this outcome existed.
        if payload is None:  # pragma: no cover - stored markdown implies a note payload
            return None
        return payload

    async def create_note(
        self,
        *,
        project_external_id: str,
        data: EntitySchema,
        user_profile_id: UUID | None,
        source: str,
        actor_kind: str | None = None,
        actor_name: str | None = None,
        accept_completion: AcceptCompletion | None = None,
    ) -> AcceptedNoteChange:
        """POST a new markdown note into accepted DB state."""
        try:
            return await self._accept_write(
                AcceptedNoteCreateMutation(
                    project_external_id=project_external_id,
                    data=data,
                    actor=AcceptedNoteMutationActor(user_profile_id, actor_kind, actor_name),
                    source=source,
                ),
                accept_completion=accept_completion,
            )
        except AcceptedNoteMutationRejected as error:
            raise note_content_mutation_error_from_rejection(error.rejection) from error

    async def update_note(
        self,
        *,
        project_external_id: str,
        entity_external_id: str,
        data: EntitySchema,
        user_profile_id: UUID | None,
        source: str,
        base_checksum: str | None = None,
        actor_kind: str | None = None,
        actor_name: str | None = None,
        base_file_path: str | None = None,
        replace_frontmatter: bool = False,
        accept_completion: AcceptCompletion | None = None,
    ) -> AcceptedNoteChange:
        """PUT a markdown note by creating or replacing accepted DB state.

        ``base_checksum`` is an optional optimistic-concurrency precondition: the
        db_checksum the caller last synced. When supplied, the update runner
        rejects the write with a structured 409 if the accepted checksum has
        moved, so the caller rebases instead of clobbering the newer write
        (issue #1445). It stays optional so callers without a synced base still
        write.

        ``base_file_path`` pins the path the caller expected the note to own. A
        move can leave the checksum unchanged, so a path-addressed replacement
        passes both, and a moved note is rejected with the same structured 409.

        ``replace_frontmatter`` says ``data`` is the whole document: the written
        frontmatter is exactly what it supplies, so a key it leaves out is deleted.
        By default the current note's other frontmatter keys are kept (#1768).
        """
        try:
            return await self._accept_write(
                AcceptedNoteUpdateMutation(
                    project_external_id=project_external_id,
                    entity_external_id=entity_external_id,
                    data=data,
                    actor=AcceptedNoteMutationActor(user_profile_id, actor_kind, actor_name),
                    source=source,
                    base_checksum=base_checksum,
                    base_file_path=base_file_path,
                    replace_frontmatter=replace_frontmatter,
                ),
                accept_completion=accept_completion,
            )
        except AcceptedNoteMutationRejected as error:
            raise note_content_mutation_error_from_rejection(error.rejection) from error

    async def _accept_write(
        self,
        request: AcceptedNoteCreateMutation | AcceptedNoteUpdateMutation,
        *,
        accept_completion: AcceptCompletion | None = None,
    ) -> AcceptedNoteChange:
        """Share actor resolution, transaction ownership and publication for full writes."""
        kind: NoteContentMutationKind
        match request:
            case AcceptedNoteCreateMutation():
                kind = "create"
            case AcceptedNoteUpdateMutation():
                kind = "update"
            case _:
                assert_never(request)
        with logfire.span("note write accepts {mutation_kind}", mutation_kind=kind):
            return await self._accept_write_steps(
                request, kind, accept_completion=accept_completion
            )

    async def _accept_write_steps(
        self,
        request: AcceptedNoteCreateMutation | AcceptedNoteUpdateMutation,
        kind: NoteContentMutationKind,
        *,
        accept_completion: AcceptCompletion | None = None,
    ) -> AcceptedNoteChange:
        """The steps `_accept_write` times, each in its own span."""
        actor = self._resolve_actor(
            kind,
            user_profile_id=request.actor.user_profile_id,
            source=request.source,
            actor_kind=request.actor.kind,
            actor_name=request.actor.name,
        )
        request = replace(
            request,
            actor=accepted_note_mutation_actor(
                user_profile_id=actor.user_profile_id,
                actor_kind=actor.actor_kind,
                actor_name=actor.actor_name,
                author=actor.author,
                lock_authority=actor.lock_authority,
            ),
            source=actor.source,
        )
        freshen_entity_external_id = (
            request.entity_external_id if isinstance(request, AcceptedNoteUpdateMutation) else None
        )
        with logfire.span("note write scopes read cache changes"):
            async with self._mutation_cache_scope(
                request.project_external_id,
                freshen_entity_external_id=freshen_entity_external_id,
            ) as cache_change:
                with logfire.span("note write runs accept transaction"):
                    async with self.accept_transaction(
                        project_external_id=request.project_external_id, mutation_kind=kind
                    ) as session:
                        with logfire.span(
                            "note write applies accepted {mutation_kind}", mutation_kind=kind
                        ):
                            match request:
                                case AcceptedNoteCreateMutation():
                                    result = await run_accepted_note_create(
                                        session,
                                        request=request,
                                        dependencies=self.mutation_dependencies,
                                    )
                                case AcceptedNoteUpdateMutation():
                                    result = await run_accepted_note_update(
                                        session,
                                        request=request,
                                        dependencies=self.mutation_dependencies,
                                    )
                                case _:
                                    assert_never(request)
                        with logfire.span("note write runs accepted mutation hook"):
                            await self.on_accepted_mutation(
                                session,
                                project_external_id=request.project_external_id,
                                change=result.change,
                                mutation_kind=kind,
                                source=actor.source,
                            )
                            # Same transaction, after the hook: a completion that cannot be
                            # written rolls the accepted mutation back with it.
                            if accept_completion is not None:
                                await accept_completion(session, kind, result.change)
                return await self._finish_mutation(result, cache_change)

    async def edit_note(
        self,
        *,
        project_external_id: str,
        entity_external_id: str,
        data: EditEntityRequest,
        user_profile_id: UUID | None,
        source: str,
        base_checksum: str | None = None,
        actor_kind: str | None = None,
        actor_name: str | None = None,
        accept_completion: AcceptCompletion | None = None,
    ) -> AcceptedNoteChange:
        """PATCH a markdown note using the latest accepted DB content as the base.

        ``base_checksum`` is the same optional optimistic-concurrency
        precondition ``update_note`` takes: the db_checksum the caller last
        read. When supplied, an accepted revision that has moved since is
        rejected with a structured 409 so the caller rebases rather than
        patching a note it never saw. It stays optional because the ordinary
        PATCH caller -- an assistant appending to a note through MCP -- has no
        synced revision to condition on.

        The runner checks it against the row it locks for the edit and maps a
        lost compare-and-set to the same structured 409, so every guarded
        refusal comes from one place.
        """
        with logfire.span("note write accepts {mutation_kind}", mutation_kind="edit"):
            return await self._edit_note_steps(
                project_external_id=project_external_id,
                entity_external_id=entity_external_id,
                data=data,
                user_profile_id=user_profile_id,
                source=source,
                base_checksum=base_checksum,
                actor_kind=actor_kind,
                actor_name=actor_name,
                accept_completion=accept_completion,
            )

    async def _edit_note_steps(
        self,
        *,
        project_external_id: str,
        entity_external_id: str,
        data: EditEntityRequest,
        user_profile_id: UUID | None,
        source: str,
        base_checksum: str | None,
        actor_kind: str | None,
        actor_name: str | None,
        accept_completion: AcceptCompletion | None = None,
    ) -> AcceptedNoteChange:
        """The steps `edit_note` times, each in its own span."""
        actor_context = self._resolve_actor(
            "edit",
            user_profile_id=user_profile_id,
            source=source,
            actor_kind=actor_kind,
            actor_name=actor_name,
        )
        try:
            with logfire.span("note write scopes read cache changes"):
                async with self._mutation_cache_scope(
                    project_external_id,
                    freshen_entity_external_id=entity_external_id,
                ) as cache_change:
                    with logfire.span("note write runs accept transaction"):
                        async with self.accept_transaction(
                            project_external_id=project_external_id, mutation_kind="edit"
                        ) as session:
                            with logfire.span(
                                "note write applies accepted {mutation_kind}", mutation_kind="edit"
                            ):
                                result = await run_accepted_note_edit(
                                    session,
                                    request=AcceptedNoteEditMutation(
                                        project_external_id=project_external_id,
                                        entity_external_id=entity_external_id,
                                        data=data,
                                        actor=accepted_note_mutation_actor(
                                            user_profile_id=actor_context.user_profile_id,
                                            actor_kind=actor_context.actor_kind,
                                            actor_name=actor_context.actor_name,
                                            author=actor_context.author,
                                        ),
                                        source=actor_context.source,
                                        base_checksum=base_checksum,
                                    ),
                                    dependencies=self.mutation_dependencies,
                                )
                            with logfire.span("note write runs accepted mutation hook"):
                                await self.on_accepted_mutation(
                                    session,
                                    project_external_id=project_external_id,
                                    change=result.change,
                                    mutation_kind="edit",
                                    source=actor_context.source,
                                )
                                if accept_completion is not None:
                                    await accept_completion(session, "edit", result.change)
                    accepted = await self._finish_mutation(result, cache_change)
        except AcceptedNoteMutationRejected as error:
            raise note_content_mutation_error_from_rejection(error.rejection) from error
        return accepted

    async def move_note(
        self,
        *,
        project_external_id: str,
        entity_external_id: str,
        destination_path: str,
        user_profile_id: UUID | None,
        source: str,
        actor_kind: str | None = None,
        actor_name: str | None = None,
        base_checksum: str | None = None,
    ) -> AcceptedNoteChange:
        """Move a note by accepting the new path before runtime materialization.

        ``base_checksum`` is the optional db_checksum the caller last read; a stale
        value refuses the move with the same structured 409 edits use.
        """
        actor_context = self._resolve_actor(
            "move",
            user_profile_id=user_profile_id,
            source=source,
            actor_kind=actor_kind,
            actor_name=actor_name,
        )
        try:
            async with self._mutation_cache_scope(
                project_external_id,
                freshen_entity_external_id=entity_external_id,
            ) as cache_change:
                async with self.accept_transaction(
                    project_external_id=project_external_id, mutation_kind="move"
                ) as session:
                    result = await run_accepted_note_move(
                        session,
                        request=AcceptedNoteMoveMutation(
                            project_external_id=project_external_id,
                            entity_external_id=entity_external_id,
                            destination_path=destination_path,
                            actor=accepted_note_mutation_actor(
                                user_profile_id=actor_context.user_profile_id,
                                actor_kind=actor_context.actor_kind,
                                actor_name=actor_context.actor_name,
                                author=actor_context.author,
                            ),
                            source=actor_context.source,
                            base_checksum=base_checksum,
                        ),
                        dependencies=self.mutation_dependencies,
                    )
                accepted = await self._finish_mutation(result, cache_change)
        except AcceptedNoteMutationRejected as error:
            raise note_content_mutation_error_from_rejection(error.rejection) from error
        return accepted

    async def delete_note(
        self,
        *,
        project_external_id: str,
        entity_external_id: str,
        user_profile_id: UUID | None = None,
        source: str = ACCEPTED_NOTE_DELETE_SOURCE,
        actor_kind: str | None = None,
        actor_name: str | None = None,
        base_checksum: str | None = None,
    ) -> AcceptedNoteChange:
        """DELETE the DB note and return the runtime follow-up change.

        The actor inputs default to an unidentified caller, so a delete with no
        actor writes the same journal row it always has. The resolver sees
        ``source`` like every other mutation, but the journal keeps recording
        deletes under ``ACCEPTED_NOTE_DELETE_SOURCE``: only the actor is new here.

        ``base_checksum`` is the optional db_checksum the caller last read. A stale
        value, or a note that is already gone, refuses the delete with a 409.
        """
        actor_context = self._resolve_actor(
            "delete",
            user_profile_id=user_profile_id,
            source=source,
            actor_kind=actor_kind,
            actor_name=actor_name,
        )
        try:
            async with self._mutation_cache_scope(
                project_external_id,
                freshen_entity_external_id=entity_external_id,
            ) as cache_change:
                async with self.accept_transaction(
                    project_external_id=project_external_id, mutation_kind="delete"
                ) as session:
                    result = await run_accepted_note_delete(
                        session,
                        request=AcceptedNoteDeleteMutation(
                            project_external_id=project_external_id,
                            entity_external_id=entity_external_id,
                            actor=accepted_note_mutation_actor(
                                user_profile_id=actor_context.user_profile_id,
                                actor_kind=actor_context.actor_kind,
                                actor_name=actor_context.actor_name,
                                author=actor_context.author,
                            ),
                            base_checksum=base_checksum,
                        ),
                        dependencies=self.mutation_dependencies,
                    )
                accepted = await self._finish_mutation(result, cache_change)
        except AcceptedNoteMutationRejected as error:
            raise note_content_mutation_error_from_rejection(error.rejection) from error
        return accepted
