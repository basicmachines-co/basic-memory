"""One path-addressed write, with expected outcomes preserved across HTTP."""

from dataclasses import asdict
from typing import Annotated, Any, Mapping, assert_never

import logfire
from fastapi import APIRouter, HTTPException, Path
from sqlalchemy.ext.asyncio import AsyncSession

from basic_memory.deps import (
    AppConfigDep,
    EntityRepositoryV2ExternalDep,
    NoteContentMaterializationProviderDep,
    NoteContentMutationServiceDep,
    NoteContentQueryServiceDep,
    ProjectExternalIdPathDep,
    ProjectRepositoryDep,
    RelationResolutionSchedulerDep,
    SessionMakerDep,
)
from basic_memory.indexing.accepted_note_mutation_runner import AcceptedNoteMutationChange
from basic_memory.runtime.note_content import runtime_note_content_payload_as_dict
from basic_memory.schemas.v2.entity import EntityResponseV2
from basic_memory.schemas.v2.note_write import (
    NoteAlreadyExists,
    NoteCreated,
    NoteLocked,
    NoteRevisionConflict,
    NoteTargetMoved,
    NoteUnchanged,
    NoteUpdated,
    WriteNoteRequest,
    WriteNoteResponse,
)
from basic_memory.services.note_content_writes import (
    NoteContentMutationKind,
    NoteContentMutationServiceError,
    note_content_mutation_error_from_rejection,
)
from basic_memory.services.note_write_outcomes import (
    AlreadyExists,
    Created,
    Locked,
    Rejected,
    RevisionConflict,
    TargetMoved,
    Unchanged,
    Updated,
)
from basic_memory.services.write_receipts import (
    ReceiptClaim,
    ReceiptInProgress,
    ReceiptKeyReused,
    ReceiptReplay,
    WriteReceiptService,
    write_receipt_payload_hash,
)
from basic_memory.api.v2.write_receipt_http import (
    IDEMPOTENCY_KEY_REUSED,
    RECORDED_WRITE_KIND,
    WRITE_IN_PROGRESS,
    idempotency_conflict,
    replayed_note_entity,
    write_receipt_response,
)
from basic_memory.services.note_content_reads import NoteContentQueryService
from basic_memory.utils import build_permalink_resolution_candidates
from basic_memory.workspace_context import current_workspace_permalink_context

router = APIRouter()


async def _replayed_write_response(
    *,
    project_external_id: str,
    stored: Mapping[str, Any],
    note_content_query_service: NoteContentQueryService,
) -> WriteNoteResponse:
    """Answer a retried write with the first call's outcome, marked as a replay."""
    entity = await replayed_note_entity(
        project_external_id=project_external_id,
        stored=stored,
        note_content_query_service=note_content_query_service,
    )
    match stored.get("kind"):
        case "created":
            return NoteCreated(entity=entity, replayed=True)
        case "updated":
            return NoteUpdated(entity=entity, replayed=True)
        case "unchanged":
            return NoteUnchanged(entity=entity, replayed=True)
        case _:  # pragma: no cover - only these kinds are ever recorded
            raise idempotency_conflict(
                code=IDEMPOTENCY_KEY_REUSED,
                message="The recorded outcome of this idempotency_key is unreadable",
            )


