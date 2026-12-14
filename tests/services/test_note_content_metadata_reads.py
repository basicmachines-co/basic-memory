"""Metadata-only note reads: the body and graph stay in the database (#7009)."""

from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

from basic_memory import db
from basic_memory.indexing.note_content_read_repair_runner import (
    NoteContentReadRepairFile,
    NoteContentReadRepairTarget,
)
from basic_memory.models import Entity, Project
from basic_memory.repository import EntityRepository, NoteContentRepository
from basic_memory.runtime.note_content import runtime_note_content_payload_as_dict
from basic_memory.services.note_content_reads import NoteContentQueryService


class _StubRepairReader:
    """A canonical file source that answers every read-repair attempt."""

    def __init__(self, markdown_content: str) -> None:
        self.markdown_content = markdown_content

    async def read_note_content_repair_file(
        self, target: NoteContentReadRepairTarget[Project, Entity]
    ) -> NoteContentReadRepairFile:
        return NoteContentReadRepairFile(
            markdown_content=self.markdown_content,
            observed_at=datetime(2026, 5, 1, 12, 0, tzinfo=UTC),
        )


@pytest.mark.asyncio
async def test_metadata_read_repairs_a_missing_row_like_the_full_read(
    test_project: Project,
    session_maker: async_sessionmaker[AsyncSession],
    sample_entity: Entity,
) -> None:
    """A note with no note_content row is repaired on the metadata path too.

    The full read repairs the row from the canonical file and reports the resulting
    accepted checksum; the metadata read must converge on the same value instead of
    answering None.
    """
    entity_repository = EntityRepository(project_id=test_project.id)
    note_content_repository = NoteContentRepository(project_id=test_project.id)
    service = NoteContentQueryService(
        session_maker=session_maker,
        read_repair_file_reader=_StubRepairReader("# Repaired\n\nfrom the file\n"),
    )

    async def drop_note_content() -> None:
        async with db.scoped_session(session_maker) as session:
            await note_content_repository.delete_by_entity_id(session, sample_entity.id)

    await drop_note_content()
    full_payload = await service.get_note_entity_payload_with_read_repair(
        project_external_id=test_project.external_id,
        entity_external_id=sample_entity.external_id,
    )
    assert full_payload is not None
    full = runtime_note_content_payload_as_dict(full_payload)

    await drop_note_content()
    metadata = await service.get_entity_metadata_with_read_repair(
        project_id=test_project.id,
        project_external_id=test_project.external_id,
        entity_external_id=sample_entity.external_id,
    )

    assert metadata is not None
    assert metadata.db_checksum == full["db_checksum"] is not None
    assert metadata.checksum is None
    assert metadata.title == full["title"]
    assert metadata.file_path == full["file_path"]
    assert full["content"] == "# Repaired\n\nfrom the file\n"

    async with db.scoped_session(session_maker) as session:
        stored = await entity_repository.get_by_external_id(session, sample_entity.external_id)
        assert stored is not None
        assert await note_content_repository.get_by_entity_id(session, stored.id) is not None
