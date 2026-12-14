"""MCP Events: `note.changed`, emitted after each project journal row commits (#2244).

A client subscribes to one project through the Events extension (SEP-3415,
`io.modelcontextprotocol/events`) and learns that a note was created, updated, moved or
deleted, without calling tools in a loop. Every accepted change to a Markdown note takes
the next position in its project's journal (`accepted_project_note_change`), whether it
came through the API or straight from storage (a local editor, WebDAV, a sync tool).
When that row commits, this module emits one `note.changed` event for it.

The journal is the record; the event log only carries recent events to subscribers.
An emit that fails is logged and skipped. Positions are gapless per project, so a
client that sees a jump, or a `truncated` result, reads what it missed with bm_changes.

The event log is one stream per event type, shared by every project:

- In memory by default: one process, cleared on restart. Changes written by another
  process never reach it.
- In Redis when `mcp_events_redis_url` is set: every process pointed at it shares the
  log, push streams wake on a blocking XREAD, and cursors survive restarts.

Non-Markdown files, such as images and PDFs, get no journal row and never produce an
event.
"""

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from datetime import datetime
from typing import Annotated, Any, override
from weakref import WeakSet

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.extensions import MethodBinding
from fastmcp_events import EventsExtension, WebhookDelivery
from fastmcp_events.log import EventLog, InMemoryEventLog
from httpx import HTTPStatusError
from loguru import logger
from mcp.server.context import ServerRequestContext
from mcp.shared.exceptions import MCPError
from mcp_types import INTERNAL_ERROR
from pydantic import BaseModel, Field

from basic_memory.config import BasicMemoryConfig
from basic_memory.mcp.project_context import get_project_client
from basic_memory.runtime.note_change_feed import NoteChangeBatch, open_note_change_feed
from basic_memory.runtime.project_partition import (
    RuntimeAcceptedProjectNoteChange,
    note_change_actor_labels,
)
from basic_memory.schemas.v2.project_changes import ProjectChangeOperation

NOTE_CHANGED = "note.changed"
# SEP-3415 error codes. fastmcp-events keeps its copies private.
NOT_FOUND = -32023
FORBIDDEN = -32024
# The requests that name a subscription, and so a project to check.
# How long a stopping process keeps emitting rows it committed before it stopped.
SHUTDOWN_DRAIN_SECONDS = 5.0
_SUBSCRIPTION_METHODS = frozenset(
    {"events/poll", "events/stream", "events/subscribe", "events/unsubscribe"}
)


# --- The event type ---


class NoteChangedActor(BaseModel):
    """Who made the change, when the server identified them."""

    kind: str | None
    name: str | None


class NoteChanged(BaseModel):
    """A note in a project was created, updated, moved or deleted.

    The event points at the note and carries no content; read the note with bm_read.
    `position` is the change's place in the project's journal: it rises by exactly one
    per change, so a jump means events were missed. Read them with
    bm_changes(after=<last position seen>).
    """

    operation: ProjectChangeOperation
    position: int
    project_id: str
    note_id: str
    permalink: str
    title: str
    file_path: str
    previous_file_path: str | None
    note_type: str | None
    checksum: str | None
    version: int | None
    source: str
    actor: NoteChangedActor | None
    # The trusted display label of the signed-in person behind the write, the same
    # label the note's `updated_by` frontmatter carries; null, never omitted, when
    # there is none. See ProjectChange.author.
    author: str | None
    # The signed-in person behind the write, as a stable id; null, never omitted,
    # when there is none. See ProjectChange.user_id.
    user_id: str | None
    accepted_at: datetime

    def for_subscription(
        self,
        project: Annotated[
            str,
            Field(description="Project name, 'workspace/project', or project external id."),
        ],
        operations: Annotated[
            list[ProjectChangeOperation] | None,
            Field(description="Only these operations. Default: all four."),
        ] = None,
        path: Annotated[
            str | None,
            Field(
                description=(
                    "Only notes in this folder or below it, e.g. 'plans'. A move matches "
                    "when either its old or its new path is in the folder."
                )
            ),
        ] = None,
        note_types: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Only notes whose frontmatter type is one of these, e.g. ['plan']. "
                    "Changes recorded before the journal kept note types do not match."
                )
            ),
        ] = None,
    ) -> "NoteChanged | None":
        # The log is shared by every project. The subscription check has already
        # replaced `project` with the external id of a project the caller may read.
        if self.project_id != project:
            return None
        if operations is not None and self.operation not in operations:
            return None
        if path is not None and not (
            _in_folder(self.file_path, path)
            or (self.previous_file_path is not None and _in_folder(self.previous_file_path, path))
        ):
            return None
        if note_types is not None and self.note_type not in note_types:
            return None
        return self


