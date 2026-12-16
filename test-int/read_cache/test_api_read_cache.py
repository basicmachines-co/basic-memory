"""Full-stack API coverage against the real Redis read cache."""

from __future__ import annotations

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol, override
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import basic_memory.indexing.note_content_reconciler as note_content_reconciler
import basic_memory.services.note_content_writes as note_content_writes
from basic_memory import db
from basic_memory.deps import (
    get_chatgpt_importer_v2_external,
    get_index_file_executor_v2_external,
    get_note_content_query_service,
    get_read_cache,
)
from basic_memory.indexing.note_content_read_repair_runner import (
    NoteContentReadRepairFile,
    NoteContentReadRepairTarget,
)
from basic_memory.indexing.models import FileIndexResult
from basic_memory.index.note_content_materialization import drain_pending_materializations
from basic_memory.models import NoteContent, Project
from basic_memory.models.knowledge import Entity
from basic_memory.read_cache import (
    NAMES,
    PROJECT,
    WORKSPACE_ENTRIES_PROJECT_ID,
    NoteGroup,
    ReadCacheChange,
    ReadCacheInvalidator,
    ReadCacheInvalidationStatus,
)
from basic_memory.read_cache.redis import EntryVersions, RedisReadCache
from basic_memory.repository import EntityRepository
from basic_memory.repository.note_content_repository import NoteContentRepository
from basic_memory.runtime.note_content import NOTE_CONTENT_BASE_CHECKSUM_HEADER
from basic_memory.schemas.directory import DirectoryListResponse, DirectoryNode
from basic_memory.schemas.v2 import EntityResolveRequest
from basic_memory.services.note_content_reads import NoteContentQueryService
from basic_memory.workspace_context import (
    WORKSPACE_SLUG_HEADER,
    WORKSPACE_TYPE_HEADER,
)


class RedisCacheHarness(Protocol):
    """Structural type for the real Redis fixture."""

    cache: RedisReadCache
    client: Redis
    namespace: str
    prefix: str


pytestmark = pytest.mark.redis


class FailingIndexFileExecutor:
    """Represent an indexer that fails after it may have committed entity state."""

    async def index_file(
        self,
        file_path: str,
        *,
        source: str,
    ) -> FileIndexResult:
        del file_path, source
        raise RuntimeError("partial direct index failure")


class PartiallyFailingImporter:
    """Overwrite one resource before reporting an import failure."""

    def __init__(self, target: Path) -> None:
        self.target = target

    async def import_data(
        self,
        source_data: object,
        destination_folder: str,
        **kwargs: object,
    ) -> None:
        del source_data, destination_folder, kwargs
        self.target.write_text("# Imported before failure\n", encoding="utf-8")
        raise RuntimeError("partial import failure")


class LocalReadRepairFileReader:
    """Read canonical project files through the hosted read-repair protocol."""

    async def read_note_content_repair_file(
        self,
        target: NoteContentReadRepairTarget[Project, Entity],
    ) -> NoteContentReadRepairFile | None:
        path = Path(target.project.path) / target.entity.file_path
        if not path.exists():
            return None
        stat = path.stat()
        return NoteContentReadRepairFile(
            markdown_content=path.read_text(encoding="utf-8"),
            observed_at=datetime.fromtimestamp(stat.st_mtime, timezone.utc),
        )


class NoAcceptedNoteContent:
    """Keep this resource on the file-first path for project-root cache coverage."""

    async def get_note_resource_with_read_repair(
        self,
        *,
        project_external_id: str,
        entity_external_id: str,
        session: AsyncSession,
        read_cache: ReadCacheInvalidator,
    ) -> None:
        del project_external_id, entity_external_id, session, read_cache
        return None


class DestinationObservingRedisReadCache(RedisReadCache):
    """Record how many target files exist at each real invalidation."""

    def __init__(
        self,
        *,
        client: Redis,
        namespace: str,
        prefix: str,
        destination_paths: tuple[Path, ...],
    ) -> None:
        super().__init__(client=client, namespace=namespace, prefix=prefix)
        self.destination_paths = destination_paths
        self.destination_counts: list[int] = []
        self.project_ids: list[str] = []

    @override
    async def invalidate(
        self,
        project_id: str,
        change: ReadCacheChange,
    ) -> ReadCacheInvalidationStatus:
        status = await super().invalidate(project_id, change)
        self.project_ids.append(project_id)
        self.destination_counts.append(
            sum(destination.exists() for destination in self.destination_paths)
        )
        return status


