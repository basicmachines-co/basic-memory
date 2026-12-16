"""MCP Events: note.changed, emitted after each journal row commits (#2244).

These run the real server through the FastMCP client with the Events extension. Notes
change through bm_* tools or straight in storage; when the journal row commits, the
server emits one event that carries the row's position, checksum and note type.

Emits run on a publisher task after the commit, so a poll right after a write can
come back before the event is in the log. `poll_until` waits for the expected count.
"""

import functools
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, override
from uuid import UUID

import anyio
import pytest
from fastapi import FastAPI
from fastmcp import Client, FastMCP
from fastmcp.utilities.tests import asgi_client
from fastmcp_events import (
    EventsClientExtension,
    WebhookDelivery,
    list_events,
    poll_events_mcp,
    subscribe_events,
)
from fastmcp_events.log import InMemoryEventLog
from fastmcp_events.redis_log import RedisEventLog
from fastmcp_events.extension import Event
from loguru import logger
from mcp.shared.exceptions import MCPError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import basic_memory.mcp.tools  # noqa: F401  # registers bm_write, bm_move, bm_delete
from basic_memory.deps.services import get_note_content_mutation_service
from basic_memory.index.local_project import LocalProjectIndexRunner
from basic_memory.mcp.events import (
    NOTE_CHANGED,
    configured_event_log,
    note_events,
    publish_note_changes,
    publishing_note_changes,
    register_default_note_events,
    register_note_events,
)
from basic_memory.mcp.server import mcp
from basic_memory.models import Project
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.runtime.note_change_feed import NoteChangeBatch, stash_note_changes
from basic_memory.runtime.project_partition import (
    RuntimeAcceptedProjectNoteChange,
    RuntimeProjectNoteOperation,
)
from basic_memory.services.note_content_writes import (
    NoteContentMutationActorContext,
    NoteContentMutationKind,
    NoteContentMutationService,
)

SIGNED_IN_USER_ID = UUID("22222222-2222-4222-8222-222222222222")


@pytest.fixture(autouse=True)
def served_note_events(app_config) -> None:
    """Register the config default on the shared server, as `bm mcp` does at startup."""
    register_default_note_events(mcp, app_config)


def events_client() -> Client[Any]:
    return Client(mcp, extensions=[EventsClientExtension()])


async def write(mcp_client: Client[Any], **arguments: Any) -> dict[str, Any]:
    result = await mcp_client.call_tool("bm_write", {"output_format": "json", **arguments})
    # bm_write returns text or JSON, so the JSON arrives wrapped as {"result": ...}.
    assert isinstance(result.structured_content, dict)
    return result.structured_content["result"]


async def poll(
    mcp_client: Client[Any], arguments: dict[str, Any], cursor: str | None, **options: Any
):
    return await poll_events_mcp(mcp_client, NOTE_CHANGED, arguments, cursor=cursor, **options)


async def poll_until(
    mcp_client: Client[Any], arguments: dict[str, Any], cursor: str | None, count: int
) -> list[Any]:
    """Poll from `cursor` until `count` events have arrived, and return them."""
    events: list[Any] = []
    with anyio.fail_after(10):
        while len(events) < count:
            result = await poll(mcp_client, arguments, cursor)
            events.extend(result.events)
            cursor = result.cursor
            if len(events) < count:
                await anyio.sleep(0.02)
    assert len(events) == count
    return events


async def index(
    project_repository: ProjectRepository,
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
) -> None:
    """Run the project index, which journals what changed straight in storage."""
    await LocalProjectIndexRunner(
        project_repository=project_repository, session_maker=session_maker
    ).index_project(project.id, force_full=True)


class SignedInPerson:
    """Attribute every write to one signed-in person, as a hosted runtime does.

    The origin stays unknown (no actor kind or name), like a write from the web app,
    unless the test names one.
    """

    def __init__(
        self,
        *,
        author: str | None = None,
        actor_kind: str | None = None,
        actor_name: str | None = None,
    ) -> None:
        self.author = author
        self.actor_kind = actor_kind
        self.actor_name = actor_name

    def resolve_mutation_actor(
        self,
        *,
        mutation_kind: NoteContentMutationKind,
        requested: NoteContentMutationActorContext,
    ) -> NoteContentMutationActorContext:
        return NoteContentMutationActorContext(
            user_profile_id=SIGNED_IN_USER_ID,
            source=requested.source,
            actor_kind=self.actor_kind,
            actor_name=self.actor_name,
            author=self.author,
        )


