"""Regression tests for recovering a note held back by an external file edit.

When a note's file changes on disk while a newer accepted write is waiting to be
saved, the materialization guard refuses to overwrite the file and records
``external_change_detected`` (#2213). The accepted Markdown stays in the DB and
the human edit stays on disk, so the recovery is: keep both, merge them by hand,
and write the merge back through the supported accepted-write path.

These tests pin the facts the recovery docs rely on:

- an index pass reconciles the file but never repairs the conflict,
- the next accepted write of the merged note does clear it, after which nothing
  regresses,
- the saved file is the write path's accepted rendering of the merge and not the
  hand draft's bytes: a draft without canonical frontmatter gains one, and
- a second external edit between acceptance and the guarded save is refused
  without touching the file, and converges only after a fresh read.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db, file_utils
from basic_memory.index.note_content_materialization import run_recovery_materialization
from basic_memory.indexing.note_content_reconciler import NoteContentReconciler
from basic_memory.models import Entity, NoteContent, Project
from basic_memory.repository.note_content_repository import (
    AcceptedNoteContentWrite,
    NoteContentRepository,
)
from basic_memory.repository.note_materialization_health import inspect_note_materialization
from basic_memory.runtime.note_materialization_planning import (
    RuntimeNoteMaterializationJobRequest,
    RuntimeNoteMaterializationStatus,
)
from basic_memory.schemas import Entity as EntitySchema
from basic_memory.schemas.doctor import DoctorCheck, DoctorFinding, DoctorSeverity
from basic_memory.services.entity_service import EntityService
from basic_memory.services.file_service import FileService
from basic_memory.services.project_doctor import materialization_findings

ACCEPTED_AT = datetime(2026, 10, 22, 9, 0, tzinfo=UTC)
OBSERVED_AT = datetime(2026, 10, 22, 12, 0, tzinfo=UTC)

V1 = "# Note\n\nFirst accepted version.\n"
V2 = "# Note\n\nSecond accepted version.\n"
HUMAN_EDIT = "# Note\n\nSecond accepted version.\n\nhuman edit: keep this line\n"
MERGED = "# Note\n\nSecond accepted version.\n\nhuman edit: keep this line\n\nmerged\n"
HUMAN_EDIT_AGAIN = HUMAN_EDIT + "\nhuman edit again: second thought\n"

CONFLICT_REASON = "Refusing to overwrite unexpected file at"


# --- Fixture helpers ---


async def checksum(content: str) -> str:
    return await file_utils.compute_checksum(content)


def stored_instant(value: datetime) -> datetime:
    """Normalize a persisted timestamp: SQLite drops tzinfo, Postgres keeps UTC."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def store_synced_note_content(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
    entity: Entity,
    *,
    content: str,
) -> None:
    """Seed version 1 of the note as fully synced, the state a real write leaves."""
    content_checksum = await checksum(content)
    async with db.scoped_session(session_maker) as session:
        await NoteContentRepository(project_id=project.id).create(
            session,
            NoteContent(
                entity_id=entity.id,
                markdown_content=content,
                db_version=1,
                db_checksum=content_checksum,
                file_version=1,
                file_checksum=content_checksum,
                file_write_status="synced",
                last_source="api",
                updated_at=ACCEPTED_AT,
                file_updated_at=ACCEPTED_AT,
            ),
        )


async def accept_write(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
    entity: Entity,
    *,
    db_version: int,
    content: str,
) -> None:
    """Accept a newer note version, leaving its file write pending."""
    async with db.scoped_session(session_maker) as session:
        await NoteContentRepository(project_id=project.id).accept_write(
            session,
            AcceptedNoteContentWrite(
                entity_id=entity.id,
                markdown_content=content,
                db_version=db_version,
                db_checksum=await checksum(content),
                last_source="api",
                updated_at=ACCEPTED_AT,
            ),
        )


async def materialize(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
    entity: Entity,
    file_service: FileService,
    *,
    db_version: int,
    accepted_content: str,
):
    """Run the accepted note's file write through the same guarded path a save uses."""
    return await run_recovery_materialization(
        RuntimeNoteMaterializationJobRequest(
            project_id=project.id,
            entity_id=entity.id,
            db_version=db_version,
            db_checksum=await checksum(accepted_content),
            actor_name="test",
            source="test",
        ),
        session_maker=session_maker,
        file_service=file_service,
    )