@router.post("/write", response_model=WriteNoteResponse)
async def write_note(
    data: WriteNoteRequest,
    project_id: ProjectExternalIdPathDep,
    project_external_id: Annotated[str, Path(alias="project_id")],
    project_repository: ProjectRepositoryDep,
    entity_repository: EntityRepositoryV2ExternalDep,
    session_maker: SessionMakerDep,
    note_content_mutation_service: NoteContentMutationServiceDep,
    note_content_materialization_provider: NoteContentMaterializationProviderDep,
    note_content_query_service: NoteContentQueryServiceDep,
    relation_resolution_scheduler: RelationResolutionSchedulerDep,
    app_config: AppConfigDep,
) -> WriteNoteResponse:
    """Create at the requested path or replace the note that currently owns it."""
    with logfire.span(
        "api.request.knowledge.write_note",
        entrypoint="api",
        domain="knowledge",
        action="write_note",
    ):
        # Release the read connection before the mutation opens its own transaction.
        async with session_maker() as session:
            project = await project_repository.get_by_id(session, project_id)
        if project is None:
            raise HTTPException(status_code=404, detail="Project not found")
        workspace = current_workspace_permalink_context()
        candidates = build_permalink_resolution_candidates(
            data.note.file_path,
            project.permalink,
            include_project=app_config.permalinks_include_project,
            workspace_permalink=(
                workspace.workspace_slug
                if workspace and workspace.should_prefix_permalinks
                else None
            ),
        )

        # Trigger: the caller sent an idempotency_key.
        # Why: a retry of a write whose response was lost must land once, and it must answer
        # with what the first call did rather than writing the note again.
        # Outcome: this call owns the key and completes or abandons it, or it answers from
        # the receipt the first call left and changes nothing.
        receipts = WriteReceiptService(session_maker=session_maker)
        claim: ReceiptClaim | None = None
        if data.idempotency_key is not None:
            begun = await receipts.begin(
                project_id=project.id,
                idempotency_key=data.idempotency_key,
                operation="write",
                payload_hash=write_receipt_payload_hash(
                    operation="write",
                    project_external_id=project_external_id,
                    target=data.note.file_path,
                    payload=data.model_dump(mode="json", exclude={"idempotency_key"}),
                ),
            )
            match begun:
                case ReceiptClaim():
                    claim = begun
                case ReceiptReplay(response=stored):
                    return await _replayed_write_response(
                        project_external_id=project_external_id,
                        stored=stored,
                        note_content_query_service=note_content_query_service,
                    )
                case ReceiptKeyReused():
                    raise idempotency_conflict(
                        code=IDEMPOTENCY_KEY_REUSED,
                        message=(
                            "This idempotency_key was already used for a different write. "
                            "Nothing was written."
                        ),
                    )
                case ReceiptInProgress():
                    raise idempotency_conflict(
                        code=WRITE_IN_PROGRESS,
                        message=(
                            "Another write with this idempotency_key is still running. "
                            "Retry shortly."
                        ),
                    )

        # Trigger: the write's mutation is accepted inside the service's transaction.
        # Why: a receipt recorded after the commit leaves a window where the note changed and
        # its key stayed pending, so a retry after the takeover window writes again.
        # Outcome: the receipt commits with the note, or both roll back.
        recorded = False

        async def complete_receipt(
            session: AsyncSession,
            mutation_kind: NoteContentMutationKind,
            change: AcceptedNoteMutationChange,
        ) -> None:
            nonlocal recorded
            assert claim is not None
            await receipts.complete_in_session(
                session,
                claim=claim,
                response=write_receipt_response(
                    kind=RECORDED_WRITE_KIND[mutation_kind], payload=change.payload
                ),
            )
            recorded = True

        # Trigger: the write raised or refused after the key was claimed.
        # Why: a receipt that is never released turns the caller's corrected retry into a
        # 409 until the takeover window passes, which is the opposite of what a key is for.
        # Outcome: the claim is dropped, so a corrected retry runs as a first call.
        try:
            try:
                outcome = await note_content_mutation_service.write_note(
                    project_external_id=project_external_id,
                    data=data.note,
                    overwrite=data.overwrite,
                    entity_repository=entity_repository,
                    permalink_candidates=candidates,
                    user_profile_id=None,
                    source="api",
                    expected_checksum=data.expected_checksum,
                    replace_frontmatter=data.replace_frontmatter,
                    accept_completion=complete_receipt if claim is not None else None,
                )
            except NoteContentMutationServiceError as error:
                raise HTTPException(status_code=error.status_code, detail=error.detail) from error

            match outcome:
                case Created(change=change) | Updated(change=change):
                    accepted = await note_content_materialization_provider.materialize_write_change(
                        change
                    )
                    entity = EntityResponseV2.model_validate(
                        runtime_note_content_payload_as_dict(accepted.payload)
                    )
                    # The materialization job embeds the note after indexing its file
                    # (#1732); relation resolution stays a runtime-injected scheduler.
                    relation_resolution_scheduler.schedule_relation_resolution(
                        project_id=project_id
                    )
                    match outcome:
                        case Created():
                            response: WriteNoteResponse = NoteCreated(entity=entity)
                        case _:
                            response = NoteUpdated(entity=entity)
                case Unchanged(payload=payload):
                    # Nothing was written, so nothing is materialized or resolved: the
                    # stored note already is what this write asked for. There is no mutation
                    # to commit a receipt with, so it is recorded on its own.
                    entity = EntityResponseV2.model_validate(
                        runtime_note_content_payload_as_dict(payload)
                    )
                    response = NoteUnchanged(entity=entity)
                    if claim is not None:
                        await receipts.finish(
                            claim=claim,
                            response=write_receipt_response(kind="unchanged", payload=payload),
                        )
                        recorded = True
                case AlreadyExists(file_path=file_path, note=existing):
                    # existing is None only when no note can be named at the path.
                    response = NoteAlreadyExists(
                        file_path=file_path,
                        external_id=existing.external_id if existing else None,
                        permalink=existing.permalink if existing else None,
                    )
                case TargetMoved(note=note):
                    response = NoteTargetMoved(**asdict(note))
                case Locked(message=message):
                    response = NoteLocked(message=message)
                case RevisionConflict(file_path=file_path, current_db_checksum=current, note=note):
                    response = NoteRevisionConflict(
                        file_path=file_path,
                        db_checksum=current,
                        title=note.title if note else None,
                        permalink=note.permalink if note else None,
                    )
                case Rejected(rejection=rejection):
                    error = note_content_mutation_error_from_rejection(rejection)
                    raise HTTPException(status_code=error.status_code, detail=error.detail)
                case _:
                    assert_never(outcome)
        finally:
            # A refusal, a raised write or a lost claim leaves no receipt: the caller's
            # corrected retry must run instead of replaying an outcome that never happened.
            if claim is not None and not recorded:
                await receipts.abandon(claim=claim)

        return response