def sign_in(app: FastAPI, person: SignedInPerson | None = None) -> None:
    """Resolve every mutation through `person`, as a hosted runtime does."""

    # FastAPI reads the override's parameters through __wrapped__, so the real
    # dependency's wiring still builds the service this override decorates.
    @functools.wraps(get_note_content_mutation_service)
    async def attributed_service(**dependencies: Any) -> NoteContentMutationService:
        service = await get_note_content_mutation_service(**dependencies)
        service.actor_resolver = person or SignedInPerson()
        return service

    app.dependency_overrides[get_note_content_mutation_service] = attributed_service


@pytest.fixture
def signed_in(app: FastAPI) -> None:
    sign_in(app)


# --- Delivery ---


@pytest.mark.asyncio
async def test_push_delivers_a_write_at_once(client, test_project, app_config):
    async with events_client() as mcp_client:
        start = await poll(mcp_client, {"project": test_project.name}, None)
        subscription = subscribe_events(
            mcp_client,
            NOTE_CHANGED,
            {"project": test_project.name},
            cursor=start.cursor,
            delivery="push",
        )
        received: list[tuple[float, Any]] = []

        async def receive() -> None:
            async for event in subscription:
                received.append((anyio.current_time(), event))
                return

        with anyio.fail_after(15):
            async with anyio.create_task_group() as tg:
                tg.start_soon(receive)
                written = await write(
                    mcp_client,
                    identifier="notes/plan.md",
                    content="# Plan",
                    project=test_project.name,
                )
                written_at = anyio.current_time()

    [(arrived_at, event)] = received
    # Push wakes on the log's append, not on the poll interval.
    assert arrived_at - written_at < app_config.mcp_events_poll_interval_ms / 1000 / 5
    assert event.name == NOTE_CHANGED
    assert event.data["operation"] == "created"
    assert event.data["file_path"] == "notes/plan.md"
    assert event.data["checksum"] == written["checksum"]
    assert event.data["permalink"] == written["permalink"]
    assert event.data["note_type"] == "note"
    assert event.data["source"] == "api"
    assert event.data["project_id"] == test_project.external_id
    assert event.event_id == f"{test_project.external_id}:{event.data['position']}"
    # No signed-in person behind a local write: the id is null, not left out.
    assert event.data["user_id"] is None


@pytest.mark.asyncio
async def test_poll_resumes_from_a_cursor_with_consecutive_positions(client, test_project):
    arguments = {"project": test_project.name}
    async with events_client() as mcp_client:
        start = await poll(mcp_client, arguments, None)
        assert start.events == []

        # Three changes land while the client is away.
        for name in ("a", "b", "c"):
            await write(
                mcp_client, identifier=f"notes/{name}.md", content=name, project=test_project.name
            )
        await poll_until(mcp_client, arguments, start.cursor, 3)

        first = await poll(mcp_client, arguments, start.cursor, max_events=2)
        rest = await poll(mcp_client, arguments, first.cursor)
        caught_up = await poll(mcp_client, arguments, rest.cursor)

    assert [e.data["file_path"] for e in first.events] == ["notes/a.md", "notes/b.md"]
    assert first.has_more is True
    assert [e.data["file_path"] for e in rest.events] == ["notes/c.md"]
    assert rest.has_more is False
    positions = [e.data["position"] for e in [*first.events, *rest.events]]
    assert positions == [positions[0], positions[0] + 1, positions[0] + 2]
    assert caught_up.events == [] and caught_up.cursor == rest.cursor


@pytest.mark.asyncio
async def test_push_and_poll_over_streamable_http_without_auth(client, test_project):
    """The server has no auth provider; poll and push need none."""
    arguments = {"project": test_project.name}
    async with asgi_client(
        mcp, transport="streamable-http", extensions=[EventsClientExtension()]
    ) as http_client:
        start = await poll(http_client, arguments, None)
        subscription = subscribe_events(
            http_client, NOTE_CHANGED, arguments, cursor=start.cursor, delivery="push"
        )
        received: list[Any] = []

        async def receive() -> None:
            async for event in subscription:
                received.append(event)
                return

        with anyio.fail_after(15):
            async with anyio.create_task_group() as tg:
                tg.start_soon(receive)
                await write(
                    http_client, identifier="notes/http.md", content="H", project=test_project.name
                )
        polled = await poll(http_client, arguments, start.cursor)

    [pushed] = received
    assert pushed.data["file_path"] == "notes/http.md"
    assert [e.event_id for e in polled.events] == [pushed.event_id]


