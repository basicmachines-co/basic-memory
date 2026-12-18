"""Tests for the NoteContentRepository."""

from datetime import datetime, timedelta, timezone

import pytest

from basic_memory import db
from basic_memory.models import Entity, NoteContent, Project
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.repository.note_content_repository import (
    AcceptedNoteContentVersions,
    AcceptedNoteContentWrite,
    NoteContentRepository,
    NoteContentVersionConflict,
)
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.runtime.project_partition import (
    RuntimeAcceptedProjectNoteChange,
    RuntimeProjectNoteOperation,
)
from typing import Any


def build_note_content_payload(entity_id: int) -> dict[str, Any]:
    """Build a minimal payload for note_content writes."""
    return {
        "entity_id": entity_id,
        "project_id": -1,
        "external_id": "stale-external-id",
        "file_path": "stale/path.md",
        "markdown_content": "# Materialized content",
        "db_version": 1,
        "db_checksum": "db-checksum-1",
        "file_version": None,
        "file_checksum": None,
        "file_write_status": "pending",
        "last_source": "api",
        "updated_at": datetime.now(timezone.utc),
        "file_updated_at": None,
        "last_materialization_error": None,
        "last_materialization_attempt_at": None,
    }


@pytest.mark.asyncio
async def test_create_and_lookup_note_content(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Create note_content and read it back through each supported lookup."""
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        created = await repository.create(session, build_note_content_payload(sample_entity.id))

        assert created.entity_id == sample_entity.id
        assert created.project_id == sample_entity.project_id
        assert created.external_id == sample_entity.external_id
        assert created.file_path == sample_entity.file_path

        by_entity = await repository.get_by_entity_id(session, sample_entity.id)
        by_external = await repository.get_by_external_id(session, sample_entity.external_id)
        by_path = await repository.get_by_file_path(session, sample_entity.file_path)

    assert by_entity is not None
    assert by_external is not None
    assert by_path is not None
    assert by_entity.entity_id == created.entity_id
    assert by_external.entity_id == created.entity_id
    assert by_path.entity_id == created.entity_id


@pytest.mark.asyncio
async def test_accept_write_inserts_pending_snapshot(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Accepted DB-first note writes should insert pending materialization state."""
    repository = NoteContentRepository(project_id=test_project.id)
    updated_at = datetime.now(timezone.utc)

    async with db.scoped_session(session_maker) as session:
        created = await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# Accepted content",
                db_version=1,
                db_checksum="db-checksum-1",
                last_source="api",
                updated_at=updated_at,
            ),
        )

    assert created.entity_id == sample_entity.id
    assert created.project_id == sample_entity.project_id
    assert created.external_id == sample_entity.external_id
    assert created.file_path == sample_entity.file_path
    assert created.markdown_content == "# Accepted content"
    assert created.db_version == 1
    assert created.db_checksum == "db-checksum-1"
    assert created.file_write_status == "pending"
    assert created.last_source == "api"
    assert created.file_version is None
    assert created.file_checksum is None
    assert created.file_updated_at is None
    assert created.last_materialization_error is None
    assert created.last_materialization_attempt_at is None


@pytest.mark.asyncio
async def test_accept_write_updates_snapshot_without_forgetting_file_state(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """A newer accepted DB write should preserve last materialized file metadata."""
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))
        current = await repository.get_by_entity_id(session, sample_entity.id)
        assert current is not None
        current.file_version = 3
        current.file_checksum = "file-checksum-3"
        current.file_write_status = "external_change_detected"
        current.last_materialization_error = "conflict"
        current.last_materialization_attempt_at = datetime.now(timezone.utc)
        await session.flush()

        updated_at = datetime.now(timezone.utc)
        updated = await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# New accepted content",
                db_version=2,
                db_checksum="db-checksum-2",
                last_source="mcp",
                updated_at=updated_at,
            ),
        )

    assert updated.entity_id == sample_entity.id
    assert updated.markdown_content == "# New accepted content"
    assert updated.db_version == 2
    assert updated.db_checksum == "db-checksum-2"
    assert updated.file_write_status == "pending"
    assert updated.last_source == "mcp"
    assert updated.updated_at == updated_at
    assert updated.last_materialization_error is None
    assert updated.last_materialization_attempt_at is None
    assert updated.file_version == 3
    assert updated.file_checksum == "file-checksum-3"


