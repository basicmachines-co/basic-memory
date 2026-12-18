"""Bounded PostgreSQL full-text search chunks."""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.repository.script_ngrams import build_script_ngrams
from basic_memory.utils import strip_nul_bytes

POSTGRES_FTS_CHUNK_SIZE = 8_000
# PostgreSQL ignores lexemes at 2 KiB and above. A 2,048-character overlap is
# therefore conservative for every indexable lexeme, including multi-byte text:
# any token split at one 8,000-character edge is complete in the next chunk.
POSTGRES_FTS_CHUNK_OVERLAP = 2_048

# Maximum chunk rows or serialized JSONB payload bytes per INSERT statement so
# multi-megabyte notes stay well below Postgres statement_timeout.
POSTGRES_FTS_CHUNK_INSERT_MAX_ROWS = 200
POSTGRES_FTS_CHUNK_INSERT_MAX_BYTES = 2_000_000


def split_postgres_fts_chunks(content: str | None) -> list[tuple[int, str]]:
    """Split full note text without losing an indexable lexeme at a chunk edge."""
    if not content:
        return []

    step = POSTGRES_FTS_CHUNK_SIZE - POSTGRES_FTS_CHUNK_OVERLAP
    return [
        (chunk_index, content[start : start + POSTGRES_FTS_CHUNK_SIZE])
        for chunk_index, start in enumerate(range(0, len(content), step))
    ]


def slice_postgres_fts_chunk_json_batches(
    chunks: Sequence[Mapping[str, Any]],
    *,
    max_rows: int = POSTGRES_FTS_CHUNK_INSERT_MAX_ROWS,
    max_bytes: int = POSTGRES_FTS_CHUNK_INSERT_MAX_BYTES,
) -> list[str]:
    """Serialize FTS chunk rows into bounded JSON array payloads for batched INSERTs."""
    if not chunks:
        return []
    if max_rows < 1:
        raise ValueError("max_rows must be at least 1")
    if max_bytes < 2:
        raise ValueError("max_bytes must be at least 2")

    batches: list[str] = []
    current_encoded: list[str] = []
    current_bytes = 2  # enclosing '[' and ']'

    for chunk in chunks:
        encoded = json.dumps(chunk)
        encoded_bytes = len(encoded.encode("utf-8"))
        sep_bytes = 2 if current_encoded else 0
        if current_encoded and (
            len(current_encoded) >= max_rows
            or current_bytes + sep_bytes + encoded_bytes > max_bytes
        ):
            batches.append("[" + ", ".join(current_encoded) + "]")
            current_encoded = [encoded]
            current_bytes = 2 + encoded_bytes
        else:
            current_encoded.append(encoded)
            current_bytes += sep_bytes + encoded_bytes

    if current_encoded:
        batches.append("[" + ", ".join(current_encoded) + "]")

    return batches


# The conflict target fixes permalink, type and project. Compare the remaining
# source fields, including recency, without comparing generated tsvectors.
SEARCH_ROW_CHANGED = """
    (search_index.id, search_index.title, search_index.content_stems, search_index.content_snippet,
     search_index.script_ngrams, search_index.file_path, search_index.metadata,
     search_index.from_id, search_index.to_id, search_index.relation_type, search_index.entity_id,
     search_index.category, search_index.created_at, search_index.updated_at)
    IS DISTINCT FROM
    (EXCLUDED.id, EXCLUDED.title, EXCLUDED.content_stems, EXCLUDED.content_snippet,
     EXCLUDED.script_ngrams, EXCLUDED.file_path, EXCLUDED.metadata,
     EXCLUDED.from_id, EXCLUDED.to_id, EXCLUDED.relation_type, EXCLUDED.entity_id,
     EXCLUDED.category, EXCLUDED.created_at, EXCLUDED.updated_at)
"""


@dataclass(frozen=True, slots=True)
class SearchDocument:
    id: int
    type: str
    permalink: str | None
    content: str | None


async def prune_search_rows(
    session: AsyncSession, project_id: int, entity_id: int, documents: Sequence[SearchDocument]
) -> None:
    """Keep only parents that the permalink upsert will match at the same primary key.

    A rename, swap or NULL permalink must release the old key before insertion.
    Deleting a parent also removes its chunks. Accepted writes supply only the
    entity, so old observation and relation hits disappear until publication.
    """
    await session.execute(
        text("""
        DELETE FROM search_index AS old
        WHERE old.project_id = :project_id
          AND (old.entity_id = :entity_id OR (old.type = 'entity' AND old.id = :entity_id)
               OR (old.type = 'relation' AND old.from_id = :entity_id))
          AND NOT EXISTS (
              SELECT 1 FROM unnest(CAST(:ids AS INTEGER[]), CAST(:types AS VARCHAR[]),
                                    CAST(:permalinks AS VARCHAR[])) AS incoming(id, type, permalink)
              WHERE (old.id, old.type, old.permalink) =
                    (incoming.id, incoming.type, incoming.permalink)
          )
    """),
        dict(
            project_id=project_id,
            entity_id=entity_id,
            ids=[d.id for d in documents],
            types=[d.type for d in documents],
            permalinks=[d.permalink for d in documents],
        ),
    )