def _in_folder(file_path: str, folder: str) -> bool:
    """Whether `file_path` is in `folder` or below it; '' and '/' are the project root."""
    prefix = folder.strip("/")
    return not prefix or file_path == prefix or file_path.startswith(f"{prefix}/")


def note_changed_payload(change: RuntimeAcceptedProjectNoteChange) -> NoteChanged:
    """One committed journal row as a note.changed payload."""
    actor_kind, actor_name = note_change_actor_labels(change)
    actor = (
        None
        if actor_kind is None and actor_name is None
        else NoteChangedActor(kind=actor_kind, name=actor_name)
    )
    return NoteChanged(
        operation=change.operation.value,
        position=change.partition_position,
        project_id=change.project_external_id,
        note_id=change.note_external_id,
        permalink=change.permalink,
        title=change.title,
        file_path=change.file_path,
        previous_file_path=change.previous_file_path,
        note_type=change.note_type,
        checksum=change.db_checksum,
        version=change.db_version,
        source=change.source,
        actor=actor,
        author=change.author,
        user_id=(
            None if change.actor_user_profile_id is None else str(change.actor_user_profile_id)
        ),
        accepted_at=change.accepted_at,
    )


# --- Who may subscribe ---


type ProjectAccess = Callable[[str], Awaitable[str]]


async def readable_project_id(project: str) -> str:
    """The external id of `project`, resolved as the caller, or the refusal to send.

    Resolution goes through the same routed, authenticated API client the tools use,
    so a project the caller cannot see is refused here as it is for bm_read.
    """
    try:
        async with get_project_client(project) as (_, active_project):
            return active_project.external_id
    except ToolError as error:
        cause = error.__cause__
        status = cause.response.status_code if isinstance(cause, HTTPStatusError) else None
        match status:
            case 404:
                raise MCPError(NOT_FOUND, str(error), data={"kind": "project"}) from error
            # A local server has no auth, so these come only from a Cloud project.
            case 401 | 403:  # pragma: no cover
                raise MCPError(FORBIDDEN, str(error), data={"kind": "project"}) from error
            case _:  # pragma: no cover
                raise MCPError(INTERNAL_ERROR, str(error)) from error


