"""How a replayed note write looks over HTTP.

A write that carries an idempotency key records a receipt: which note it wrote and the
revision it answered with. A retry reads that receipt back and rebuilds the response from
the note's accepted payload, so both write routes answer a replay the same way.
"""

from collections.abc import Mapping
from typing import Any, Literal

from fastapi import HTTPException

from basic_memory.runtime.note_content import runtime_note_content_payload_as_dict
from basic_memory.runtime.note_content_responses import RuntimeNoteContentResponsePayload
from basic_memory.schemas.v2.entity import EntityResponseV2
from basic_memory.services.note_content_reads import NoteContentQueryService
from basic_memory.services.note_content_writes import NoteContentMutationKind

IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
WRITE_IN_PROGRESS = "IN_PROGRESS"

type RecordedWriteKind = Literal["created", "updated", "edited", "unchanged"]

# The outcome a mutation kind replays as. Moves and deletes carry no receipt, so their kinds
# are absent on purpose: asking for one is a programming error, not a runtime condition.
RECORDED_WRITE_KIND: dict[NoteContentMutationKind, RecordedWriteKind] = {
    "create": "created",
    "update": "updated",
    "edit": "edited",
}


def idempotency_conflict(*, code: str, message: str) -> HTTPException:
    """A 409 whose detail names its own refusal code instead of a revision conflict."""
    return HTTPException(status_code=409, detail={"code": code, "message": message})


def write_receipt_response(
    *,
    kind: RecordedWriteKind,
    payload: RuntimeNoteContentResponsePayload,
) -> dict[str, Any]:
    """Keep what a replay needs to rebuild the result, and never the note's content."""
    fields = runtime_note_content_payload_as_dict(payload)
    return {
        "kind": kind,
        "external_id": fields.get("external_id"),
        "db_checksum": fields.get("db_checksum"),
    }


async def replayed_note_entity(
    *,
    project_external_id: str,
    stored: Mapping[str, Any],
    note_content_query_service: NoteContentQueryService,
) -> EntityResponseV2:
    """The note a receipt points at, rebuilt from the note as it reads now.

    The receipt never holds note content, so the payload -- and with it the revision -- comes
    from the note itself. A note that a later write moved on therefore reads back as its
    current revision: answering with the checksum the first call recorded would name a
    revision that the content returned is not, and a client conditioning its next write on
    that checksum would be told to rebase against a note it is not looking at.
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
    return EntityResponseV2.model_validate(runtime_note_content_payload_as_dict(payload))