@pytest.mark.asyncio
async def test_accept_write_strips_nul_bytes(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Postgres text cannot store U+0000, so accept_write must never bind one.

    Runs on both backends. On Postgres the raw value is exactly what asyncpg rejects
    with ``CharacterNotInRepertoireError`` (basic-memory-cloud#2289), so the Postgres
    pass is what proves the error path is gone. On SQLite the NUL would be stored
    happily, so the assertions are on the stored text rather than on the absence of an
    exception — that is what makes the test load-bearing on both.

    Covers both the insert path and the compare-and-set update path.
    """
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        created = await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# Note\x00body",
                db_version=1,
                db_checksum="db-checksum-1",
                last_source="api",
                updated_at=datetime.now(timezone.utc),
            ),
        )
        assert created.markdown_content == "# Notebody"

        updated = await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# Note\x00body v2\x00",
                db_version=2,
                db_checksum="db-checksum-2",
                last_source="api",
                updated_at=datetime.now(timezone.utc),
            ),
        )
        assert updated.markdown_content == "# Notebody v2"

    async with db.scoped_session(session_maker) as session:
        stored = await repository.get_by_entity_id(session, sample_entity.id)

    assert stored is not None
    assert stored.markdown_content == "# Notebody v2"
    assert stored.db_version == 2


@pytest.mark.asyncio
async def test_update_state_fields_strips_nul_bytes(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """The Core UPDATE paths of update_state_fields must not bind a NUL either."""
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))

        # Compare-and-set branch: a raw Core UPDATE that bypasses the ORM.
        updated = await repository.update_state_fields(
            session,
            sample_entity.id,
            expected_db_version=1,
            markdown_content="# Set\x00branch",
        )
        assert updated is not None
        assert updated.markdown_content == "# Setbranch"

        # Plain setattr branch.
        updated = await repository.update_state_fields(
            session,
            sample_entity.id,
            markdown_content="# Attr\x00branch",
        )
        assert updated is not None
        assert updated.markdown_content == "# Attrbranch"


@pytest.mark.asyncio
async def test_accept_write_rejects_stale_db_version(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """A write planned against a stale prior db_version loses the optimistic race."""
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))  # v1

        # First writer advances v1 -> v2.
        await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# winner v2",
                db_version=2,
                db_checksum="db-checksum-winner",
                last_source="api",
                updated_at=datetime.now(timezone.utc),
            ),
        )

        # A second writer also planned v2 from the now-stale v1 read; the
        # compare-and-set must refuse it instead of clobbering the winner.
        with pytest.raises(NoteContentVersionConflict):
            await repository.accept_write(
                session,
                AcceptedNoteContentWrite(
                    entity_id=sample_entity.id,
                    markdown_content="# stale loser v2",
                    db_version=2,
                    db_checksum="db-checksum-loser",
                    last_source="mcp",
                    updated_at=datetime.now(timezone.utc),
                ),
            )

        survivor = await repository.get_by_entity_id(session, sample_entity.id)
        assert survivor is not None
        assert survivor.markdown_content == "# winner v2"
        assert survivor.db_checksum == "db-checksum-winner"


@pytest.mark.asyncio
async def test_accept_write_reuses_the_row_and_identity_its_caller_holds(
    session_maker,
    test_project: Project,
    sample_entity,
    monkeypatch: pytest.MonkeyPatch,
):
    """The locked caller's row and entity replace the two reads accept_write would do."""

    async def no_reload(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("accept_write reloaded a row its caller already held")

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))
        current = await repository.get_by_entity_id(session, sample_entity.id)
        assert current is not None
        entity = await session.get(Entity, sample_entity.id)
        assert entity is not None

        monkeypatch.setattr(NoteContentRepository, "select_by_id", no_reload)
        monkeypatch.setattr(NoteContentRepository, "_load_entity_identity", no_reload)
        updated_at = datetime.now(timezone.utc)
        updated = await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# Reused row",
                db_version=2,
                db_checksum="db-checksum-2",
                last_source="api",
                updated_at=updated_at,
            ),
            existing_note_content=current,
            identity_entity=entity,
        )

    assert updated is current
    assert updated.markdown_content == "# Reused row"
    assert updated.db_version == 2
    assert updated.db_checksum == "db-checksum-2"