class AcceptedMoveObservingRedisReadCache(RedisReadCache):
    """Record how many notes the database has accepted at their destination per invalidation."""

    def __init__(
        self,
        *,
        client: Redis,
        namespace: str,
        prefix: str,
        session_maker: async_sessionmaker[AsyncSession],
        destination_paths: tuple[str, ...],
    ) -> None:
        super().__init__(client=client, namespace=namespace, prefix=prefix)
        self.session_maker = session_maker
        self.destination_paths = destination_paths
        self.accepted_counts: list[int] = []

    @override
    async def invalidate(
        self,
        project_id: str,
        change: ReadCacheChange,
    ) -> ReadCacheInvalidationStatus:
        status = await super().invalidate(project_id, change)
        async with db.scoped_session(self.session_maker) as session:
            accepted = await session.scalar(
                select(func.count())
                .select_from(NoteContent)
                .where(NoteContent.file_path.in_(self.destination_paths))
            )
        self.accepted_counts.append(int(accepted or 0))
        return status


class BlockingInvalidationRedisReadCache(RedisReadCache):
    """Hold one real invalidation so the request can be cancelled repeatedly."""

    def __init__(
        self,
        *,
        client: Redis,
        namespace: str,
        prefix: str,
    ) -> None:
        super().__init__(client=client, namespace=namespace, prefix=prefix)
        self.invalidation_started = asyncio.Event()
        self.release_invalidation = asyncio.Event()

    @override
    async def invalidate(
        self,
        project_id: str,
        change: ReadCacheChange,
    ) -> ReadCacheInvalidationStatus:
        self.invalidation_started.set()
        await self.release_invalidation.wait()
        return await super().invalidate(project_id, change)


def descendant_paths(node: DirectoryNode) -> set[str]:
    """Collect one directory response's complete path set."""
    paths = {node.directory_path}
    for child in node.children:
        paths.update(descendant_paths(child))
    return paths


async def _project_version(redis_cache: RedisCacheHarness, project_id: str) -> EntryVersions:
    """The project epoch: it moves whenever the whole project's reads are retired."""
    return await redis_cache.cache.versions(project_id, PROJECT)