class NoteEventsExtension(EventsExtension):
    """The Events extension, with a project check on every subscription request.

    fastmcp-events 4.2.7 runs no caller-side hook for an emitted event type, and its
    methods bypass FastMCP middleware, so the check wraps the method handlers. It
    runs on every poll, when a push stream opens, and on each webhook subscribe or
    renewal. An open push stream is not checked again until it reconnects.
    """

    def __init__(self, *, project_access: "ProjectAccess", **options: Any) -> None:
        super().__init__(**options)
        self._project_access = project_access

    @override
    def methods(self) -> Sequence[MethodBinding]:
        return [
            replace(binding, handler=self._checked(binding.handler))
            if binding.method in _SUBSCRIPTION_METHODS
            else binding
            for binding in super().methods()
        ]

    def _checked(self, handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def checked(context: ServerRequestContext[Any, Any], params: Any) -> Any:
            arguments = params.arguments or {}
            project = arguments.get("project")
            # A missing or non-string project is the schema's to refuse, with its
            # usual InvalidParams message.
            if isinstance(project, str):
                project_id = await self._project_access(project)
                params = params.model_copy(
                    update={"arguments": {**arguments, "project": project_id}}
                )
            return await handler(context, params)

        return checked


# --- Publishing committed changes ---


async def publish_note_changes(
    extension: EventsExtension, batches: MemoryObjectReceiveStream[NoteChangeBatch]
) -> None:
    """Emit one note.changed per committed journal row, until the feed closes."""
    async with batches:
        async for batch in batches:
            for change in batch:
                try:
                    await extension.emit(
                        note_changed_payload(change),
                        # Stable across emits, polls and replicas, so clients drop repeats.
                        event_id=f"{change.project_external_id}:{change.partition_position}",
                        timestamp=change.accepted_at,
                    )
                # Trigger: the log refused the event (Redis down, a full connection pool).
                # Why: the change is already committed, and the journal is the record.
                #   Stopping here would lose every later event too.
                # Outcome: logged and skipped; subscribers see the gap in positions.
                except Exception:
                    logger.opt(exception=True).warning(
                        "note.changed emit failed",
                        project_id=change.project_external_id,
                        position=change.partition_position,
                    )


@asynccontextmanager
async def publishing_note_changes(extension: EventsExtension) -> AsyncIterator[None]:
    """Emit this process's committed journal rows while the context is open.

    The MCP server runs it in the extension's lifespan. A process that writes notes
    without serving MCP, such as a Cloud worker running the storage index, opens its
    log (`log.lifespan()`) and runs this with an extension built by
    `note_events(serving=False)` over the same log.
    """
    async with anyio.create_task_group() as tg:
        async with open_note_change_feed() as batches:
            tg.start_soon(publish_note_changes, extension, batches)
            yield
        # Trigger: the process is stopping, and the feed no longer takes rows.
        # Why: rows committed just before shutdown, such as a one-off write from a
        #   short-lived process, should still reach the log. A stuck log must not
        #   hold shutdown open.
        # Outcome: the publisher drains what is queued, for at most this long.
        tg.cancel_scope.deadline = anyio.current_time() + SHUTDOWN_DRAIN_SECONDS


class ServingNoteEventsExtension(NoteEventsExtension):
    """The server's extension: it also publishes this process's committed changes."""

    @override
    def lifespan(self) -> AbstractAsyncContextManager[None]:
        return self._serving()

    @asynccontextmanager
    async def _serving(self) -> AsyncIterator[None]:
        async with super().lifespan(), publishing_note_changes(self):
            yield


# --- Building the extension ---


def note_events(
    *,
    log: EventLog,
    poll_interval_ms: int,
    webhooks: WebhookDelivery | None = None,
    project_access: ProjectAccess = readable_project_id,
    serving: bool = True,
) -> NoteEventsExtension:
    """An Events extension that serves note.changed from `log`.

    Pass `webhooks` to offer events/subscribe; webhook subscriptions need an auth
    provider. `serving=False` builds one that only emits, for a process that writes
    notes but serves no MCP.
    """
    extension_type = ServingNoteEventsExtension if serving else NoteEventsExtension
    extension = extension_type(
        project_access=project_access,
        log=log,
        poll_interval_ms=poll_interval_ms,
        webhooks=webhooks,
    )
    extension.event(NOTE_CHANGED)(NoteChanged)
    return extension


def configured_event_log(config: BasicMemoryConfig) -> EventLog:
    """The event log the config asks for: Redis when a URL is set, else in memory."""
    # Trigger: a Redis URL is configured.
    # Why: Redis shares one log across processes and keeps cursors across restarts.
    # Outcome: RedisEventLog; otherwise this process's memory.
    if config.mcp_events_redis_url:
        # Deferred: the redis extra (Docket) is optional.
        from fastmcp_events.redis_log import RedisEventLog

        return RedisEventLog(config.mcp_events_redis_url, max_events=config.mcp_events_max_events)
    return InMemoryEventLog(config.mcp_events_max_events)


# --- Registering it on a server ---


_servers_with_note_events: WeakSet[FastMCP] = WeakSet()


def register_note_events(server: FastMCP, extension: NoteEventsExtension) -> None:
    """Give `server` its Events extension, once, before it serves.

    Nothing registers one at import. The composition root that builds the server
    chooses it: `bm mcp` registers the config default, and Cloud registers its own
    (its Redis log, webhooks and project check). A second registration on the same
    server is refused, so a server never carries two.
    """
    if server in _servers_with_note_events:
        raise RuntimeError(f"Server {server.name!r} already has its note events extension")
    server.add_extension(extension)
    _servers_with_note_events.add(server)


def register_default_note_events(server: FastMCP, config: BasicMemoryConfig) -> None:
    """Register the extension `config` describes, unless the server already has one."""
    # Trigger: the server already has an extension, from Cloud or an earlier call.
    # Why: a composition root that supplied its own must keep it.
    # Outcome: the existing extension stays; nothing is added.
    if server in _servers_with_note_events:
        return
    # Trigger: webhook delivery is turned on in config.
    # Why: webhooks need an auth provider and a subscription store, and the local
    #   server has neither by default.
    # Outcome: events/subscribe and events/unsubscribe exist only when it is on.
    register_note_events(
        server,
        note_events(
            log=configured_event_log(config),
            poll_interval_ms=config.mcp_events_poll_interval_ms,
            webhooks=WebhookDelivery() if config.mcp_events_webhooks else None,
        ),
    )