# --- Projects ---


@pytest.mark.asyncio
async def test_a_subscription_sees_only_its_project(client, test_project, tmp_path_factory):
    other_path = tmp_path_factory.mktemp("other")
    async with events_client() as mcp_client:
        await mcp_client.call_tool("bm_project_create", {"name": "other", "path": str(other_path)})
        start = await poll(mcp_client, {"project": test_project.name}, None)
        other_start = await poll(mcp_client, {"project": "other"}, None)

        await write(mcp_client, identifier="notes/x.md", content="X", project="other")
        await write(mcp_client, identifier="notes/y.md", content="Y", project=test_project.name)

        [mine] = await poll_until(mcp_client, {"project": test_project.name}, start.cursor, 1)
        [theirs] = await poll_until(mcp_client, {"project": "other"}, other_start.cursor, 1)

    assert mine.data["file_path"] == "notes/y.md"
    assert theirs.data["file_path"] == "notes/x.md"
    assert theirs.data["project_id"] != test_project.external_id


@pytest.mark.asyncio
async def test_an_unknown_project_is_not_found(client, test_project):
    async with events_client() as mcp_client:
        with pytest.raises(MCPError, match="Project not found") as raised:
            await poll(mcp_client, {"project": "no-such-project"}, None)

    assert raised.value.error.code == -32023
    assert raised.value.error.data == {"kind": "project"}


@pytest.mark.asyncio
async def test_project_is_required(client, test_project):
    async with events_client() as mcp_client:
        with pytest.raises(MCPError, match="project"):
            await poll(mcp_client, {}, None)


# --- Operations, storage changes and filters ---


@pytest.mark.asyncio
async def test_moved_and_deleted_notes(client, test_project):
    arguments = {"project": test_project.name}
    async with events_client() as mcp_client:
        start = await poll(mcp_client, arguments, None)
        await write(mcp_client, identifier="drafts/x.md", content="X", project=test_project.name)
        await mcp_client.call_tool(
            "bm_move",
            {
                "identifier": "drafts/x.md",
                "destination": "final/x.md",
                "project": test_project.name,
            },
        )
        await mcp_client.call_tool(
            "bm_delete", {"identifier": "final/x.md", "project": test_project.name}
        )
        created, moved, deleted = await poll_until(mcp_client, arguments, start.cursor, 3)

        deletes = await poll(mcp_client, {**arguments, "operations": ["deleted"]}, start.cursor)
        # The move's old path is in drafts/, so it matches a drafts/ subscription.
        drafts = await poll(mcp_client, {**arguments, "path": "drafts"}, start.cursor)
        everything = await poll(mcp_client, arguments, start.cursor)

    assert created.data["operation"] == "created"
    assert (
        moved.data["operation"],
        moved.data["previous_file_path"],
        moved.data["file_path"],
    ) == ("moved", "drafts/x.md", "final/x.md")
    assert (deleted.data["operation"], deleted.data["file_path"]) == ("deleted", "final/x.md")
    assert deleted.data["note_id"] == moved.data["note_id"]
    assert [e.data["operation"] for e in deletes.events] == ["deleted"]
    assert [e.data["operation"] for e in drafts.events] == ["created", "moved"]
    # Skipped events still move the cursor.
    assert deletes.cursor == drafts.cursor == everything.cursor


@pytest.mark.asyncio
async def test_a_local_editor_edit_and_a_pdf(
    client, test_project, project_repository, session_maker
):
    arguments = {"project": test_project.name}
    async with events_client() as mcp_client:
        start = await poll(mcp_client, arguments, None)

        folder = Path(test_project.path) / "inbox"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "scan.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
        (folder / "edited.md").write_text("---\ntitle: Edited\ntype: plan\n---\n\n# Edited\n")
        await index(project_repository, session_maker, test_project)

        [event] = await poll_until(mcp_client, arguments, start.cursor, 1)
        # Nothing else arrives: the PDF gets no journal row, so it never becomes an event.
        await anyio.sleep(0.2)
        after = await poll(mcp_client, arguments, start.cursor)

    assert [e.event_id for e in after.events] == [event.event_id]
    assert event.data["file_path"] == "inbox/edited.md"
    assert event.data["source"] == "storage"
    assert event.data["actor"] is None
    assert event.data["user_id"] is None
    assert event.data["note_type"] == "plan"
    assert event.data["checksum"] is not None


