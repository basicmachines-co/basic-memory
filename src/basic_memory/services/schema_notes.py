"""Schema note lookups shared by validation and write enforcement.

The validator and the write boundary must pick the same schema note for the same
note, so the matching rule lives here once instead of being copied. Two surfaces
read schemas differently -- a validation report may read a schema's file, while a
write may only read accepted database state -- but they must agree on *which*
schema note wins (#2014).
"""

from collections.abc import Sequence
from pathlib import Path as FilePath

from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.models.knowledge import Entity
from basic_memory.repository.entity_repository import EntityRepository
from basic_memory.schemas.base import normalize_note_type
from basic_memory.utils import generate_permalink


async def find_schema_entities(
    session: AsyncSession,
    entity_repository: EntityRepository,
    target_note_type: str,
    *,
    allow_reference_match: bool = False,
) -> list[Entity]:
    """Find the project's schema notes that answer one resolver lookup."""
    # The resolver takes the first candidate, so the oldest schema for a type wins.
    # Without an ORDER BY the winner would follow physical row order, which changes
    # when a row is updated (Postgres) or the planner picks a different index.
    query = entity_repository.select().where(Entity.note_type == "schema").order_by(Entity.id)
    result = await entity_repository.execute_query(session, query)
    return match_schema_entities(
        list(result.scalars().all()),
        target_note_type,
        allow_reference_match=allow_reference_match,
    )


def match_schema_entities(
    schema_entities: Sequence[Entity],
    target_note_type: str,
    *,
    allow_reference_match: bool = False,
) -> list[Entity]:
    """The schema notes that answer one resolver lookup, in candidate order.

    Resolution strategy:
    1) Always try exact entity_metadata['entity'] match (for implicit type lookup
       and explicit references that use entity names)
    2) Only when allow_reference_match=True and no entity match was found, try
       exact reference matching by title/permalink (explicit schema references)
    """
    normalized_target_type = normalize_note_type(target_note_type)

    entity_matches = [
        entity
        for entity in schema_entities
        if entity.entity_metadata
        and isinstance(entity.entity_metadata.get("entity"), str)
        and normalize_note_type(entity.entity_metadata["entity"]) == normalized_target_type
    ]
    if entity_matches:
        return entity_matches

    if not allow_reference_match:
        return []

    normalized_target_reference = generate_permalink(target_note_type)
    reference_matches: list[Entity] = []
    for entity in schema_entities:
        candidate_refs: list[str] = []
        if entity.title:
            candidate_refs.append(entity.title)
        if entity.permalink:
            candidate_refs.append(entity.permalink)
            candidate_refs.append(FilePath(entity.permalink).name)

        if any(generate_permalink(ref) == normalized_target_reference for ref in candidate_refs):
            reference_matches.append(entity)

    return reference_matches