async def accepted_rendering(
    entity_service: EntityService,
    entity: Entity,
    *,
    draft: str,
    existing_content: str,
) -> str:
    """Render a draft exactly as the write path does before accepting it.

    ``bm_write``/``bm_edit`` go through ``prepare_update_entity_content``, which
    re-renders the submitted body with canonical frontmatter. The accepted bytes
    are therefore this rendering, not the draft the person hand-merged.
    """
    prepared = await entity_service.prepare_update_entity_content(
        entity,
        EntitySchema(
            title=entity.title,
            directory=str(PurePosixPath(entity.file_path).parent),
            note_type=entity.note_type,
            content=draft,
        ),
        existing_content,
    )
    return prepared.markdown_content


async def load_note_content(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
    entity: Entity,
) -> NoteContent:
    async with db.scoped_session(session_maker) as session:
        note_content = await NoteContentRepository(project_id=project.id).get_by_entity_id(
            session, entity.id
        )
    assert note_content is not None
    return note_content


async def reconcile_file(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
    entity: Entity,
    file_service: FileService,
    observed_content: str,
):
    """Reconcile one observation of the file, as an index pass does."""
    return await NoteContentReconciler(
        note_content_repository=NoteContentRepository(project_id=project.id),
        session_maker=session_maker,
        promotion_confirmation_reader=file_service,
    ).reconcile(
        entity=entity,
        markdown_content=observed_content,
        observed_at=OBSERVED_AT,
        source="index",
    )


async def doctor_materialization_findings(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
) -> tuple[DoctorFinding, ...]:
    """Return the materialization findings `bm doctor` reports for this project."""
    health = await inspect_note_materialization(session_maker, project.id)
    return materialization_findings(health)


def note_file(file_service: FileService, entity: Entity) -> Path:
    return Path(file_service.base_path) / entity.file_path


async def build_conflict(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
    entity: Entity,
    file_service: FileService,
):
    """Accepted v2 with the human edit left on disk, the #2213 shape."""
    await store_synced_note_content(session_maker, project, entity, content=V1)
    await accept_write(session_maker, project, entity, db_version=2, content=V2)
    path = note_file(file_service, entity)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Bytes, not text mode: the guard compares the file's exact UTF-8 sha256.
    path.write_bytes(HUMAN_EDIT.encode("utf-8"))

    result = await materialize(
        session_maker,
        project,
        entity,
        file_service,
        db_version=2,
        accepted_content=V2,
    )

    assert result.status is RuntimeNoteMaterializationStatus.conflict
    return result


# --- The conflict, and what does not repair it ---


@pytest.mark.asyncio
async def test_external_edit_holds_back_the_accepted_write(
    session_maker: async_sessionmaker[AsyncSession],
    test_project: Project,
    sample_entity: Entity,
    file_service: FileService,
) -> None:
    result = await build_conflict(session_maker, test_project, sample_entity, file_service)

    human_checksum = await checksum(HUMAN_EDIT)
    assert human_checksum in result.reason
    assert CONFLICT_REASON in result.reason
    # The human edit is untouched: the guard refused instead of clobbering it.
    assert note_file(file_service, sample_entity).read_bytes() == HUMAN_EDIT.encode("utf-8")

    stored = await load_note_content(session_maker, test_project, sample_entity)
    assert stored.markdown_content == V2
    assert stored.db_version == 2
    assert stored.file_version == 1
    assert stored.file_write_status == "external_change_detected"
    # The publisher records the observed disk bytes so the next accepted write
    # knows which file it may replace.
    assert stored.file_checksum == human_checksum
    assert stored.last_materialization_error is not None
    assert stored.last_materialization_error.startswith(CONFLICT_REASON)

    [finding] = await doctor_materialization_findings(session_maker, test_project)
    assert finding.check is DoctorCheck.MATERIALIZATION
    assert finding.severity is DoctorSeverity.ERROR
    assert finding.action is None
    [evidence] = finding.evidence
    assert evidence.startswith(f"{sample_entity.file_path}: {CONFLICT_REASON}")
    assert human_checksum in evidence

    health = await inspect_note_materialization(session_maker, test_project.id)
    assert health.external_change_total == 1
    assert health.external_change[0].file_path == sample_entity.file_path
    assert health.failed_total == 0