@pytest.mark.asyncio
async def test_accept_write_still_refuses_a_stale_row_its_caller_holds(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Reusing the caller's row skips a read, never the db_version compare-and-set."""
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))  # v1
        stale_row = await repository.get_by_entity_id(session, sample_entity.id)
        assert stale_row is not None
        entity = await session.get(Entity, sample_entity.id)
        assert entity is not None

        await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# winner v2",
                db_version=2,
                db_checksum="db-checksum-winner",
                last_source="api",
                updated_at=datetime.now(timezone.utc),
            ),
        )

        with pytest.raises(NoteContentVersionConflict):
            await repository.accept_write(
                session,
                AcceptedNoteContentWrite(
                    entity_id=sample_entity.id,
                    markdown_content="# stale loser v2",
                    db_version=2,
                    db_checksum="db-checksum-loser",
                    last_source="mcp",
                    updated_at=datetime.now(timezone.utc),
                ),
                existing_note_content=stale_row,
                identity_entity=entity,
            )

        survivor = await repository.get_by_entity_id(session, sample_entity.id)
        assert survivor is not None
        assert survivor.markdown_content == "# winner v2"


@pytest.mark.asyncio
async def test_accept_write_ignores_a_row_for_another_entity(
    session_maker,
    test_project: Project,
    sample_entity,
    monkeypatch: pytest.MonkeyPatch,
):
    """A row that is not this write's row falls back to the SELECT instead of being used."""
    repository = NoteContentRepository(project_id=test_project.id)
    calls: list[int] = []
    real_select = NoteContentRepository.select_by_id

    async def record_select(self: NoteContentRepository, session: Any, entity_id: int) -> Any:
        calls.append(entity_id)
        return await real_select(self, session, entity_id)

    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))
        current = await repository.get_by_entity_id(session, sample_entity.id)
        assert current is not None
        entity = await session.get(Entity, sample_entity.id)
        assert entity is not None
        foreign_row = NoteContent(
            entity_id=sample_entity.id + 1000,
            project_id=test_project.id,
            external_id="foreign",
            file_path="foreign/path.md",
            markdown_content="# Foreign",
            db_version=1,
            db_checksum="db-checksum-foreign",
            file_write_status="pending",
            last_source="api",
            updated_at=datetime.now(timezone.utc),
        )

        monkeypatch.setattr(NoteContentRepository, "select_by_id", record_select)
        updated = await repository.accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=sample_entity.id,
                markdown_content="# Fallback row",
                db_version=2,
                db_checksum="db-checksum-2",
                last_source="api",
                updated_at=datetime.now(timezone.utc),
            ),
            existing_note_content=foreign_row,
            identity_entity=entity,
        )

    assert calls == [sample_entity.id]
    assert updated is current
    assert updated.markdown_content == "# Fallback row"


