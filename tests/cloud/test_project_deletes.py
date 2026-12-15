from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from basic_memory.services.project_deletes import (
    ProjectDeleteAcceptanceError,
    ProjectDeleteAcceptanceRequest,
    ProjectDeleteAcceptanceService,
    reactivate_accepted_project,
)
from basic_memory.models import Base as BasicMemoryBase
from basic_memory.models import Project
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.runtime.jobs import RuntimeJobId, RuntimeProjectDeleteJobRequest
from basic_memory.schemas.project_info import ProjectItem
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


@pytest_asyncio.fixture
async def tenant_session_maker() -> AsyncGenerator[async_sessionmaker[AsyncSession], None]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as connection:
        await connection.run_sync(BasicMemoryBase.metadata.create_all)

    try:
        yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    finally:
        await engine.dispose()


async def create_project(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    name: str = "Main",
    permalink: str = "main",
    external_id: str = "project-main",
    path: str = "basic-memory",
    # None mirrors the nullable column default; the accepted response maps it to False.
    is_default: bool | None = None,
    created_at: datetime | None = None,
) -> Project:
    async with session_maker() as session:
        project = Project(
            name=name,
            path=path,
            permalink=permalink,
            external_id=external_id,
            is_active=True,
            is_default=is_default,
        )
        # Pin created_at when a test needs a deterministic promotion order.
        if created_at is not None:
            project.created_at = created_at
        session.add(project)
        await session.commit()
        return project


class RecordingProjectDeleteEnqueuer:
    def __init__(self, job_id: RuntimeJobId = 123) -> None:
        self.job_id = job_id
        self.requests: list[RuntimeProjectDeleteJobRequest] = []

    async def enqueue_project_delete(
        self,
        request: RuntimeProjectDeleteJobRequest,
    ) -> RuntimeJobId:
        self.requests.append(request)
        return self.job_id


class FailingProjectDeleteEnqueuer:
    async def enqueue_project_delete(
        self,
        request: RuntimeProjectDeleteJobRequest,
    ) -> RuntimeJobId:
        raise RuntimeError("queue unavailable")


class DefaultChangingFailingEnqueuer:
    """A concurrent writer changes the workspace default, then the queue rejects."""

    def __init__(
        self,
        session_maker: async_sessionmaker[AsyncSession],
        *,
        new_default_project_id: int | None,
    ) -> None:
        self.session_maker = session_maker
        self.new_default_project_id = new_default_project_id

    async def enqueue_project_delete(
        self,
        request: RuntimeProjectDeleteJobRequest,
    ) -> RuntimeJobId:
        async with self.session_maker() as session:
            if self.new_default_project_id is None:
                # Emulate a writer clearing the flag without naming a replacement.
                for project in (await session.execute(select(Project))).scalars():
                    project.is_default = None
            else:
                # Real default-setter, so the concurrent change is realistic.
                await ProjectRepository().set_as_default(session, self.new_default_project_id)
            await session.commit()
        raise RuntimeError("queue unavailable")