@pytest.mark.asyncio
async def test_indexing_observes_the_human_file_without_repairing_the_conflict(
    session_maker: async_sessionmaker[AsyncSession],
    test_project: Project,
    sample_entity: Entity,
    file_service: FileService,
) -> None:
    """An index pass keeps the index current and leaves the accepted note accepted."""
    await build_conflict(session_maker, test_project, sample_entity, file_service)

    observed = await reconcile_file(
        session_maker, test_project, sample_entity, file_service, HUMAN_EDIT
    )

    assert observed.status == "deferred"
    stored = await load_note_content(session_maker, test_project, sample_entity)
    assert stored.markdown_content == V2
    assert stored.db_version == 2
    assert stored.file_version == 1
    assert stored.file_write_status == "external_change_detected"
    assert stored.file_checksum == await checksum(HUMAN_EDIT)
    assert stored.file_updated_at is not None
    assert stored_instant(stored.file_updated_at) == OBSERVED_AT

    # Nothing retries this state: the recovery sweep only re-drives writing,
    # pending and failed rows, so `bm reindex --search` cannot clear it.
    async with db.scoped_session(session_maker) as session:
        assert (
            await NoteContentRepository(project_id=test_project.id).find_stuck_materializations(
                session
            )
            == []
        )
    assert len(await doctor_materialization_findings(session_maker, test_project)) == 1


# --- The accepted merge write is what clears it ---


@pytest.mark.asyncio
async def test_merge_written_as_a_new_accepted_version_clears_the_conflict(
    session_maker: async_sessionmaker[AsyncSession],
    test_project: Project,
    sample_entity: Entity,
    file_service: FileService,
) -> None:
    await build_conflict(session_maker, test_project, sample_entity, file_service)

    await accept_write(session_maker, test_project, sample_entity, db_version=3, content=MERGED)
    result = await materialize(
        session_maker,
        test_project,
        sample_entity,
        file_service,
        db_version=3,
        accepted_content=MERGED,
    )

    assert result.status is RuntimeNoteMaterializationStatus.written
    path = note_file(file_service, sample_entity)
    assert path.read_bytes() == MERGED.encode("utf-8")
    merged_checksum = await checksum(MERGED)
    assert await file_service.compute_checksum(path) == merged_checksum

    stored = await load_note_content(session_maker, test_project, sample_entity)
    assert stored.markdown_content == MERGED
    assert stored.db_version == 3
    assert stored.file_version == 3
    assert stored.db_checksum == merged_checksum
    assert stored.file_checksum == merged_checksum
    assert stored.file_write_status == "synced"
    assert stored.last_materialization_error is None
    assert await doctor_materialization_findings(session_maker, test_project) == ()

    # A later index pass agrees with the file and changes nothing back.
    again = await reconcile_file(session_maker, test_project, sample_entity, file_service, MERGED)
    assert again.status == "current"
    settled = await load_note_content(session_maker, test_project, sample_entity)
    assert (settled.db_version, settled.file_version) == (3, 3)
    assert settled.markdown_content == MERGED
    assert settled.file_write_status == "synced"
    assert await doctor_materialization_findings(session_maker, test_project) == ()


# --- The merge is re-rendered, and a second external edit needs a fresh read ---