@pytest.mark.asyncio
async def test_note_types_filter(client, test_project):
    arguments = {"project": test_project.name}
    async with events_client() as mcp_client:
        start = await poll(mcp_client, arguments, None)
        await write(
            mcp_client,
            identifier="notes/p.md",
            content="P",
            note_type="plan",
            project=test_project.name,
        )
        await write(mcp_client, identifier="notes/n.md", content="N", project=test_project.name)
        await poll_until(mcp_client, arguments, start.cursor, 2)

        plans = await poll(mcp_client, {**arguments, "note_types": ["plan"]}, start.cursor)

    assert [e.data["file_path"] for e in plans.events] == ["notes/p.md"]


# --- Missed events ---


@pytest.mark.asyncio
async def test_a_gap_in_positions_is_caught_up_with_bm_changes(
    client, test_project, project_repository, session_maker
):
    """A change made while no server runs gets a journal row but no event."""
    arguments = {"project": test_project.name}
    async with events_client() as mcp_client:
        start = await poll(mcp_client, arguments, None)
        await write(mcp_client, identifier="notes/a.md", content="A", project=test_project.name)
        [seen] = await poll_until(mcp_client, arguments, start.cursor, 1)
        cursor = (await poll(mcp_client, arguments, start.cursor)).cursor

    # The server is down; an editor saves a note and the next index journals it.
    (Path(test_project.path) / "notes" / "offline.md").write_text("# Offline\n")
    await index(project_repository, session_maker, test_project)

    async with events_client() as mcp_client:
        await write(mcp_client, identifier="notes/c.md", content="C", project=test_project.name)
        [after_gap] = await poll_until(mcp_client, arguments, cursor, 1)
        missed = await mcp_client.call_tool(
            "bm_changes",
            {
                "after": seen.data["position"],
                "output_format": "json",
                "project": test_project.name,
            },
        )

    last_seen = seen.data["position"]
    assert after_gap.data["position"] == last_seen + 2
    assert isinstance(missed.structured_content, dict)
    page = missed.structured_content["result"]
    assert [(c["position"], c["file_path"]) for c in page["changes"]] == [
        (last_seen + 1, "notes/offline.md"),
        (last_seen + 2, "notes/c.md"),
    ]
    assert page["next_after"] == last_seen + 2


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


class FirstAppendFails(InMemoryEventLog):
    """A log that refuses its first event, as Redis does when it is briefly down."""

    def __init__(self) -> None:
        super().__init__()
        self.refused = False

    @override
    async def append(self, name: str, event: Event) -> None:
        if not self.refused:
            self.refused = True
            raise ConnectionError("log unavailable")
        await super().append(name, event)


@pytest.mark.asyncio
async def test_a_failed_emit_is_logged_and_the_next_one_still_goes_out():
    log = FirstAppendFails()
    extension = note_events(log=log, poll_interval_ms=5000, serving=False)
    send, receive = anyio.create_memory_object_stream[NoteChangeBatch](1)
    start = await log.head(NOTE_CHANGED)
    warnings: list[Any] = []
    sink = logger.add(lambda message: warnings.append(message.record), level="WARNING")
    try:
        async with send:
            await send.send((change_at(7), change_at(8)))
        await publish_note_changes(extension, receive)
    finally:
        logger.remove(sink)

    read = await log.read(NOTE_CHANGED, start, count=10)
    assert [event.data["position"] for _, event in read.entries] == [8]
    [warning] = warnings
    assert warning["message"] == "note.changed emit failed"
    assert warning["extra"]["position"] == 7


@pytest.mark.asyncio
async def test_rows_committed_just_before_shutdown_are_still_emitted(
    session_maker: async_sessionmaker[AsyncSession],
):
    log = InMemoryEventLog()
    extension = note_events(log=log, poll_interval_ms=5000, serving=False)
    start = await log.head(NOTE_CHANGED)

    async with publishing_note_changes(extension):
        async with session_maker() as session:
            stash_note_changes(session, [change_at(9)])
            await session.commit()

    read = await log.read(NOTE_CHANGED, start, count=10)
    assert [event.data["position"] for _, event in read.entries] == [9]


# --- Who made the change ---


@pytest.mark.asyncio
async def test_a_signed_in_write_carries_the_persons_user_id(client, test_project, signed_in):
    arguments = {"project": test_project.name}
    async with events_client() as mcp_client:
        start = await poll(mcp_client, arguments, None)
        await write(mcp_client, identifier="notes/a.md", content="# A", project=test_project.name)
        [event] = await poll_until(mcp_client, arguments, start.cursor, 1)

    assert event.data["user_id"] == str(SIGNED_IN_USER_ID)
    # The person is known even when the write's origin is not.
    assert event.data["actor"] is None


