"""Per-entity transaction locks for `search_vector_chunks` mutations.

Invariant: at most one transaction mutates the `search_vector_chunks` rows of one
`(project_id, entity_id)` at a time. The lock is the entity, never the project.

Lock graph (#2454). A prepare transaction for one entity takes row locks in
statement order: the staged `UPDATE ... SET embedding_status = 'pending'`, then
the `WITH moved ... UPDATE` metadata repair, then the multi-row
`INSERT ... ON CONFLICT DO UPDATE` in `chunk_key` order. Two syncs of the same
entity stage different chunk sets, so each holds a row the other needs, and
PostgreSQL resolves that cycle by killing one with `deadlock detected`.
`_finalize_prepared_vector_deletions` (a locking `SELECT ... FOR UPDATE` then
`DELETE`) forms the same shape against a concurrent prepare, and a multi-entity
prepare window that locks entity A then B in one task and B then A in another is
the other shape.

The fix: each transaction that mutates one entity's chunk rows first takes a
transaction-scoped advisory lock keyed on that entity, and multi-entity windows
acquire their entity locks in ascending `entity_id` order. Mandatory order:

    project lock (_lock_external_vector_write) -> entity locks ascending -> chunk statements

The lock is never re-acquired in a nested session: a transaction-scoped advisory
lock is not re-entrant across sessions, so a secondary session taking it while
the outer transaction holds it waits for that transaction's own commit.

Adapter (`PgVectorIndex.upsert/delete/delete_entity`) delete and upsert
transactions take chunk-row locks in a single leading statement inside their own
transaction, so they cannot form a cycle with an entity-locked prepare or flush
transaction and are deliberately left unlocked. `delete_orphans`,
`delete_project_vector_rows` and `reconcile_vector_index` scan a whole project
and cannot take thousands of advisory locks; they stay unlocked on purpose, and
reindex/project-delete already own the project lock for external adapters.

SQLite is untouched: one writer at a time already serializes these transactions
(`_prepare_entity_write_scope`), so no statement is issued there.
"""

import hashlib
from collections.abc import Iterable
from typing import TYPE_CHECKING

from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

LOCK_KEY_NAMESPACE = "basic-memory-vector-chunk-v1"

# A hash collision only serializes two unrelated entities, which is safe, so a
# stable hashed key is enough and avoids the int4 range limits of the two-int
# `pg_advisory_xact_lock(project_id, entity_id)` form.
LOCK_KEY_MASK = 0x7FFF_FFFF_FFFF_FFFF


def entity_vector_chunk_lock_key(project_id: int, entity_id: int) -> int:
    """Return the stable advisory lock key for one entity's vector chunk rows."""
    digest = hashlib.sha256(f"{LOCK_KEY_NAMESPACE}:{project_id}:{entity_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") & LOCK_KEY_MASK


async def lock_entity_vector_chunks(
    session: "AsyncSession",
    *,
    project_id: int,
    entity_ids: Iterable[int],
) -> None:
    """Hold the entity's chunk lock until this transaction ends.

    One statement per entity, never per row: the acquisition order is provably
    ascending and the statement count stays tiny (prepare windows hold 1-8
    entities).
    """
    connection = await session.connection()
    if connection.dialect.name != "postgresql":
        return

    for entity_id in sorted(set(entity_ids)):
        await session.execute(
            text("SELECT pg_advisory_xact_lock(:lock_key)"),
            {"lock_key": entity_vector_chunk_lock_key(project_id, entity_id)},
        )