@pytest.mark.asyncio
async def test_normalized_merge_is_the_accepted_rendering_not_the_hand_draft(
    session_maker: async_sessionmaker[AsyncSession],
    test_project: Project,
    sample_entity: Entity,
    file_service: FileService,
    entity_service: EntityService,
) -> None:
    """A frontmatter-less merge draft is saved as the write path's canonical rendering."""
    await build_conflict(session_maker, test_project, sample_entity, file_service)

    accepted = await accepted_rendering(
        entity_service, sample_entity, draft=MERGED, existing_content=V2
    )

    # The write path renders the submitted body with canonical frontmatter, so the
    # saved file can never be byte-equal to a hand draft that had none.
    assert accepted != MERGED
    assert file_utils.has_frontmatter(accepted)
    frontmatter = file_utils.parse_frontmatter(accepted)
    assert frontmatter["title"] == sample_entity.title
    assert frontmatter["type"] == sample_entity.note_type
    assert frontmatter["permalink"]
    # Both sides survive the normalization.
    assert "Second accepted version." in accepted
    assert "human edit: keep this line" in accepted

    await accept_write(session_maker, test_project, sample_entity, db_version=3, content=accepted)
    result = await materialize(
        session_maker,
        test_project,
        sample_entity,
        file_service,
        db_version=3,
        accepted_content=accepted,
    )

    assert result.status is RuntimeNoteMaterializationStatus.written
    path = note_file(file_service, sample_entity)
    accepted_checksum = await checksum(accepted)
    assert path.read_bytes() == accepted.encode("utf-8")
    assert path.read_bytes() != MERGED.encode("utf-8")
    assert await file_service.compute_checksum(path) == accepted_checksum

    stored = await load_note_content(session_maker, test_project, sample_entity)
    assert stored.markdown_content == accepted
    assert stored.db_checksum == accepted_checksum
    assert stored.file_checksum == accepted_checksum
    assert stored.file_write_status == "synced"
    assert await doctor_materialization_findings(session_maker, test_project) == ()

    again = await reconcile_file(session_maker, test_project, sample_entity, file_service, accepted)
    assert again.status == "current"


@pytest.mark.asyncio
async def test_recovery_save_refused_when_the_file_changes_again_then_a_fresh_read_converges(
    session_maker: async_sessionmaker[AsyncSession],
    test_project: Project,
    sample_entity: Entity,
    file_service: FileService,
) -> None:
    """A second external edit is refused, recorded, and only a new decision replaces it."""
    await build_conflict(session_maker, test_project, sample_entity, file_service)
    await accept_write(session_maker, test_project, sample_entity, db_version=3, content=MERGED)

    # A person edits the file again after the merge was accepted, before the save.
    path = note_file(file_service, sample_entity)
    path.write_bytes(HUMAN_EDIT_AGAIN.encode("utf-8"))

    result = await materialize(
        session_maker,
        test_project,
        sample_entity,
        file_service,
        db_version=3,
        accepted_content=MERGED,
    )

    assert result.status is RuntimeNoteMaterializationStatus.conflict
    # Nothing was overwritten: the unreviewed edit is still on disk.
    assert path.read_bytes() == HUMAN_EDIT_AGAIN.encode("utf-8")
    again_checksum = await checksum(HUMAN_EDIT_AGAIN)
    assert again_checksum in result.reason

    stored = await load_note_content(session_maker, test_project, sample_entity)
    assert stored.markdown_content == MERGED
    assert (stored.db_version, stored.file_version) == (3, 1)
    assert stored.file_write_status == "external_change_detected"
    # The refusal records the bytes it found, so doctor names the new edit.
    assert stored.file_checksum == again_checksum
    [finding] = await doctor_materialization_findings(session_maker, test_project)
    [evidence] = finding.evidence
    assert again_checksum in evidence

    # A fresh decision after re-reading, not a blind retry: the merge is applied
    # because a person has now seen and accepted the recorded file bytes.
    settled = await materialize(
        session_maker,
        test_project,
        sample_entity,
        file_service,
        db_version=3,
        accepted_content=MERGED,
    )

    assert settled.status is RuntimeNoteMaterializationStatus.written
    assert path.read_bytes() == MERGED.encode("utf-8")
    merged_checksum = await checksum(MERGED)
    assert await file_service.compute_checksum(path) == merged_checksum
    stored = await load_note_content(session_maker, test_project, sample_entity)
    assert stored.db_checksum == merged_checksum
    assert stored.file_checksum == merged_checksum
    assert stored.file_write_status == "synced"
    assert await doctor_materialization_findings(session_maker, test_project) == ()