@pytest.mark.asyncio
async def test_upsert_updates_existing_note_content(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Upsert should update the existing row instead of inserting a duplicate."""
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))

        updated_at = datetime.now(timezone.utc)
        updated = await repository.upsert(
            session,
            NoteContent(
                entity_id=sample_entity.id,
                project_id=test_project.id,
                external_id=sample_entity.external_id,
                file_path=sample_entity.file_path,
                markdown_content="# Updated materialized content",
                db_version=2,
                db_checksum="db-checksum-2",
                file_version=7,
                file_checksum="file-checksum-7",
                file_write_status="synced",
                last_source="reconciler",
                updated_at=updated_at,
                file_updated_at=updated_at,
                last_materialization_error="transient failure",
                last_materialization_attempt_at=updated_at,
            ),
        )

        assert updated.entity_id == sample_entity.id
        assert updated.markdown_content == "# Updated materialized content"
        assert updated.db_version == 2
        assert updated.db_checksum == "db-checksum-2"
        assert updated.file_version == 7
        assert updated.file_checksum == "file-checksum-7"
        assert updated.file_write_status == "synced"
        assert updated.last_source == "reconciler"
        assert updated.last_materialization_error == "transient failure"


@pytest.mark.asyncio
async def test_upsert_inserts_when_no_existing_row(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Upsert should insert a new row when the entity has no note_content yet."""
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        created = await repository.upsert(session, build_note_content_payload(sample_entity.id))

    assert created.entity_id == sample_entity.id
    assert created.project_id == sample_entity.project_id
    assert created.external_id == sample_entity.external_id
    assert created.file_path == sample_entity.file_path
    assert created.db_version == 1


@pytest.mark.asyncio
async def test_create_requires_entity_id(session_maker, test_project: Project):
    """Create should fail fast when note_content identity is missing."""
    repository = NoteContentRepository(project_id=test_project.id)

    with pytest.raises(ValueError, match="entity_id is required"):
        async with db.scoped_session(session_maker) as session:
            await repository.create(session, {"markdown_content": "# Missing entity"})


@pytest.mark.asyncio
async def test_upsert_preserves_existing_fields_for_partial_payload(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Partial upserts should only change explicit fields and preserve existing state."""
    repository = NoteContentRepository(project_id=test_project.id)
    payload = build_note_content_payload(sample_entity.id)
    payload["last_materialization_error"] = "stale failure"
    async with db.scoped_session(session_maker) as session:
        created = await repository.create(session, payload)

        updated_at = datetime.now(timezone.utc)
        updated = await repository.upsert(
            session,
            {
                "entity_id": sample_entity.id,
                "markdown_content": "# Partially updated content",
                "db_version": 2,
                "updated_at": updated_at,
                "last_materialization_error": None,
            },
        )

        assert updated.markdown_content == "# Partially updated content"
        assert updated.db_version == 2
        assert updated.db_checksum == created.db_checksum
        assert updated.file_write_status == created.file_write_status
        assert updated.last_source == created.last_source
        assert updated.last_materialization_error is None
        assert updated.file_path == sample_entity.file_path


@pytest.mark.asyncio
async def test_create_rejects_missing_entity(session_maker, test_project: Project):
    """Create should fail when the owning entity does not exist."""
    repository = NoteContentRepository(project_id=test_project.id)

    with pytest.raises(ValueError, match="Entity 999999 does not exist"):
        async with db.scoped_session(session_maker) as session:
            await repository.create(session, build_note_content_payload(999999))


@pytest.mark.asyncio
async def test_create_rejects_entity_from_another_project(session_maker, config_home):
    """Create should reject note_content writes across project boundaries."""
    project_repository = ProjectRepository()

    async with db.scoped_session(session_maker) as session:
        project_one = await project_repository.create(
            session,
            {
                "name": "project-one-boundary",
                "path": str(config_home / "project-one-boundary"),
                "is_active": True,
            },
        )
        project_two = await project_repository.create(
            session,
            {
                "name": "project-two-boundary",
                "path": str(config_home / "project-two-boundary"),
                "is_active": True,
            },
        )
        entity_repository = EntityRepository(project_id=project_two.id)
        other_project_entity = await entity_repository.create(
            session,
            {
                "title": "Other Project Note",
                "note_type": "test",
                "permalink": "project-two/other-project-note",
                "file_path": "notes/other-project-note.md",
                "content_type": "text/markdown",
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            },
        )

        repository = NoteContentRepository(project_id=project_one.id)

        with pytest.raises(
            ValueError,
            match=f"Entity {other_project_entity.id} belongs to project {project_two.id}",
        ):
            await repository.create(session, build_note_content_payload(other_project_entity.id))


@pytest.mark.asyncio
async def test_update_state_fields_realigns_identity_with_entity(
    session_maker,
    test_project: Project,
    sample_entity,
    entity_repository: EntityRepository,
):
    """Sync-field updates should refresh mirrored identity from the owning entity."""
    repository = NoteContentRepository(project_id=test_project.id)

    renamed_path = "renamed/test_entity.md"
    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))
        await entity_repository.update(session, sample_entity.id, {"file_path": renamed_path})

        updated = await repository.update_state_fields(
            session,
            sample_entity.id,
            file_write_status="failed",
            file_version=3,
            file_checksum="file-checksum-3",
            last_materialization_error=None,
            last_materialization_attempt_at=None,
        )

    assert updated is not None
    assert updated.file_path == renamed_path
    assert updated.external_id == sample_entity.external_id
    assert updated.file_write_status == "failed"
    assert updated.file_version == 3
    assert updated.file_checksum == "file-checksum-3"
    assert updated.last_materialization_error is None
    assert updated.last_materialization_attempt_at is None


@pytest.mark.asyncio
async def test_update_state_fields_version_guard_skips_stale_write(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """A version-guarded update must not land once db_version has advanced past it."""
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))  # v1

        # An accepted write advances the row to db_version 2.
        await repository.update_state_fields(
            session, sample_entity.id, db_version=2, db_checksum="db-checksum-2"
        )

        # A reconciler/materialization that read v1 must lose the race and skip.
        skipped = await repository.update_state_fields(
            session,
            sample_entity.id,
            expected_db_version=1,
            file_version=99,
            file_checksum="stale-file",
        )
        assert skipped is None

        # A writer guarded on the current version still applies.
        applied = await repository.update_state_fields(
            session,
            sample_entity.id,
            expected_db_version=2,
            file_version=7,
            file_checksum="fresh-file",
        )
        assert applied is not None
        assert applied.file_version == 7

        current = await repository.get_by_entity_id(session, sample_entity.id)
        assert current is not None
        assert current.db_version == 2
        assert current.file_version == 7  # the stale file_version=99 never landed
        assert current.file_checksum == "fresh-file"


@pytest.mark.asyncio
async def test_update_state_fields_rejects_invalid_fields(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Only the declared mutable sync fields should be accepted."""
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))

        with pytest.raises(ValueError, match="Unsupported note_content update fields: file_path"):
            await repository.update_state_fields(
                session, sample_entity.id, file_path="renamed/note.md"
            )


