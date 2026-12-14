"""Portable post-commit enqueue orchestration for accepted note changes."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Protocol

from basic_memory.runtime.cleanup import (
    RuntimeNoteFileDeleteEnqueuer,
    plan_note_file_delete_job_request,
)
from basic_memory.runtime.note_content import (
    RuntimeAcceptedNoteChange,
    RuntimeAcceptedNoteResponse,
    RuntimeNoteContentResponsePayload,
    RuntimeNoteMaterializationJobRequest,
    RuntimePendingNoteFileDelete,
    RuntimePendingNoteMaterialization,
    plan_note_materialization_job_request,
    runtime_note_content_payload_as_dict,
)
from basic_memory.runtime.storage import (
    ProjectId,
    RuntimeEntityId,
    RuntimeNoteContentVersion,
)


@dataclass(frozen=True, slots=True)
class AcceptedNoteEnqueueResult:
    """Immediate response state after accepted-note follow-up enqueueing."""

    status_code: int
    payload: RuntimeNoteContentResponsePayload


class AcceptedNoteMaterializationEnqueuer(Protocol):
    """Capability that enqueues a materialized-note write request."""

    async def enqueue_note_materialization(
        self,
        request: RuntimeNoteMaterializationJobRequest,
    ) -> None: ...


class AcceptedNoteMaterializationFailureMarker(Protocol):
    """Capability that records materialization enqueue failure in accepted note state."""

    async def mark_note_materialization_failed(
        self,
        *,
        project_id: ProjectId,
        entity_id: RuntimeEntityId,
        error_message: str,
    ) -> None: ...


class VersionBoundAcceptedNoteMaterializationFailureMarker(Protocol):
    """Failure marker that records the accepted version whose enqueue failed.

    Optional, because a marker written against the unversioned protocol above (Cloud's
    ``CloudNoteMaterializationFailureMarker`` accepts only the three keywords) must keep
    working unchanged.
    """

    async def mark_note_materialization_failed(
        self,
        *,
        project_id: ProjectId,
        entity_id: RuntimeEntityId,
        error_message: str,
        expected_db_version: RuntimeNoteContentVersion,
    ) -> None: ...


async def enqueue_accepted_note_materialization(
    accepted: RuntimeAcceptedNoteChange[RuntimeNoteContentResponsePayload],
    *,
    materialization_enqueuer: AcceptedNoteMaterializationEnqueuer,
    failure_marker: AcceptedNoteMaterializationFailureMarker,
    version_bound_failure_marker: VersionBoundAcceptedNoteMaterializationFailureMarker
    | None = None,
) -> AcceptedNoteEnqueueResult:
    """Queue materialization for an already-committed accepted note write."""
    materialization = require_accepted_note_materialization(accepted)

    try:
        await materialization_enqueuer.enqueue_note_materialization(
            plan_note_materialization_job_request(materialization)
        )
        return AcceptedNoteEnqueueResult(
            status_code=accepted.status_code,
            payload=accepted.payload,
        )
    except Exception as exc:
        await mark_failed_materialization_enqueue(
            failure_marker,
            materialization=materialization,
            error=exc,
            version_bound_failure_marker=version_bound_failure_marker,
        )
        return AcceptedNoteEnqueueResult(
            status_code=accepted.status_code,
            payload=note_materialization_enqueue_failed_payload(
                accepted.payload,
                error=exc,
            ),
        )


async def enqueue_accepted_note_write_jobs(
    accepted: RuntimeAcceptedNoteChange[RuntimeNoteContentResponsePayload],
    *,
    materialization_enqueuer: AcceptedNoteMaterializationEnqueuer,
    failure_marker: AcceptedNoteMaterializationFailureMarker,
    file_delete_enqueuer: RuntimeNoteFileDeleteEnqueuer,
    version_bound_failure_marker: VersionBoundAcceptedNoteMaterializationFailureMarker
    | None = None,
) -> AcceptedNoteEnqueueResult:
    """Queue writeback and any separate delete cleanup for an accepted note write."""
    result = await enqueue_accepted_note_materialization(
        accepted,
        materialization_enqueuer=materialization_enqueuer,
        failure_marker=failure_marker,
        version_bound_failure_marker=version_bound_failure_marker,
    )
    if accepted.file_delete is None:
        return result

    return await enqueue_accepted_note_file_delete_request(
        status_code=result.status_code,
        payload=result.payload,
        file_delete=accepted.file_delete,
        file_delete_enqueuer=file_delete_enqueuer,
    )


async def enqueue_accepted_note_file_delete(
    accepted: RuntimeAcceptedNoteChange[RuntimeNoteContentResponsePayload],
    *,
    file_delete_enqueuer: RuntimeNoteFileDeleteEnqueuer,
) -> AcceptedNoteEnqueueResult:
    """Queue file cleanup for an already-committed accepted note delete."""
    return await enqueue_accepted_note_file_delete_request(
        status_code=accepted.status_code,
        payload=accepted.payload,
        file_delete=require_accepted_note_file_delete(accepted),
        file_delete_enqueuer=file_delete_enqueuer,
    )


async def enqueue_accepted_note_file_delete_request(
    *,
    status_code: int,
    payload: RuntimeNoteContentResponsePayload,
    file_delete: RuntimePendingNoteFileDelete,
    file_delete_enqueuer: RuntimeNoteFileDeleteEnqueuer,
) -> AcceptedNoteEnqueueResult:
    """Queue one accepted note file cleanup request and update response state on failure."""
    try:
        await file_delete_enqueuer.enqueue_note_file_delete(
            plan_note_file_delete_job_request(file_delete)
        )
        return AcceptedNoteEnqueueResult(status_code=status_code, payload=payload)
    except Exception as exc:
        return AcceptedNoteEnqueueResult(
            status_code=status_code,
            payload=note_file_delete_enqueue_failed_payload(payload, error=exc),
        )


async def mark_failed_materialization_enqueue(
    failure_marker: AcceptedNoteMaterializationFailureMarker,
    *,
    materialization: RuntimePendingNoteMaterialization,
    error: Exception,
    version_bound_failure_marker: VersionBoundAcceptedNoteMaterializationFailureMarker
    | None = None,
) -> None:
    """Record enqueue failure while preserving both exceptions if bookkeeping fails."""
    try:
        # Trigger: the caller supplied a marker that can bind the failure to a version.
        # Why: an unversioned failure for version N is written over whatever the row
        #   holds now, which may be the newer accepted version N+1 (a pre-read cannot
        #   close that window either; only the version-guarded write can).
        # Outcome: the version-bound marker records the failure only while the row is
        #   still at the failed version. The plain marker keeps its exact old call.
        if version_bound_failure_marker is not None:
            await version_bound_failure_marker.mark_note_materialization_failed(
                project_id=materialization.project_id,
                entity_id=materialization.entity_id,
                error_message=str(error),
                expected_db_version=materialization.db_version,
            )
        else:
            await failure_marker.mark_note_materialization_failed(
                project_id=materialization.project_id,
                entity_id=materialization.entity_id,
                error_message=str(error),
            )
    except Exception as mark_exc:
        raise ExceptionGroup(
            "Failed to enqueue note materialization and mark the note as failed",
            [error, mark_exc],
        ) from error


def require_accepted_note_materialization(
    accepted: RuntimeAcceptedNoteChange[RuntimeNoteContentResponsePayload],
) -> RuntimePendingNoteMaterialization:
    """Return accepted materialization work or fail for the wrong operation shape."""
    if accepted.materialization is None:
        raise RuntimeError("Accepted note change does not contain a materialization")
    return accepted.materialization


def require_accepted_note_file_delete(
    accepted: RuntimeAcceptedNoteChange[RuntimeNoteContentResponsePayload],
) -> RuntimePendingNoteFileDelete:
    """Return accepted file cleanup work or fail for the wrong operation shape."""
    if accepted.file_delete is None:
        raise RuntimeError("Accepted note change does not contain a file delete")
    return accepted.file_delete


def note_materialization_enqueue_failed_payload(
    payload: RuntimeNoteContentResponsePayload,
    *,
    error: Exception,
) -> RuntimeNoteContentResponsePayload:
    """Return accepted-note response state after materialization enqueue failure."""
    if isinstance(payload, RuntimeAcceptedNoteResponse):
        return replace(
            payload,
            file_write_status="failed",
            last_materialization_error=str(error),
        )

    failed_payload = runtime_note_content_payload_as_dict(payload)
    failed_payload["file_write_status"] = "failed"
    failed_payload["last_materialization_error"] = str(error)
    return failed_payload


def note_file_delete_enqueue_failed_payload(
    payload: RuntimeNoteContentResponsePayload,
    *,
    error: Exception,
) -> RuntimeNoteContentResponsePayload:
    """Return accepted-note response state after file-delete enqueue failure."""
    failed_payload = runtime_note_content_payload_as_dict(payload)
    failed_payload["file_delete_status"] = "failed"
    failed_payload["error"] = str(error)
    return failed_payload