@pytest.mark.asyncio
async def test_project_delete_acceptance_soft_deletes_and_queues_runtime_request(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    project = await create_project(tenant_session_maker)
    enqueuer = RecordingProjectDeleteEnqueuer()
    service = ProjectDeleteAcceptanceService(
        session_maker=tenant_session_maker,
        job_enqueuer=enqueuer,
    )

    result = await service.delete_project(
        ProjectDeleteAcceptanceRequest(
            project_external_id="project-main",
            delete_notes=True,
        )
    )

    async with tenant_session_maker() as session:
        stored_project = await session.get(Project, project.id)

    assert stored_project is not None
    assert stored_project.is_active is False
    assert enqueuer.requests == [
        RuntimeProjectDeleteJobRequest(
            project_id=project.id,
            project_external_id="project-main",
            project_name="Main",
            project_path="basic-memory",
            delete_notes=True,
        )
    ]
    assert result.to_response_payload()["job_id"] == "123"
    assert result.to_response_payload()["file_delete_status"] == "pending"
    assert result.old_project == ProjectItem(
        id=project.id,
        external_id="project-main",
        name="Main",
        path="basic-memory",
        is_default=False,
    )


@pytest.mark.asyncio
async def test_project_delete_acceptance_rejects_deleting_the_only_project(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # The default project can only be deleted when another active project can
    # inherit the flag. A sole project has no replacement, so the delete is
    # rejected before any soft delete happens.
    project = await create_project(tenant_session_maker, is_default=True)
    enqueuer = RecordingProjectDeleteEnqueuer()
    service = ProjectDeleteAcceptanceService(
        session_maker=tenant_session_maker,
        job_enqueuer=enqueuer,
    )

    with pytest.raises(ProjectDeleteAcceptanceError) as exc_info:
        await service.delete_project(
            ProjectDeleteAcceptanceRequest(
                project_external_id="project-main",
                delete_notes=True,
            )
        )

    async with tenant_session_maker() as session:
        stored_project = await session.get(Project, project.id)

    assert exc_info.value.status_code == 400
    assert "only project" in exc_info.value.detail
    assert stored_project is not None
    assert stored_project.is_active is True
    assert enqueuer.requests == []


@pytest.mark.asyncio
async def test_project_delete_acceptance_promotes_replacement_default(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # Deleting the default project hands the flag to another active project so
    # the workspace always resolves a default for project-less writes.
    default_project = await create_project(
        tenant_session_maker,
        is_default=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    sibling = await create_project(
        tenant_session_maker,
        name="Notes",
        permalink="notes",
        external_id="project-notes",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    enqueuer = RecordingProjectDeleteEnqueuer()
    service = ProjectDeleteAcceptanceService(
        session_maker=tenant_session_maker,
        job_enqueuer=enqueuer,
    )

    result = await service.delete_project(
        ProjectDeleteAcceptanceRequest(
            project_external_id="project-main",
            delete_notes=False,
        )
    )

    async with tenant_session_maker() as session:
        deleted = await session.get(Project, default_project.id)
        promoted = await session.get(Project, sibling.id)

    assert deleted is not None
    assert deleted.is_active is False
    assert not deleted.is_default
    assert promoted is not None
    assert promoted.is_default is True
    assert len(enqueuer.requests) == 1
    # The accepted response still describes the project that was removed.
    assert result.old_project.external_id == "project-main"


@pytest.mark.asyncio
async def test_project_delete_acceptance_promotes_oldest_active_project(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # When several projects could inherit the default, the oldest active one
    # wins so the promotion is deterministic.
    await create_project(
        tenant_session_maker,
        is_default=True,
        created_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    older = await create_project(
        tenant_session_maker,
        name="Older",
        permalink="older",
        external_id="project-older",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    newer = await create_project(
        tenant_session_maker,
        name="Newer",
        permalink="newer",
        external_id="project-newer",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    service = ProjectDeleteAcceptanceService(
        session_maker=tenant_session_maker,
        job_enqueuer=RecordingProjectDeleteEnqueuer(),
    )

    await service.delete_project(
        ProjectDeleteAcceptanceRequest(
            project_external_id="project-main",
            delete_notes=False,
        )
    )

    async with tenant_session_maker() as session:
        promoted_older = await session.get(Project, older.id)
        promoted_newer = await session.get(Project, newer.id)

    assert promoted_older is not None
    assert promoted_older.is_default is True
    assert promoted_newer is not None
    assert not promoted_newer.is_default


@pytest.mark.asyncio
async def test_project_delete_acceptance_reactivates_project_when_enqueue_fails(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    project = await create_project(tenant_session_maker)
    service = ProjectDeleteAcceptanceService(
        session_maker=tenant_session_maker,
        job_enqueuer=FailingProjectDeleteEnqueuer(),
    )

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await service.delete_project(
            ProjectDeleteAcceptanceRequest(
                project_external_id="project-main",
                delete_notes=True,
            )
        )

    async with tenant_session_maker() as session:
        stored_project = await session.get(Project, project.id)

    assert stored_project is not None
    assert stored_project.is_active is True


@pytest.mark.asyncio
async def test_project_delete_acceptance_restores_default_when_enqueue_fails(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # A failed enqueue means the delete did not happen, so the workspace default
    # must stay on the project the caller tried to delete.
    default_project = await create_project(
        session_maker,
        is_default=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    await create_project(
        session_maker,
        name="Notes",
        permalink="notes",
        external_id="project-notes",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    service = ProjectDeleteAcceptanceService(
        session_maker=session_maker,
        job_enqueuer=FailingProjectDeleteEnqueuer(),
    )

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await service.delete_project(
            ProjectDeleteAcceptanceRequest(
                project_external_id="project-main",
                delete_notes=True,
            )
        )

    async with session_maker() as session:
        defaults = (
            (
                await session.execute(
                    select(Project).where(Project.is_default.is_(True), Project.is_active.is_(True))
                )
            )
            .scalars()
            .all()
        )
        restored = await session.get(Project, default_project.id)

    assert restored is not None
    assert restored.is_active is True
    assert [project.id for project in defaults] == [default_project.id]


@pytest.mark.asyncio
async def test_project_delete_acceptance_preserves_concurrent_default_when_enqueue_fails(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # A writer that sets another default while the queue is refusing is newer
    # than our promotion, so the compensation re-activates without stealing it.
    main = await create_project(
        session_maker,
        is_default=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    notes = await create_project(
        session_maker,
        name="Notes",
        permalink="notes",
        external_id="project-notes",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    archive = await create_project(
        session_maker,
        name="Archive",
        permalink="archive",
        external_id="project-archive",
        created_at=datetime(2026, 3, 1, tzinfo=UTC),
    )
    service = ProjectDeleteAcceptanceService(
        session_maker=session_maker,
        job_enqueuer=DefaultChangingFailingEnqueuer(
            session_maker,
            new_default_project_id=archive.id,
        ),
    )

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await service.delete_project(
            ProjectDeleteAcceptanceRequest(
                project_external_id="project-main",
                delete_notes=True,
            )
        )

    async with session_maker() as session:
        restored_main = await session.get(Project, main.id)
        promoted_notes = await session.get(Project, notes.id)
        concurrent_archive = await session.get(Project, archive.id)

    assert restored_main is not None
    assert restored_main.is_active is True
    assert restored_main.is_default is not True
    assert promoted_notes is not None
    assert promoted_notes.is_default is not True
    assert concurrent_archive is not None
    assert concurrent_archive.is_default is True


@pytest.mark.asyncio
async def test_project_delete_acceptance_restores_sole_default_when_enqueue_fails(
    session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # No row holds the flag after the concurrent clear, so the restored project
    # takes it back to keep the workspace resolving exactly one active default.
    default_project = await create_project(
        session_maker,
        is_default=True,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )
    await create_project(
        session_maker,
        name="Notes",
        permalink="notes",
        external_id="project-notes",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    service = ProjectDeleteAcceptanceService(
        session_maker=session_maker,
        job_enqueuer=DefaultChangingFailingEnqueuer(
            session_maker,
            new_default_project_id=None,
        ),
    )

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await service.delete_project(
            ProjectDeleteAcceptanceRequest(
                project_external_id="project-main",
                delete_notes=True,
            )
        )

    async with session_maker() as session:
        defaults = (
            (
                await session.execute(
                    select(Project).where(Project.is_default.is_(True), Project.is_active.is_(True))
                )
            )
            .scalars()
            .all()
        )
        restored = await session.get(Project, default_project.id)

    assert restored is not None
    assert restored.is_active is True
    assert [project.id for project in defaults] == [default_project.id]


@pytest.mark.asyncio
async def test_reactivate_accepted_project_ignores_a_missing_project(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    """A project hard-deleted before the queue refused leaves nothing to restore."""
    project = await create_project(tenant_session_maker, is_default=True)

    await reactivate_accepted_project(
        tenant_session_maker,
        project_id=project.id + 100,
        promoted_project_id=project.id,
    )

    async with tenant_session_maker() as session:
        stored = await session.get(Project, project.id)
    assert stored is not None
    assert stored.is_active is True
    assert stored.is_default is True


LOCK_WAIT_TIMEOUT_SECONDS = 10.0
LOCK_WAIT_POLL_SECONDS = 0.05
COMPENSATION_TIMEOUT_SECONDS = 15.0


async def wait_until_a_session_waits_on_a_lock(
    session_maker: async_sessionmaker[AsyncSession],
    *,
    holder_pid: int,
) -> None:
    """Block until Postgres reports a session waiting for a row lock.

    The compensation is the only other writer here, so its wait on the promoting
    project's row is the handshake: the test commits its default change only after
    the database confirms the wait, never after a fixed delay.
    """
    deadline = time.monotonic() + LOCK_WAIT_TIMEOUT_SECONDS
    while True:
        async with session_maker() as session:
            waiting = (
                (
                    await session.execute(
                        text(
                            "SELECT pid FROM pg_stat_activity "
                            "WHERE datname = current_database() "
                            "AND wait_event_type = 'Lock' "
                            "AND pid != :holder_pid"
                        ),
                        {"holder_pid": holder_pid},
                    )
                )
                .scalars()
                .all()
            )
        if waiting:
            return
        assert time.monotonic() < deadline, (
            f"no session waited on a lock within {LOCK_WAIT_TIMEOUT_SECONDS}s"
        )
        await asyncio.sleep(LOCK_WAIT_POLL_SECONDS)


@pytest.mark.postgres
@pytest.mark.asyncio
async def test_compensation_keeps_a_default_committed_while_it_waited(
    session_maker: async_sessionmaker[AsyncSession],
    db_backend: str,
) -> None:
    """A default committed during the compensation's lock wait wins.

    Deleting the default promotes the next active project; when the queue then
    refuses, the compensation restores the deleted project. A writer that makes a
    third project default while that compensation waits on the promoted row commits
    after the locking statement's snapshot was taken, so a predicate over the
    default flag never sees it. Before the fix the compensation took the flag back
    as well and left two active defaults.
    """
    if db_backend != "postgres":
        pytest.skip("row-lock snapshots are PostgreSQL-only; set BASIC_MEMORY_TEST_POSTGRES=1")

    main = await create_project(
        session_maker, is_default=True, created_at=datetime(2026, 1, 1, tzinfo=UTC)
    )
    promoted = await create_project(
        session_maker,
        name="Notes",
        permalink="notes",
        external_id="project-notes",
        created_at=datetime(2026, 2, 1, tzinfo=UTC),
    )
    concurrent = await create_project(
        session_maker,
        name="Archive",
        permalink="archive",
        external_id="project-archive",
        created_at=datetime(2026, 3, 1, tzinfo=UTC),
    )

    # The accepted delete: main is hidden and its flag handed to notes.
    async with session_maker() as session:
        await session.execute(
            update(Project).where(Project.id == main.id).values(is_active=False, is_default=None)
        )
        await session.execute(
            update(Project).where(Project.id == promoted.id).values(is_default=True)
        )
        await session.commit()

    compensation: asyncio.Task[None] | None = None
    try:
        async with session_maker() as writer:
            holder_pid = (await writer.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            # Uncommitted, as the reported race had it: archive becomes default,
            # which clears notes.
            await ProjectRepository().set_as_default(writer, concurrent.id)

            compensation = asyncio.create_task(
                reactivate_accepted_project(
                    session_maker,
                    project_id=main.id,
                    promoted_project_id=promoted.id,
                )
            )
            await wait_until_a_session_waits_on_a_lock(session_maker, holder_pid=holder_pid)
            await writer.commit()

        await asyncio.wait_for(compensation, timeout=COMPENSATION_TIMEOUT_SECONDS)
    finally:
        if compensation is not None and not compensation.done():
            compensation.cancel()

    async with session_maker() as session:
        state = (
            (
                await session.execute(
                    select(Project.id, Project.is_active, Project.is_default).order_by(Project.id)
                )
            )
            .tuples()
            .all()
        )

    # Only the newer concurrent choice keeps the flag; the refused delete is undone.
    assert state == [
        (main.id, True, None),
        (promoted.id, True, None),
        (concurrent.id, True, True),
    ]