@pytest.mark.asyncio
async def test_update_state_fields_returns_none_for_missing_note_content(
    session_maker,
    test_project: Project,
):
    """Missing note_content rows should produce a clean None response."""
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        assert (
            await repository.update_state_fields(session, 999999, file_write_status="failed")
            is None
        )


@pytest.mark.asyncio
async def test_delete_by_entity_id(session_maker, test_project: Project, sample_entity):
    """Delete note_content directly by entity identifier."""
    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))

        deleted = await repository.delete_by_entity_id(session, sample_entity.id)

        assert deleted is True
        assert await repository.get_by_entity_id(session, sample_entity.id) is None


@pytest.mark.asyncio
async def test_delete_by_entity_id_returns_false_when_missing(
    session_maker,
    test_project: Project,
):
    """Delete should report False when the note_content row does not exist."""
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        assert await repository.delete_by_entity_id(session, 999999) is False


@pytest.mark.asyncio
async def test_note_content_cascades_when_entity_is_deleted(
    session_maker,
    test_project: Project,
    sample_entity,
    entity_repository: EntityRepository,
):
    """Deleting the owning entity should cascade to note_content."""
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        await repository.create(session, build_note_content_payload(sample_entity.id))
        deleted = await entity_repository.delete(session, sample_entity.id)

        assert deleted is True
        assert await repository.get_by_entity_id(session, sample_entity.id) is None


@pytest.mark.asyncio
async def test_note_content_file_path_lookup_is_project_scoped(session_maker, config_home):
    """Lookups by file_path should respect the repository project scope."""
    project_repository = ProjectRepository()

    shared_file_path = "shared/note.md"
    async with db.scoped_session(session_maker) as session:
        project_one = await project_repository.create(
            session,
            {
                "name": "project-one",
                "path": str(config_home / "project-one"),
                "is_active": True,
            },
        )
        project_two = await project_repository.create(
            session,
            {
                "name": "project-two",
                "path": str(config_home / "project-two"),
                "is_active": True,
            },
        )

        entity_one_repo = EntityRepository(project_id=project_one.id)
        entity_two_repo = EntityRepository(project_id=project_two.id)

        entity_one = await entity_one_repo.create(
            session,
            {
                "title": "Shared Note",
                "note_type": "test",
                "permalink": "project-one/shared-note",
                "file_path": shared_file_path,
                "content_type": "text/markdown",
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            },
        )
        entity_two = await entity_two_repo.create(
            session,
            {
                "title": "Shared Note",
                "note_type": "test",
                "permalink": "project-two/shared-note",
                "file_path": shared_file_path,
                "content_type": "text/markdown",
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            },
        )

        repository_one = NoteContentRepository(project_id=project_one.id)
        repository_two = NoteContentRepository(project_id=project_two.id)
        await repository_one.create(session, build_note_content_payload(entity_one.id))
        await repository_two.create(session, build_note_content_payload(entity_two.id))

        found_one = await repository_one.get_by_file_path(session, shared_file_path)
        found_two = await repository_two.get_by_file_path(session, shared_file_path)

    assert found_one is not None
    assert found_two is not None
    assert found_one.entity_id == entity_one.id
    assert found_two.entity_id == entity_two.id