type ChunkKey = tuple[int, str, int]


async def _stored_digests(
    session: AsyncSession, project_id: int, documents: Sequence[SearchDocument]
) -> dict[ChunkKey, bytes]:
    """Read one bounded-width digest per existing position on multi-chunk documents.

    Parent upserts already hold the row locks. Hash the actual stored text and
    grams together so stale grams or a changed tokenizer still trigger repair.
    PostgreSQL text cannot contain NUL, making it an unambiguous separator.
    """
    large = [doc for doc in documents if doc.content and len(doc.content) > POSTGRES_FTS_CHUNK_SIZE]
    if not large:
        return {}
    rows = await session.execute(
        text("""
        SELECT search_index_id,search_index_type,chunk_index,
               sha256(convert_to(chunk_text,'UTF8') || decode('00','hex') ||
                      convert_to(script_ngrams,'UTF8'))
          FROM search_index_fts_chunks
         WHERE project_id = :project_id AND (search_index_id, search_index_type) IN (
             SELECT * FROM unnest(CAST(:ids AS INTEGER[]),CAST(:types AS VARCHAR[]))
         )
    """),
        {
            "project_id": project_id,
            "ids": [doc.id for doc in large],
            "types": [doc.type for doc in large],
        },
    )
    return {(row_id, kind, index): digest for row_id, kind, index, digest in rows}


def _chunk_batches(
    documents: Sequence[SearchDocument], stored: dict[ChunkKey, bytes]
) -> tuple[list[int], list[str]]:
    counts = []
    chunks = []
    for doc in documents:
        parts = split_postgres_fts_chunks(doc.content)
        counts.append(len(parts))
        for index, content in parts:
            content = strip_nul_bytes(content)
            grams = build_script_ngrams(content)
            previous = stored.get((doc.id, doc.type, index))
            if (
                previous is not None
                and previous == sha256(content.encode() + b"\0" + grams.encode()).digest()
            ):
                continue
            chunks.append(
                {
                    "search_index_id": doc.id,
                    "search_index_type": doc.type,
                    "chunk_index": index,
                    "chunk_text": content,
                    "script_ngrams": grams,
                }
            )
    return counts, slice_postgres_fts_chunk_json_batches(chunks)


async def reconcile_fts_chunks(
    session: AsyncSession, project_id: int, documents: Sequence[SearchDocument]
) -> None:
    """Remove obsolete tails, then filter out equal chunks before generating tsvectors."""
    if not documents:
        return
    stored = await _stored_digests(session, project_id, documents)
    counts, batches = await asyncio.to_thread(_chunk_batches, documents, stored)
    await session.execute(
        text("""
        DELETE FROM search_index_fts_chunks AS old
        USING unnest(CAST(:ids AS INTEGER[]), CAST(:types AS VARCHAR[]),
                     CAST(:counts AS INTEGER[])) AS incoming(id, type, n)
        WHERE old.project_id = :project_id
          AND old.search_index_id = incoming.id AND old.search_index_type = incoming.type
          AND (old.chunk_index < 0 OR old.chunk_index >= incoming.n)
    """),
        dict(
            project_id=project_id,
            ids=[d.id for d in documents],
            types=[d.type for d in documents],
            counts=counts,
        ),
    )
    for batch in batches:
        await session.execute(
            text("""
            INSERT INTO search_index_fts_chunks (
                project_id, search_index_id, search_index_type, chunk_index, chunk_text, script_ngrams
            )
            SELECT :project_id, c.search_index_id, c.search_index_type, c.chunk_index,
                   c.chunk_text, c.script_ngrams
            FROM jsonb_to_recordset(CAST(:chunks AS JSONB)) AS c(
                search_index_id INTEGER, search_index_type VARCHAR, chunk_index INTEGER,
                chunk_text TEXT, script_ngrams TEXT
            )
            WHERE NOT EXISTS (
                SELECT 1 FROM search_index_fts_chunks old
                WHERE old.project_id = :project_id
                  AND old.search_index_id = c.search_index_id
                  AND old.search_index_type = c.search_index_type AND old.chunk_index = c.chunk_index
                  AND old.chunk_text = c.chunk_text AND old.script_ngrams = c.script_ngrams
            )
            ON CONFLICT (project_id, search_index_id, search_index_type, chunk_index)
            DO UPDATE SET chunk_text = EXCLUDED.chunk_text, script_ngrams = EXCLUDED.script_ngrams
        """),
            {"project_id": project_id, "chunks": batch},
        )
