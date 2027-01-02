"""Repository operations for DB-accepted note search rows."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.models.search import SEARCH_INDEX_ROW_KEY_COLUMNS
from basic_memory.repository.accepted_note_search_row import AcceptedNoteSearchRow
from basic_memory.repository.accepted_note_vector_cleanup import (
    ProjectIndexExternalVectorCleaner,
    delete_project_index_vector_rows,
)
from basic_memory.repository.postgres_fts_chunks import (
    SEARCH_ROW_CHANGED,
    SearchDocument,
    prune_search_rows,
    reconcile_fts_chunks,
)
from basic_memory.repository.script_ngrams import build_script_ngrams, script_ngram_inputs
from basic_memory.repository.sqlite_fts_maintenance import delete_removed_rows, schedule_fts_purge

type SearchIndexSqlValue = str | int | datetime | None
type SearchIndexSqlParams = dict[str, SearchIndexSqlValue]


DELETE_ACCEPTED_NOTE_SEARCH_SQL = text(
    """
    DELETE FROM search_index
    WHERE entity_id = :entity_id AND project_id = :project_id
    """
)

INSERT_ACCEPTED_NOTE_SEARCH_SQL = text(
    """
    INSERT INTO search_index (
        id, title, content_stems, content_snippet, script_ngrams,
        permalink, file_path, type, metadata,
        from_id, to_id, relation_type,
        entity_id, category,
        created_at, updated_at,
        project_id
    ) VALUES (
        :id, :title, :content_stems, :content_snippet, :script_ngrams,
        :permalink, :file_path, :type, :metadata,
        NULL, NULL, NULL,
        :entity_id, NULL,
        :created_at, :updated_at,
        :project_id
    )
    """
)

UPSERT_ACCEPTED_NOTE_SEARCH_SQL = text(
    f"""
    INSERT INTO search_index (
        id, title, content_stems, content_snippet, script_ngrams,
        permalink, file_path, type, metadata,
        from_id, to_id, relation_type,
        entity_id, category,
        created_at, updated_at,
        project_id
    ) VALUES (
        :id, :title, :content_stems, :content_snippet, :script_ngrams,
        :permalink, :file_path, :type, CAST(:metadata AS jsonb),
        NULL, NULL, NULL,
        :entity_id, NULL,
        :created_at, :updated_at,
        :project_id
    )
    ON CONFLICT ({SEARCH_INDEX_ROW_KEY_COLUMNS}) WHERE permalink IS NOT NULL DO UPDATE SET
        id = EXCLUDED.id,
        title = EXCLUDED.title,
        content_stems = EXCLUDED.content_stems,
        content_snippet = EXCLUDED.content_snippet,
        script_ngrams = EXCLUDED.script_ngrams,
        file_path = EXCLUDED.file_path,
        metadata = EXCLUDED.metadata,
        from_id = EXCLUDED.from_id,
        to_id = EXCLUDED.to_id,
        relation_type = EXCLUDED.relation_type,
        entity_id = EXCLUDED.entity_id,
        category = EXCLUDED.category,
        created_at = EXCLUDED.created_at,
        updated_at = EXCLUDED.updated_at
    WHERE {SEARCH_ROW_CHANGED}
    """
)


def accepted_note_search_insert_statement(session: AsyncSession):
    """Return the insert statement supported by the active search table backend."""
    if session.get_bind().dialect.name == "sqlite":
        return INSERT_ACCEPTED_NOTE_SEARCH_SQL
    return UPSERT_ACCEPTED_NOTE_SEARCH_SQL


def accepted_note_search_insert_params(
    row: AcceptedNoteSearchRow,
    *,
    include_full_content_grams: bool,
) -> SearchIndexSqlParams:
    """Build SQL parameters for one accepted-note search row."""
    script_texts = script_ngram_inputs(
        row.title,
        row.content_stems,
        row.content_snippet if include_full_content_grams else None,
    )
    return {
        "id": row.id,
        "title": row.title,
        "content_stems": row.content_stems,
        "content_snippet": row.content_snippet,
        "script_ngrams": build_script_ngrams(*script_texts),
        "permalink": row.permalink,
        "file_path": row.file_path,
        "type": row.item_type,
        "metadata": json.dumps({"note_type": row.note_type}),
        "entity_id": row.entity_id,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
        "project_id": row.project_id,
    }


class AcceptedNoteSearchRepository:
    """Explicit-session repository for accepted-note hot search refreshes."""

    def __init__(
        self,
        *,
        project_id: int,
        external_vector_cleaner: ProjectIndexExternalVectorCleaner | None = None,
    ) -> None:
        self.project_id = project_id
        self.external_vector_cleaner = external_vector_cleaner

    async def refresh_entity(
        self,
        session: AsyncSession,
        row: AcceptedNoteSearchRow,
    ) -> None:
        """Replace one accepted entity search row inside the caller's transaction."""
        if row.project_id != self.project_id:
            raise ValueError(
                f"Accepted note search row project_id {row.project_id} "
                f"does not match repository project_id {self.project_id}"
            )

        is_sqlite = session.get_bind().dialect.name == "sqlite"
        documents = [SearchDocument(row.id, row.item_type, row.permalink, row.content_snippet)]
        if is_sqlite:
            await self._delete_entity_rows(session, row.entity_id)
        else:
            await prune_search_rows(session, self.project_id, row.entity_id, documents)
        # Script n-grams scale with note size and are pure CPU work. Building them in a
        # worker thread keeps one large edit from stalling every other request on the loop.
        insert_params = await asyncio.to_thread(
            accepted_note_search_insert_params,
            row,
            include_full_content_grams=is_sqlite,
        )
        await session.execute(accepted_note_search_insert_statement(session), insert_params)
        if not is_sqlite:
            await reconcile_fts_chunks(session, self.project_id, documents)

    async def _delete_entity_rows(
        self,
        session: AsyncSession,
        entity_id: int,
    ):
        return await session.execute(
            DELETE_ACCEPTED_NOTE_SEARCH_SQL,
            {"entity_id": entity_id, "project_id": self.project_id},
        )

    async def delete_entity(
        self,
        session: AsyncSession,
        entity_id: int,
    ) -> None:
        """Delete all accepted-note search rows for one entity."""
        result = await self._delete_entity_rows(session, entity_id)
        if not delete_removed_rows(result):
            return
        if session.get_bind().dialect.name == "sqlite":
            # Post-commit: the owner of the transaction runs the merge and checkpoint
            # once it commits (accepted_note_transaction / db.scoped_session, #2405).
            schedule_fts_purge(session)

    async def delete_entity_vectors(
        self,
        session: AsyncSession,
        entity_id: int,
    ) -> None:
        """Delete semantic vector rows for one accepted-note entity."""
        if self.external_vector_cleaner is None:
            await delete_project_index_vector_rows(
                session,
                project_id=self.project_id,
                entity_ids=(entity_id,),
            )
        else:
            await delete_project_index_vector_rows(
                session,
                project_id=self.project_id,
                entity_ids=(entity_id,),
                external_vector_cleaner=self.external_vector_cleaner,
            )