@pytest.mark.asyncio
async def test_note_content_file_path_lookup_prefers_entity_with_current_path(
    session_maker,
    config_home,
):
    """File-path lookup should prefer the entity whose current path still matches."""
    project_repository = ProjectRepository()
    async with db.scoped_session(session_maker) as session:
        project = await project_repository.create(
            session,
            {
                "name": "project-path-drift",
                "path": str(config_home / "project-path-drift"),
                "is_active": True,
            },
        )
        entity_repository = EntityRepository(project_id=project.id)

        stale_entity = await entity_repository.create(
            session,
            {
                "title": "Stale Note",
                "note_type": "test",
                "permalink": "project/stale-note",
                "file_path": "archived/note.md",
                "content_type": "text/markdown",
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            },
        )
        current_entity = await entity_repository.create(
            session,
            {
                "title": "Current Note",
                "note_type": "test",
                "permalink": "project/current-note",
                "file_path": "shared/note.md",
                "content_type": "text/markdown",
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            },
        )

        repository = NoteContentRepository(project_id=project.id)
        stale_payload = build_note_content_payload(stale_entity.id)
        stale_payload["updated_at"] = datetime.now(timezone.utc) + timedelta(minutes=5)
        await repository.create(session, stale_payload)
        await repository.create(session, build_note_content_payload(current_entity.id))

        stale_note_content = await repository.select_by_id(session, stale_entity.id)
        assert stale_note_content is not None
        stale_note_content.file_path = "shared/note.md"
        await session.flush()

        found = await repository.get_by_file_path(session, "shared/note.md")

    assert found is not None
    assert found.entity_id == current_entity.id


@pytest.mark.asyncio
async def test_find_stuck_materializations_returns_unfinished_and_failed_rows(
    session_maker,
    test_project: Project,
    entity_repository: EntityRepository,
):
    """The recovery query returns rows whose file write never finished or failed.

    'failed' must be included: a transient write error (ENOSPC, permissions)
    publishes it and nothing else retries; for a new note the file never exists,
    so the next scan's delete reconciliation would destroy the accepted entity.
    'external_change_detected' stays excluded — re-driving it would clobber a
    deliberate external edit the conflict guard chose to protect.
    """
    repository = NoteContentRepository(project_id=test_project.id)

    statuses = {
        "writing": "writing",
        "pending": "pending",
        "synced": "synced",
        "failed": "failed",
        "external": "external_change_detected",
    }
    entity_ids: dict[str, int] = {}
    async with db.scoped_session(session_maker) as session:
        for name, status in statuses.items():
            entity = await entity_repository.create(
                session,
                {
                    "title": f"Note {name}",
                    "note_type": "test",
                    "permalink": f"project/note-{name}",
                    "file_path": f"notes/{name}.md",
                    "content_type": "text/markdown",
                    "created_at": datetime.now(timezone.utc),
                    "updated_at": datetime.now(timezone.utc),
                },
            )
            entity_ids[name] = entity.id
            payload = build_note_content_payload(entity.id)
            payload["file_write_status"] = status
            await repository.create(session, payload)

        stuck = await repository.find_stuck_materializations(session)

    stuck_ids = {row.entity_id for row in stuck}
    assert stuck_ids == {entity_ids["writing"], entity_ids["pending"], entity_ids["failed"]}


@pytest.mark.asyncio
async def test_find_stuck_materializations_is_project_scoped(
    session_maker,
    config_home,
):
    """A stuck row in another project must not leak into this project's recovery sweep."""
    project_repository = ProjectRepository()
    async with db.scoped_session(session_maker) as session:
        project_a = await project_repository.create(
            session,
            {
                "name": "stuck-project-a",
                "path": str(config_home / "stuck-project-a"),
                "is_active": True,
            },
        )
        project_b = await project_repository.create(
            session,
            {
                "name": "stuck-project-b",
                "path": str(config_home / "stuck-project-b"),
                "is_active": True,
            },
        )
        entity_b = await EntityRepository(project_id=project_b.id).create(
            session,
            {
                "title": "Other project stuck note",
                "note_type": "test",
                "permalink": "stuck-project-b/note",
                "file_path": "notes/note.md",
                "content_type": "text/markdown",
                "created_at": datetime.now(timezone.utc),
                "updated_at": datetime.now(timezone.utc),
            },
        )
        payload = build_note_content_payload(entity_b.id)
        payload["file_write_status"] = "writing"
        await NoteContentRepository(project_id=project_b.id).create(session, payload)

        stuck_a = await NoteContentRepository(project_id=project_a.id).find_stuck_materializations(
            session
        )

    assert stuck_a == []