@pytest.mark.asyncio
async def test_cancelled_committed_create_finishes_real_redis_invalidation(
    app: FastAPI,
    client: AsyncClient,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    test_project: Project,
    redis_cache: RedisCacheHarness,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation after commit waits for invalidation before propagating."""
    project_external_id = str(test_project.external_id)
    generation_before = await _project_version(redis_cache, project_external_id)
    blocking_cache = BlockingInvalidationRedisReadCache(
        client=redis_cache.client,
        namespace=redis_cache.namespace,
        prefix=redis_cache.prefix,
    )
    app.dependency_overrides[get_read_cache] = lambda: blocking_cache

    transaction_committed = asyncio.Event()
    hold_after_commit = asyncio.Event()
    original_transaction = note_content_writes.accepted_note_transaction

    @asynccontextmanager
    async def pause_after_commit(
        session_maker: async_sessionmaker[AsyncSession],
        *,
        lock_timeout_seconds: float = 0,
    ) -> AsyncIterator[AsyncSession]:
        async with original_transaction(
            session_maker, lock_timeout_seconds=lock_timeout_seconds
        ) as session:
            yield session
        transaction_committed.set()
        await hold_after_commit.wait()

    monkeypatch.setattr(
        note_content_writes,
        "accepted_note_transaction",
        pause_after_commit,
    )
    title = f"Cancelled committed create {uuid4()}"
    request_task = asyncio.create_task(
        client.post(
            f"/v2/projects/{project_external_id}/knowledge/entities",
            json={
                "title": title,
                "directory": "cache",
                "content": f"# {title}\n",
            },
        )
    )

    async with asyncio.timeout(5):
        await transaction_committed.wait()
    request_task.cancel()
    async with asyncio.timeout(5):
        await blocking_cache.invalidation_started.wait()

    # A second cancellation must not abandon the already-running cleanup.
    request_task.cancel()
    await asyncio.sleep(0)
    assert not request_task.done()

    blocking_cache.release_invalidation.set()
    with pytest.raises(asyncio.CancelledError):
        await request_task

    generation_after = await _project_version(redis_cache, project_external_id)
    assert generation_after != generation_before

    _, session_maker = engine_factory
    async with db.scoped_session(session_maker) as session:
        committed_entities = await EntityRepository(project_id=test_project.id).get_by_title(
            session,
            title,
        )
    assert len(committed_entities) == 1


@pytest.mark.asyncio
async def test_entity_and_resolve_cache_then_freshened_write_invalidates(
    cached_app: Any,
    client: AsyncClient,
    test_project: Project,
    redis_cache: RedisCacheHarness,
) -> None:
    """Pre-write freshening retires the note even when the following write is rejected."""
    project_external_id = str(test_project.external_id)
    project_url = f"/v2/projects/{project_external_id}"

    created_response = await client.post(
        f"{project_url}/knowledge/entities",
        json={
            "title": "Redis Cached Note",
            "directory": "cache",
            "content": "# Redis Cached Note\n\nVersion one.",
        },
    )
    assert created_response.status_code == 202
    created = created_response.json()
    entity_id = created["external_id"]
    entity_url = f"{project_url}/knowledge/entities/{entity_id}"
    note = NoteGroup(entity_id)
    await drain_pending_materializations()

    resolve_body = EntityResolveRequest(identifier=created["permalink"]).model_dump(mode="json")
    workspace_headers = {
        WORKSPACE_SLUG_HEADER: "team-paul",
        WORKSPACE_TYPE_HEADER: "organization",
    }
    for _ in range(2):
        entity_response = await client.get(entity_url)
        resolve_response = await client.request(
            "QUERY", f"{project_url}/knowledge/resolve", json=resolve_body
        )
        workspace_resolve_response = await client.request(
            "QUERY",
            f"{project_url}/knowledge/resolve",
            headers=workspace_headers,
            json=resolve_body,
        )

    # The workspace permalink context is part of the key: both resolves were filled
    # separately and both now hit.
    assert entity_response.headers["x-redis-cache"] == "HIT"
    assert resolve_response.headers["x-redis-cache"] == "HIT"
    assert workspace_resolve_response.headers["x-redis-cache"] == "HIT"
    note_before = await redis_cache.cache.versions(project_external_id, note)

    disk_path = Path(test_project.path) / created["file_path"]
    disk_path.write_text(
        "# Redis Cached Note\n\nExternally edited before rejected update.",
        encoding="utf-8",
    )
    rejected_response = await client.put(
        entity_url,
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: "stale-checksum"},
        json={
            "title": "Redis Cached Note",
            "directory": "cache",
            "content": "# Redis Cached Note\n\nRejected replacement.",
        },
    )
    assert rejected_response.status_code == 409
    note_after_freshen = await redis_cache.cache.versions(project_external_id, note)
    assert note_after_freshen != note_before

    freshened_entity = await client.get(entity_url)
    assert freshened_entity.headers["x-redis-cache"] == "MISS"
    assert "Externally edited" in freshened_entity.json()["content"]
    freshened_resource = await client.get(f"{project_url}/resource/{entity_id}")
    assert "Externally edited" in freshened_resource.text

    edited_response = await client.patch(
        entity_url,
        json={"operation": "append", "content": "\n\nVersion two."},
    )
    assert edited_response.status_code == 202
    assert await redis_cache.cache.versions(project_external_id, note) != note_after_freshen

    refreshed_entity = await client.get(entity_url)
    assert refreshed_entity.headers["x-redis-cache"] == "MISS"
    assert "Externally edited" in refreshed_entity.json()["content"]
    assert "Version two." in refreshed_entity.json()["content"]


@pytest.mark.asyncio
async def test_entity_cache_then_mtime_only_freshened_write_invalidates(
    cached_app: Any,
    client: AsyncClient,
    test_project: Project,
    redis_cache: RedisCacheHarness,
) -> None:
    """A metadata-only freshen retires the note and republishes its new file time.

    No bytes move here, so nothing but the freshen's own pass can carry the file's
    earlier mtime into the entity and into the cached read: a skip that certified
    "unchanged" from equal checksums left both the cache version and the served
    timestamp where they were.
    """
    project_external_id = str(test_project.external_id)
    project_url = f"/v2/projects/{project_external_id}"

    created_response = await client.post(
        f"{project_url}/knowledge/entities",
        json={
            "title": "Redis Mtime Note",
            "directory": "cache",
            "content": "# Redis Mtime Note\n\nVersion one.",
        },
    )
    assert created_response.status_code == 202
    created = created_response.json()
    entity_id = created["external_id"]
    entity_url = f"{project_url}/knowledge/entities/{entity_id}"
    note = NoteGroup(entity_id)
    await drain_pending_materializations()

    resolve_body = EntityResolveRequest(identifier=created["permalink"]).model_dump(mode="json")
    workspace_headers = {
        WORKSPACE_SLUG_HEADER: "team-paul",
        WORKSPACE_TYPE_HEADER: "organization",
    }
    for _ in range(2):
        entity_response = await client.get(entity_url)
        resolve_response = await client.request(
            "QUERY", f"{project_url}/knowledge/resolve", json=resolve_body
        )
        workspace_resolve_response = await client.request(
            "QUERY",
            f"{project_url}/knowledge/resolve",
            headers=workspace_headers,
            json=resolve_body,
        )

    assert entity_response.headers["x-redis-cache"] == "HIT"
    assert resolve_response.headers["x-redis-cache"] == "HIT"
    assert workspace_resolve_response.headers["x-redis-cache"] == "HIT"
    note_before = await redis_cache.cache.versions(project_external_id, note)

    # Metadata only: identical bytes, a file time one hour earlier.
    disk_path = Path(test_project.path) / created["file_path"]
    bytes_before = disk_path.read_bytes()
    target = time.time() - 3600
    os.utime(disk_path, (target, target))
    assert disk_path.read_bytes() == bytes_before

    rejected_response = await client.put(
        entity_url,
        headers={NOTE_CONTENT_BASE_CHECKSUM_HEADER: "stale-checksum"},
        json={
            "title": "Redis Mtime Note",
            "directory": "cache",
            "content": "# Redis Mtime Note\n\nRejected replacement.",
        },
    )
    assert rejected_response.status_code == 409
    assert await redis_cache.cache.versions(project_external_id, note) != note_before

    freshened_entity = await client.get(entity_url)
    assert freshened_entity.headers["x-redis-cache"] == "MISS"
    assert "Version one." in freshened_entity.json()["content"]
    assert datetime.fromisoformat(freshened_entity.json()["updated_at"]).timestamp() == (
        pytest.approx(target, abs=1)
    )


@pytest.mark.asyncio
async def test_directory_reads_cache_then_project_invalidation_refreshes(
    cached_app: Any,
    client: AsyncClient,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    test_project: Project,
    redis_cache: RedisCacheHarness,
) -> None:
    """Tree, structure, and paginated list reads share real project invalidation."""
    project_external_id = str(test_project.external_id)
    project_url = f"/v2/projects/{project_external_id}"
    repository = EntityRepository(project_id=test_project.id)
    _, session_maker = engine_factory

    async with db.scoped_session(session_maker) as session:
        await repository.add(
            session,
            Entity(
                title="Existing cached directory note",
                note_type="note",
                content_type="text/markdown",
                file_path="cache-surface/existing.md",
                checksum="existing-cached-directory-checksum",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        )
        await repository.add(
            session,
            Entity(
                title="Zebra cached directory note",
                note_type="note",
                content_type="text/markdown",
                file_path="cache-surface/second.md",
                checksum="second-cached-directory-checksum",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        )

    tree_url = f"{project_url}/directory/tree"
    structure_url = f"{project_url}/directory/structure"
    list_url = f"{project_url}/directory/list"
    list_params = {
        "dir_name": "/cache-surface",
        "depth": 2,
        "page": 1,
        "page_size": 200,
    }

    first_tree_response = await client.get(tree_url)
    first_structure_response = await client.get(structure_url)
    first_list_response = await client.get(list_url, params=list_params)
    title_desc_response = await client.get(
        list_url,
        params={**list_params, "sort": "title_desc"},
    )
    assert first_tree_response.status_code == 200
    assert first_structure_response.status_code == 200
    assert first_list_response.status_code == 200
    assert title_desc_response.status_code == 200

    first_tree = DirectoryNode.model_validate(first_tree_response.json())
    first_structure = DirectoryNode.model_validate(first_structure_response.json())
    first_list = DirectoryListResponse.model_validate(first_list_response.json())
    title_desc_list = DirectoryListResponse.model_validate(title_desc_response.json())
    assert "/cache-surface/after-cache" not in descendant_paths(first_tree)
    assert "/cache-surface/after-cache" not in descendant_paths(first_structure)
    assert "/cache-surface/after-cache" not in {node.directory_path for node in first_list.nodes}
    assert [node.title for node in first_list.nodes] == [
        "Existing cached directory note",
        "Zebra cached directory note",
    ]
    assert [node.title for node in title_desc_list.nodes] == [
        "Zebra cached directory note",
        "Existing cached directory note",
    ]

    async with db.scoped_session(session_maker) as session:
        await repository.add(
            session,
            Entity(
                title="Added after directory cache fill",
                note_type="note",
                content_type="text/markdown",
                file_path="cache-surface/after-cache/new.md",
                checksum="added-after-directory-cache-checksum",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        )

    cached_tree_response = await client.get(tree_url)
    cached_structure_response = await client.get(structure_url)
    cached_list_response = await client.get(list_url, params=list_params)
    cached_title_desc_response = await client.get(
        list_url,
        params={**list_params, "sort": "title_desc"},
    )
    for response in (
        cached_tree_response,
        cached_structure_response,
        cached_list_response,
        cached_title_desc_response,
    ):
        assert response.headers["x-redis-cache"] == "HIT"
    assert cached_tree_response.json() == first_tree_response.json()
    assert cached_structure_response.json() == first_structure_response.json()
    assert cached_list_response.json() == first_list_response.json()
    assert cached_title_desc_response.json() == title_desc_response.json()

    await redis_cache.cache.invalidate_project(project_external_id)

    refreshed_tree = DirectoryNode.model_validate((await client.get(tree_url)).json())
    refreshed_structure = DirectoryNode.model_validate((await client.get(structure_url)).json())
    refreshed_list = DirectoryListResponse.model_validate(
        (await client.get(list_url, params=list_params)).json()
    )

    assert "/cache-surface/after-cache" in descendant_paths(refreshed_tree)
    assert "/cache-surface/after-cache" in descendant_paths(refreshed_structure)
    assert "/cache-surface/after-cache" in {node.directory_path for node in refreshed_list.nodes}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_path", "content_type", "body"),
    [
        ("cache/plain.txt", "text/plain", b"Plain text is cached as bytes."),
        ("cache/resource-note.md", "text/markdown", b"# Markdown resources keep their type\n"),
        # Not valid UTF-8: the SDK replays a body as text, so only the typed
        # envelope keeps these bytes intact.
        ("cache/pixel.png", "image/png", b"\x89PNG\r\n\x1a\n\xff\xfe\x00binary"),
    ],
)
async def test_resources_are_cached_byte_exact_with_their_media_type(
    cached_app: Any,
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    file_path: str,
    content_type: str,
    body: bytes,
) -> None:
    """A repeat resource read is a hit that returns the same bytes and media type."""
    project_external_id = str(test_project.external_id)
    disk_path = Path(test_project.path) / file_path
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    disk_path.write_bytes(body)

    repository = EntityRepository(project_id=test_project.id)
    _, session_maker = engine_factory
    async with db.scoped_session(session_maker) as session:
        entity = await repository.add(
            session,
            Entity(
                title=Path(file_path).name,
                note_type="file",
                content_type=content_type,
                file_path=file_path,
                checksum=f"{file_path}-checksum",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        )

    resource_url = f"/v2/projects/{project_external_id}/resource/{entity.external_id}"
    first = await client.get(resource_url)
    second = await client.get(resource_url)
    revalidated = await client.get(resource_url, headers={"if-none-match": second.headers["etag"]})

    assert (first.headers["x-redis-cache"], second.headers["x-redis-cache"]) == ("MISS", "HIT")
    assert first.content == second.content == body
    assert first.headers["content-type"] == second.headers["content-type"]
    assert second.headers["content-type"].startswith(content_type)
    assert second.headers["accept-ranges"] == "bytes"
    assert revalidated.status_code == 304


@pytest.mark.asyncio
async def test_a_note_edit_retires_its_cached_resource(
    cached_app: Any, client: AsyncClient, test_project: Project
) -> None:
    """A note's resource lives in the note's group, so editing the note retires it."""
    project_url = f"/v2/projects/{test_project.external_id}"
    created = await client.post(
        f"{project_url}/knowledge/entities",
        json={"title": "Resource Note", "directory": "cache", "content": "Version one."},
    )
    assert created.status_code == 202, created.text
    await drain_pending_materializations()
    resource_url = f"{project_url}/resource/{created.json()['external_id']}"
    assert (await client.get(resource_url)).headers["x-redis-cache"] == "MISS"
    assert (await client.get(resource_url)).headers["x-redis-cache"] == "HIT"

    patch = await client.patch(
        f"{project_url}/knowledge/entities/{created.json()['external_id']}",
        json={"operation": "append", "content": "\n\nVersion two."},
    )
    assert patch.status_code == 202, patch.text
    await drain_pending_materializations()

    after = await client.get(resource_url)
    assert after.headers["x-redis-cache"] == "MISS"
    assert "Version two." in after.text
    assert after.headers["content-type"].startswith("text/markdown")


@pytest.mark.asyncio
async def test_project_root_change_invalidates_cached_markdown_resource(
    app: FastAPI,
    client: AsyncClient,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    test_project: Project,
    redis_cache: RedisCacheHarness,
    tmp_path: Path,
) -> None:
    """A stable project/entity UUID cannot retain bytes from the previous root."""
    app.dependency_overrides[get_read_cache] = lambda: redis_cache.cache
    app.dependency_overrides[get_note_content_query_service] = NoAcceptedNoteContent
    project_external_id = str(test_project.external_id)
    file_path = "cache/project-root.md"
    old_disk_path = Path(test_project.path) / file_path
    old_disk_path.parent.mkdir(parents=True, exist_ok=True)
    old_disk_path.write_text("# Old project root\n", encoding="utf-8")

    new_root = tmp_path / "new-project-root"
    new_disk_path = new_root / file_path
    new_disk_path.parent.mkdir(parents=True, exist_ok=True)
    new_disk_path.write_text("# New project root\n", encoding="utf-8")

    repository = EntityRepository(project_id=test_project.id)
    _, session_maker = engine_factory
    async with db.scoped_session(session_maker) as session:
        entity = await repository.add(
            session,
            Entity(
                title="project-root.md",
                note_type="file",
                content_type="text/markdown",
                file_path=file_path,
                checksum="project-root-checksum",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        )

    project_url = f"/v2/projects/{project_external_id}"
    resource_url = f"{project_url}/resource/{entity.external_id}"
    cached_response = await client.get(resource_url)
    assert cached_response.status_code == 200
    assert cached_response.text == "# Old project root\n"
    generation_before = await _project_version(redis_cache, project_external_id)

    move_response = await client.patch(
        project_url,
        json={"path": str(new_root)},
    )

    assert move_response.status_code == 200
    generation_after = await _project_version(redis_cache, project_external_id)
    assert generation_after != generation_before
    refreshed_response = await client.get(resource_url)
    assert refreshed_response.status_code == 200
    assert refreshed_response.text == "# New project root\n"


@pytest.mark.asyncio
async def test_direct_index_failure_invalidates_real_redis(
    app: FastAPI,
    test_project: Project,
    redis_cache: RedisCacheHarness,
) -> None:
    """A partial direct index commit cannot retain the previous cache generation."""
    app.dependency_overrides[get_read_cache] = lambda: redis_cache.cache
    app.dependency_overrides[get_index_file_executor_v2_external] = FailingIndexFileExecutor
    project_external_id = str(test_project.external_id)
    generation_before = await _project_version(redis_cache, project_external_id)
    file_path = "cache/direct-index-failure.md"
    disk_path = Path(test_project.path) / file_path
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    disk_path.write_text("# Partial direct index\n", encoding="utf-8")

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as failure_client:
        response = await failure_client.post(
            f"/v2/projects/{project_external_id}/knowledge/index-file",
            json={"file_path": file_path},
        )

    assert response.status_code == 500
    generation_after = await _project_version(redis_cache, project_external_id)
    assert generation_after != generation_before


@pytest.mark.asyncio
async def test_partial_import_failure_invalidates_cached_resource_in_real_redis(
    app: FastAPI,
    client: AsyncClient,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    test_project: Project,
    redis_cache: RedisCacheHarness,
) -> None:
    """File writes from a failed import cannot retain cached pre-import bytes."""
    app.dependency_overrides[get_read_cache] = lambda: redis_cache.cache
    project_external_id = str(test_project.external_id)
    file_path = "cache/partial-import.md"
    disk_path = Path(test_project.path) / file_path
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    disk_path.write_text("# Before import\n", encoding="utf-8")

    repository = EntityRepository(project_id=test_project.id)
    _, session_maker = engine_factory
    async with db.scoped_session(session_maker) as session:
        entity = await repository.add(
            session,
            Entity(
                title="partial-import.md",
                note_type="note",
                content_type="text/markdown",
                file_path=file_path,
                checksum="partial-import-checksum",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        )

    resource_url = f"/v2/projects/{project_external_id}/resource/{entity.external_id}"
    cached_response = await client.get(resource_url)
    assert cached_response.status_code == 200
    assert cached_response.text == "# Before import\n"
    generation_before = await _project_version(redis_cache, project_external_id)
    app.dependency_overrides[get_chatgpt_importer_v2_external] = lambda: PartiallyFailingImporter(
        disk_path
    )

    response = await client.post(
        f"/v2/projects/{project_external_id}/import/chatgpt",
        files={"file": ("conversations.json", b"[]", "application/json")},
    )

    assert response.status_code == 500
    generation_after = await _project_version(redis_cache, project_external_id)
    assert generation_after != generation_before
    refreshed_response = await client.get(resource_url)
    assert refreshed_response.status_code == 200
    assert refreshed_response.text == "# Imported before failure\n"


@pytest.mark.asyncio
async def test_import_invalidates_after_each_written_file_in_real_redis(
    app: FastAPI,
    client: AsyncClient,
    test_project: Project,
    redis_cache: RedisCacheHarness,
) -> None:
    """Each imported file advances Redis before the next item is processed."""
    project_external_id = str(test_project.external_id)
    destination_directory = "cache/import-per-file"
    destination_paths = tuple(
        Path(test_project.path) / destination_directory / "note" / f"{name}.md"
        for name in ("First import", "Second import")
    )
    observing_cache = DestinationObservingRedisReadCache(
        client=redis_cache.client,
        namespace=redis_cache.namespace,
        prefix=redis_cache.prefix,
        destination_paths=destination_paths,
    )
    app.dependency_overrides[get_read_cache] = lambda: observing_cache
    source_data = b"\n".join(
        json.dumps(
            {
                "type": "entity",
                "name": name,
                "entityType": "note",
                "observations": [],
            }
        ).encode()
        for name in ("First import", "Second import")
    )

    response = await client.post(
        f"/v2/projects/{project_external_id}/import/memory-json",
        files={"file": ("memory.json", source_data, "application/json")},
        data={"directory": destination_directory},
    )

    assert response.status_code == 200
    assert response.json()["entities"] == 2
    assert observing_cache.destination_counts[:2] == [1, 2]
    assert observing_cache.project_ids[:2] == [project_external_id, project_external_id]
    assert all(destination.exists() for destination in destination_paths)


@pytest.mark.asyncio
async def test_resource_read_repair_invalidates_cached_entity_in_real_redis(
    app: FastAPI,
    client: AsyncClient,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    test_project: Project,
    redis_cache: RedisCacheHarness,
) -> None:
    """A resource-triggered note_content repair retires that note's cached response."""
    app.dependency_overrides[get_read_cache] = lambda: redis_cache.cache
    project_external_id = str(test_project.external_id)
    file_path = "cache/read-repair.md"
    disk_path = Path(test_project.path) / file_path
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    disk_path.write_text("# Read repair\n\nCanonical file content.\n", encoding="utf-8")

    repository = EntityRepository(project_id=test_project.id)
    _, session_maker = engine_factory
    async with db.scoped_session(session_maker) as session:
        entity = await repository.add(
            session,
            Entity(
                title="Read repair",
                note_type="note",
                content_type="text/markdown",
                file_path=file_path,
                checksum="read-repair-checksum",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        )

    project_url = f"/v2/projects/{project_external_id}"
    entity_url = f"{project_url}/knowledge/entities/{entity.external_id}"
    resource_url = f"{project_url}/resource/{entity.external_id}"
    cached_entity = await client.get(entity_url)
    assert cached_entity.status_code == 200
    assert cached_entity.json().get("db_version") is None
    generation_before = await redis_cache.cache.versions(
        project_external_id, NoteGroup(str(entity.external_id))
    )

    query_service = NoteContentQueryService(
        session_maker=session_maker,
        read_repair_file_reader=LocalReadRepairFileReader(),
    )
    app.dependency_overrides[get_note_content_query_service] = lambda: query_service

    repaired_resource = await client.get(resource_url)
    assert repaired_resource.status_code == 200
    assert repaired_resource.text == "# Read repair\n\nCanonical file content.\n"
    generation_after = await redis_cache.cache.versions(
        project_external_id, NoteGroup(str(entity.external_id))
    )
    assert generation_after != generation_before

    refreshed_entity = await client.get(entity_url)
    assert refreshed_entity.status_code == 200
    assert refreshed_entity.json()["db_version"] == 1
    assert "Canonical file content." in refreshed_entity.json()["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("read_method", ["entity", "resource"])
async def test_cancelled_committed_read_repair_finishes_real_redis_invalidation(
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    test_project: Project,
    redis_cache: RedisCacheHarness,
    read_method: Literal["entity", "resource"],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation during read-repair transaction exit waits for invalidation."""
    project_external_id = str(test_project.external_id)
    file_path = "cache/cancelled-read-repair.md"
    markdown_content = "# Cancelled read repair\n\nCommitted canonical content.\n"
    disk_path = Path(test_project.path) / file_path
    disk_path.parent.mkdir(parents=True, exist_ok=True)
    disk_path.write_text(markdown_content, encoding="utf-8")

    repository = EntityRepository(project_id=test_project.id)
    _, session_maker = engine_factory
    async with db.scoped_session(session_maker) as session:
        entity = await repository.add(
            session,
            Entity(
                title="Cancelled read repair",
                note_type="note",
                content_type="text/markdown",
                file_path=file_path,
                checksum="cancelled-read-repair-checksum",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            ),
        )

    blocking_cache = BlockingInvalidationRedisReadCache(
        client=redis_cache.client,
        namespace=redis_cache.namespace,
        prefix=redis_cache.prefix,
    )
    generation_before = await redis_cache.cache.versions(
        project_external_id, NoteGroup(str(entity.external_id))
    )
    transaction_committed = asyncio.Event()
    hold_after_commit = asyncio.Event()
    original_scoped_session = note_content_reconciler.db.scoped_session

    @asynccontextmanager
    async def pause_after_repair_commit(
        scoped_session_maker: async_sessionmaker[AsyncSession],
        session: AsyncSession | None = None,
    ) -> AsyncIterator[AsyncSession]:
        async with original_scoped_session(scoped_session_maker, session) as scoped_session:
            yield scoped_session
        if transaction_committed.is_set():
            return

        async with original_scoped_session(scoped_session_maker) as verification_session:
            repaired = await NoteContentRepository(project_id=test_project.id).get_by_entity_id(
                verification_session,
                entity.id,
            )
        if repaired is not None:
            transaction_committed.set()
            await hold_after_commit.wait()

    monkeypatch.setattr(
        note_content_reconciler.db,
        "scoped_session",
        pause_after_repair_commit,
    )

    query_service = NoteContentQueryService(
        session_maker=session_maker,
        read_repair_file_reader=LocalReadRepairFileReader(),
    )
    if read_method == "entity":
        read_repair = query_service.get_note_entity_payload_with_read_repair(
            project_external_id=project_external_id,
            entity_external_id=entity.external_id,
            read_cache=blocking_cache,
        )
    else:
        read_repair = query_service.get_note_resource_with_read_repair(
            project_external_id=project_external_id,
            entity_external_id=entity.external_id,
            read_cache=blocking_cache,
        )
    request_task = asyncio.create_task(read_repair)

    async with asyncio.timeout(5):
        await transaction_committed.wait()
    request_task.cancel()
    async with asyncio.timeout(5):
        await blocking_cache.invalidation_started.wait()

    # A second cancellation must not abandon the already-running generation bump.
    request_task.cancel()
    await asyncio.sleep(0)
    assert not request_task.done()

    blocking_cache.release_invalidation.set()
    with pytest.raises(asyncio.CancelledError):
        await request_task

    generation_after = await redis_cache.cache.versions(
        project_external_id, NoteGroup(str(entity.external_id))
    )
    assert generation_after != generation_before

    async with db.scoped_session(session_maker) as session:
        repaired = await NoteContentRepository(project_id=test_project.id).get_by_entity_id(
            session,
            entity.id,
        )
    assert repaired is not None
    assert repaired.db_version == 1
    assert repaired.markdown_content == markdown_content


@pytest.mark.asyncio
async def test_directory_move_invalidates_after_each_committed_file_in_real_redis(
    app: FastAPI,
    client: AsyncClient,
    test_project: Project,
    redis_cache: RedisCacheHarness,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """Each accepted note move advances Redis before the next directory item is processed."""
    project_external_id = str(test_project.external_id)
    project_url = f"/v2/projects/{project_external_id}"
    created_paths: list[str] = []
    for title in ("First directory move", "Second directory move"):
        response = await client.post(
            f"{project_url}/knowledge/entities",
            json={
                "title": title,
                "directory": "move-source",
                "content": f"# {title}\n",
            },
        )
        assert response.status_code == 202
        created_paths.append(response.json()["file_path"])

    destination_paths = tuple(
        source_path.replace("move-source/", "move-destination/", 1) for source_path in created_paths
    )
    # Reads serve accepted note content, so the generation must advance once each move's
    # accepted state commits; the bytes reach the new path afterwards.
    observing_cache = AcceptedMoveObservingRedisReadCache(
        client=redis_cache.client,
        namespace=redis_cache.namespace,
        prefix=redis_cache.prefix,
        session_maker=engine_factory[1],
        destination_paths=destination_paths,
    )
    app.dependency_overrides[get_read_cache] = lambda: observing_cache
    # Each note move is a name change: it retires name lookups and the moved notes,
    # not the whole project.
    names_before = await redis_cache.cache.versions(project_external_id, NAMES)

    response = await client.post(
        f"{project_url}/knowledge/move-directory",
        json={
            "source_directory": "move-source",
            "destination_directory": "move-destination",
        },
    )

    assert response.status_code == 200
    assert response.json()["successful_moves"] == 2
    # One accepted move can invalidate more than once (accept, then materialization), but
    # the first note's invalidations all land before the second note is accepted.
    counts = observing_cache.accepted_counts
    assert (counts[0], counts[-1]) == (1, 2)
    assert counts == sorted(counts)
    assert all((Path(test_project.path) / path).exists() for path in destination_paths)
    names_after = await redis_cache.cache.versions(project_external_id, NAMES)
    assert names_after != names_before


@pytest.mark.asyncio
async def test_project_resolve_is_cached_workspace_wide_until_projects_change(
    cached_app: Any,
    client: AsyncClient,
    test_project: Project,
    redis_cache: RedisCacheHarness,
) -> None:
    """Every cloud-mode tool call resolves its project first; repeats are cache hits.

    The answer depends on the whole set of projects, so it is kept under the reserved
    workspace entries id and any project change retires it.
    """
    body = {"identifier": test_project.name}
    first = await client.request("QUERY", "/v2/projects/resolve", json=body)
    second = await client.request("QUERY", "/v2/projects/resolve", json=body)

    assert first.status_code == 200
    assert (first.headers["x-redis-cache"], second.headers["x-redis-cache"]) == ("MISS", "HIT")
    assert second.json()["external_id"] == str(test_project.external_id)

    # A miss is never stored as an answer.
    unknown = {"identifier": f"no-such-project-{uuid4()}"}
    for _ in range(2):
        missing = await client.request("QUERY", "/v2/projects/resolve", json=unknown)
        assert missing.status_code == 404

    # Changing the default retires every cached project resolve.
    workspace_before = await _project_version(redis_cache, WORKSPACE_ENTRIES_PROJECT_ID)
    default_response = await client.put(f"/v2/projects/{test_project.external_id}/default")
    assert default_response.status_code == 200
    assert await _project_version(redis_cache, WORKSPACE_ENTRIES_PROJECT_ID) != workspace_before

    after = await client.request("QUERY", "/v2/projects/resolve", json=body)
    assert after.headers["x-redis-cache"] == "MISS"
    assert after.json()["is_default"] is True
