from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from basic_memory.services.project_deletes import (
    ProjectDeleteAcceptanceRequest,
    ProjectDeleteAcceptanceService,
)
from basic_memory.models import Base as BasicMemoryBase
from basic_memory.models import Project
from basic_memory.runtime.jobs import RuntimeJobId, RuntimeProjectDeleteJobRequest
from basic_memory.schemas.project_info import ProjectItem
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


class DefaultRacingFailingEnqueuer:
    """Choose a new default, then fail the enqueue, as a concurrent writer would."""

    def __init__(
        self,
        *,
        session_maker: async_sessionmaker[AsyncSession],
        project_id: int,
    ) -> None:
        self._session_maker = session_maker
        self._project_id = project_id

    async def enqueue_project_delete(
        self,
        request: RuntimeProjectDeleteJobRequest,
    ) -> RuntimeJobId:
        async with self._session_maker() as session:
            chosen = await session.get(Project, self._project_id)
            assert chosen is not None
            chosen.is_default = True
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
async def test_project_delete_acceptance_deletes_the_only_project(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # A sole project — even the default one — is deletable. The row keeps the
    # legacy flag it had: the preference lives in config, not here.
    project = await create_project(tenant_session_maker, is_default=True)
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
    assert stored_project.is_default is True
    assert len(enqueuer.requests) == 1
    assert result.old_project == ProjectItem(
        id=project.id,
        external_id="project-main",
        name="Main",
        path="basic-memory",
        is_default=True,
    )


@pytest.mark.asyncio
async def test_project_delete_acceptance_changes_no_other_project(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # Deleting a default project promotes nothing and clears nothing: every row
    # keeps the flag it had, whatever its age or position.
    default_project = await create_project(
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
        deleted = await session.get(Project, default_project.id)
        untouched_older = await session.get(Project, older.id)
        untouched_newer = await session.get(Project, newer.id)

    assert deleted is not None
    assert deleted.is_active is False
    assert deleted.is_default is True
    assert untouched_older is not None
    assert untouched_older.is_active is True
    assert not untouched_older.is_default
    assert untouched_newer is not None
    assert untouched_newer.is_active is True
    assert not untouched_newer.is_default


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
async def test_project_delete_acceptance_restores_the_default_flag_on_rejection(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # A rejected delete puts the project back with the default flag it held: the
    # person asked to delete it, not to lose their default.
    project = await create_project(tenant_session_maker, is_default=True)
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
    assert stored_project.is_default is True


@pytest.mark.asyncio
async def test_project_delete_rejection_never_rewrites_the_legacy_flag(
    tenant_session_maker: async_sessionmaker[AsyncSession],
) -> None:
    # A set_default that lands between the accept and the rejection is a separate
    # choice: the restoring write touches only is_active, so neither row's legacy
    # flag is read or rewritten and the soft-deleted row is active again.
    project = await create_project(tenant_session_maker, is_default=True)
    sibling = await create_project(
        tenant_session_maker,
        name="Notes",
        permalink="notes",
        external_id="project-notes",
    )
    service = ProjectDeleteAcceptanceService(
        session_maker=tenant_session_maker,
        job_enqueuer=DefaultRacingFailingEnqueuer(
            session_maker=tenant_session_maker,
            project_id=sibling.id,
        ),
    )

    with pytest.raises(RuntimeError, match="queue unavailable"):
        await service.delete_project(
            ProjectDeleteAcceptanceRequest(
                project_external_id="project-main",
                delete_notes=True,
            )
        )

    async with tenant_session_maker() as session:
        restored_project = await session.get(Project, project.id)
        chosen_project = await session.get(Project, sibling.id)

    assert restored_project is not None
    assert restored_project.is_active is True
    assert restored_project.is_default is True
    assert chosen_project is not None
    assert chosen_project.is_default is True