@pytest.mark.asyncio
async def test_a_signed_in_write_names_the_person(client, test_project, app):
    sign_in(app, SignedInPerson(author="Ada Lovelace"))
    arguments = {"project": test_project.name}
    async with events_client() as mcp_client:
        start = await poll(mcp_client, arguments, None)
        await write(mcp_client, identifier="notes/a.md", content="# A", project=test_project.name)
        [event] = await poll_until(mcp_client, arguments, start.cursor, 1)

    # A web or OAuth write has no agent origin, so the trusted label makes the actor.
    assert event.data["actor"] == {"kind": "user", "name": "Ada Lovelace"}
    assert event.data["author"] == "Ada Lovelace"
    assert event.data["user_id"] == str(SIGNED_IN_USER_ID)


@pytest.mark.asyncio
async def test_an_agent_write_keeps_its_origin_and_carries_the_author_beside_it(
    client, test_project, app
):
    sign_in(
        app, SignedInPerson(author="Member via Key", actor_kind="agent", actor_name="board-key")
    )
    arguments = {"project": test_project.name}
    async with events_client() as mcp_client:
        start = await poll(mcp_client, arguments, None)
        await write(mcp_client, identifier="notes/a.md", content="# A", project=test_project.name)
        [event] = await poll_until(mcp_client, arguments, start.cursor, 1)

    # A composite API-key label is shown whole: the origin keeps its own kind and name.
    assert event.data["actor"] == {"kind": "agent", "name": "board-key"}
    assert event.data["author"] == "Member via Key"
    assert event.data["user_id"] == str(SIGNED_IN_USER_ID)


# --- What the server offers ---


@pytest.mark.asyncio
async def test_a_server_gets_exactly_one_events_extension(app_config):
    """Cloud registers its own; the default and a second registration cannot join it."""

    async def any_project(project: str) -> str:
        return project

    server = FastMCP("cloud")
    register_note_events(
        server,
        note_events(log=InMemoryEventLog(), poll_interval_ms=1234, project_access=any_project),
    )
    # What `bm mcp` does at startup leaves Cloud's extension in place.
    register_default_note_events(server, app_config)
    with pytest.raises(RuntimeError, match="already has its note events extension"):
        register_note_events(server, note_events(log=InMemoryEventLog(), poll_interval_ms=5000))

    async with Client(server, extensions=[EventsClientExtension()]) as client:
        [event_type] = await list_events(client)
        polled = await poll_events_mcp(client, NOTE_CHANGED, {"project": "p"})

    assert event_type.name == NOTE_CHANGED
    assert polled.next_poll_ms == 1234


@pytest.mark.asyncio
async def test_list_offers_poll_and_push_without_webhooks(client):
    async with events_client() as mcp_client:
        [event_type] = await list_events(mcp_client)

    assert event_type.name == NOTE_CHANGED
    assert event_type.delivery == ["poll", "push"]
    assert event_type.input_schema is not None
    assert event_type.input_schema["required"] == ["project"]
    assert set(event_type.input_schema["properties"]) == {
        "project",
        "operations",
        "path",
        "note_types",
    }


def test_webhooks_are_offered_only_when_configured() -> None:
    def methods(extension) -> set[str]:
        return {binding.method for binding in extension.methods()}

    def built(webhooks: WebhookDelivery | None) -> Sequence[str]:
        return sorted(
            methods(note_events(log=InMemoryEventLog(), poll_interval_ms=2000, webhooks=webhooks))
        )

    assert "events/subscribe" not in built(None)
    assert {"events/subscribe", "events/unsubscribe"} <= set(built(WebhookDelivery()))


def test_the_log_is_in_memory_unless_redis_is_configured(app_config) -> None:
    log = configured_event_log(app_config.model_copy(update={"mcp_events_max_events": 3}))

    assert isinstance(log, InMemoryEventLog)
    assert log.max_events == 3


def test_the_log_is_redis_when_a_url_is_configured(app_config) -> None:
    log = configured_event_log(
        app_config.model_copy(
            update={"mcp_events_redis_url": "redis://localhost:6379/0", "mcp_events_max_events": 5}
        )
    )

    # Constructing it connects to nothing; the server's lifespan opens it.
    assert isinstance(log, RedisEventLog)
    assert log.max_events == 5