@pytest.mark.asyncio
async def test_find_accepted_content_versions_reads_this_notes_journal(
    session_maker,
    test_project: Project,
    sample_entity,
):
    """Only this note's revision rows count toward its accepted lineage."""
    project_repository = ProjectRepository()
    accepted_at = datetime(2026, 10, 22, 9, 0, tzinfo=timezone.utc)

    def change(
        position: int,
        *,
        entity_id: int,
        note_external_id: str,
        operation: RuntimeProjectNoteOperation,
        db_version: int | None,
        db_checksum: str | None,
    ) -> RuntimeAcceptedProjectNoteChange:
        return RuntimeAcceptedProjectNoteChange(
            project_id=test_project.id,
            project_external_id=test_project.external_id,
            partition_position=position,
            entity_id=entity_id,
            note_external_id=note_external_id,
            permalink="test/test-entity",
            title="Test Entity",
            operation=operation,
            file_path=sample_entity.file_path,
            accepted_at=accepted_at,
            source="api",
            db_version=db_version,
            db_checksum=db_checksum,
        )

    this_note = {"entity_id": sample_entity.id, "note_external_id": sample_entity.external_id}
    changes = [
        change(
            1,
            **this_note,
            operation=RuntimeProjectNoteOperation.created,
            db_version=1,
            db_checksum="checksum-a",
        ),
        change(
            2,
            **this_note,
            operation=RuntimeProjectNoteOperation.updated,
            db_version=2,
            db_checksum="checksum-b",
        ),
        change(
            3,
            **this_note,
            operation=RuntimeProjectNoteOperation.updated,
            db_version=3,
            db_checksum="checksum-a",
        ),
        # Another note reusing the same bytes at a higher version must not count.
        change(
            4,
            entity_id=sample_entity.id + 1000,
            note_external_id="other-note",
            operation=RuntimeProjectNoteOperation.updated,
            db_version=9,
            db_checksum="checksum-b",
        ),
        # Delete evidence carries no revision and drops out of both aggregates.
        change(
            5,
            **this_note,
            operation=RuntimeProjectNoteOperation.deleted,
            db_version=None,
            db_checksum=None,
        ),
    ]
    async with db.scoped_session(session_maker) as session:
        for accepted in changes:
            await project_repository.advance_partition_position(session, test_project.id)
            await project_repository.record_accepted_note_change(session, accepted)

    repository = NoteContentRepository(project_id=test_project.id)
    async with db.scoped_session(session_maker) as session:
        repeated = await repository.find_accepted_content_versions(
            session, sample_entity.id, "checksum-a"
        )
        superseded = await repository.find_accepted_content_versions(
            session, sample_entity.id, "checksum-b"
        )
        unknown = await repository.find_accepted_content_versions(
            session, sample_entity.id, "checksum-z"
        )
        no_history = await repository.find_accepted_content_versions(
            session, sample_entity.id + 1, "checksum-a"
        )

    assert repeated == AcceptedNoteContentVersions(newest_db_version=3, matched_db_version=3)
    assert superseded == AcceptedNoteContentVersions(newest_db_version=3, matched_db_version=2)
    assert unknown == AcceptedNoteContentVersions(newest_db_version=3, matched_db_version=None)
    assert no_history == AcceptedNoteContentVersions(
        newest_db_version=None, matched_db_version=None
    )


@pytest.mark.asyncio
async def test_get_checksum_by_entity_id_reads_only_the_checksum(
    session_maker, test_project: Project, sample_entity
):
    """The metadata read gets the accepted checksum, and None when no row exists."""
    repository = NoteContentRepository(project_id=test_project.id)

    async with db.scoped_session(session_maker) as session:
        assert await repository.get_checksum_by_entity_id(session, sample_entity.id) is None

        await repository.create(session, build_note_content_payload(sample_entity.id))

        assert (
            await repository.get_checksum_by_entity_id(session, sample_entity.id) == "db-checksum-1"
        )
