"""How a replayed note write looks over HTTP.

A write that carries an idempotency key records a receipt: which note it wrote and the
revision it answered with. A retry reads that receipt back and rebuilds the response from
the note's accepted payload, so both write routes answer a replay the same way.
"""

from collections.abc import Mapping
from typing import Any

from fastapi import HTTPException

from basic_memory.runtime.note_content import runtime_note_content_payload_as_dict
from basic_memory.schemas.v2.entity import EntityResponseV2
from basic_memory.services.note_content_reads import NoteContentQueryService

IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
WRITE_IN_PROGRESS = "IN_PROGRESS"


def idempotency_conflict(*, code: str, message: str) -> HTTPException:
    """A 409 whose detail names its own refusal code instead of a revision conflict."""
    return HTTPException(status_code=409, detail={"code": code, "message": message})


async def replayed_note_entity(
    *,
    project_external_id: str,
    stored: Mapping[str, Any],
    note_content_query_service: NoteContentQueryService,
) -> EntityResponseV2:
    """The note a receipt points at, rebuilt from the note as it reads now.

    The receipt never holds note content, so the payload comes from the note and only the
    recorded revision is filled back in: a replay answers with the checksum the first call
    returned, not with one a later write invented.
    """
    stored_external_id = stored.get("external_id")
    payload = (
        await note_content_query_service.get_note_entity_payload(
            project_external_id=project_external_id,
            entity_external_id=stored_external_id,
        )
        if isinstance(stored_external_id, str)
        else None
    )
    # Trigger: the note the receipt recorded is gone.
    # Why: a replay has nothing truthful to answer with, and inventing one would hide a
    # delete that happened between the two calls.
    # Outcome: the retry fails as a read of that note would.
    if payload is None:  # pragma: no cover - needs the note deleted between the two calls
        raise HTTPException(
            status_code=404,
            detail="The note this idempotency_key recorded no longer exists",
        )
    entity = EntityResponseV2.model_validate(runtime_note_content_payload_as_dict(payload))
    stored_checksum = stored.get("db_checksum")
    if isinstance(stored_checksum, str):
        entity = entity.model_copy(update={"db_checksum": stored_checksum})
    return entity
