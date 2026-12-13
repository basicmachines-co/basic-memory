"""Write receipts: claiming a key once, replaying it, refusing it and expiring it.

These run against the real database the `session_maker` fixture provides.
"""

import asyncio
from datetime import timedelta

import pytest

from basic_memory import db
from basic_memory.models.write_receipt import WriteReceipt
from basic_memory.services import write_receipts
from basic_memory.services.write_receipts import (
    RECEIPT_DONE,
    RECEIPT_PENDING,
    ReceiptClaim,
    ReceiptInProgress,
    ReceiptKeyReused,
    ReceiptReplay,
    WriteReceiptService,
    write_receipt_payload_hash,
)

OPERATION = "edit"
TARGET = "entity-external-id"
PAYLOAD = {"operation": "append", "content": "tail"}
RESPONSE: dict[str, object] = {"kind": "edited", "external_id": TARGET, "db_checksum": "a" * 64}


def digest(payload: dict[str, object] | None = None) -> str:
    return write_receipt_payload_hash(
        operation=OPERATION,
        project_external_id="project",
        target=TARGET,
        payload=payload if payload is not None else PAYLOAD,
    )


async def insert_receipt(
    session_maker,
    project_id: int,
    *,
    key: str,
    status: str,
    payload_hash: str | None = None,
    operation: str = OPERATION,
    response: dict[str, object] | None = None,
    created_at=None,
) -> None:
    async with db.scoped_session(session_maker) as session:
        session.add(
            WriteReceipt(
                project_id=project_id,
                idempotency_key=key,
                operation=operation,
                payload_hash=payload_hash if payload_hash is not None else digest(),
                status=status,
                response=response,
                created_at=created_at or write_receipts.write_receipt_utc_now(),
            )
        )


async def receipt_rows(session_maker, project_id: int) -> list[WriteReceipt]:
    async with db.scoped_session(session_maker) as session:
        result = await session.execute(
            WriteReceipt.__table__.select().where(WriteReceipt.project_id == project_id)
        )
        return [WriteReceipt(**row._mapping) for row in result]


async def begin(service: WriteReceiptService, project_id: int, *, key: str, payload_hash=None):
    return await service.begin(
        project_id=project_id,
        idempotency_key=key,
        operation=OPERATION,
        payload_hash=payload_hash if payload_hash is not None else digest(),
    )


@pytest.mark.asyncio
async def test_a_key_is_claimed_once_then_replayed(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)

    claimed = await begin(service, test_project.id, key="once")
    assert isinstance(claimed, ReceiptClaim)

    # A retry that arrives while the first call still runs must not edit again.
    assert isinstance(await begin(service, test_project.id, key="once"), ReceiptInProgress)

    await service.finish(claim=claimed, response=RESPONSE)

    replayed = await begin(service, test_project.id, key="once")
    assert isinstance(replayed, ReceiptReplay)
    assert dict(replayed.response) == RESPONSE


@pytest.mark.asyncio
async def test_a_key_reused_for_another_payload_is_refused(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)
    claimed = await begin(service, test_project.id, key="reused")
    assert isinstance(claimed, ReceiptClaim)
    await service.finish(claim=claimed, response=RESPONSE)

    other = await begin(
        service,
        test_project.id,
        key="reused",
        payload_hash=digest({"operation": "append", "content": "something else"}),
    )
    assert isinstance(other, ReceiptKeyReused)


@pytest.mark.asyncio
async def test_a_key_reused_by_the_other_tool_is_refused(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)
    claimed = await begin(service, test_project.id, key="shared")
    assert isinstance(claimed, ReceiptClaim)
    await service.finish(claim=claimed, response=RESPONSE)

    other_tool = await service.begin(
        project_id=test_project.id,
        idempotency_key="shared",
        operation="write",
        payload_hash=write_receipt_payload_hash(
            operation="write",
            project_external_id="project",
            target=TARGET,
            payload=PAYLOAD,
        ),
    )
    assert isinstance(other_tool, ReceiptKeyReused)


@pytest.mark.asyncio
async def test_a_live_pending_claim_is_not_taken_over(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)
    await insert_receipt(session_maker, test_project.id, key="live", status=RECEIPT_PENDING)

    assert isinstance(await begin(service, test_project.id, key="live"), ReceiptInProgress)


@pytest.mark.asyncio
async def test_a_stale_pending_claim_is_taken_over_once(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)
    await insert_receipt(
        session_maker,
        test_project.id,
        key="stale",
        status=RECEIPT_PENDING,
        created_at=write_receipts.write_receipt_utc_now() - timedelta(minutes=6),
    )

    taken = await begin(service, test_project.id, key="stale")
    assert isinstance(taken, ReceiptClaim)

    # The takeover refreshed the claim, so a third call waits for it instead of applying
    # the change a second time.
    assert isinstance(await begin(service, test_project.id, key="stale"), ReceiptInProgress)


@pytest.mark.asyncio
async def test_concurrent_calls_with_one_key_claim_it_once(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)

    outcomes = await asyncio.gather(
        begin(service, test_project.id, key="racing"),
        begin(service, test_project.id, key="racing"),
    )

    claims = [outcome for outcome in outcomes if isinstance(outcome, ReceiptClaim)]
    others = [
        outcome for outcome in outcomes if isinstance(outcome, (ReceiptInProgress, ReceiptReplay))
    ]
    assert len(claims) == 1
    assert len(others) == 1


@pytest.mark.asyncio
async def test_abandoning_a_claim_lets_a_corrected_retry_through(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)
    claimed = await begin(service, test_project.id, key="abandoned")
    assert isinstance(claimed, ReceiptClaim)

    await service.abandon(claim=claimed)
    assert await receipt_rows(session_maker, test_project.id) == []

    retried = await begin(service, test_project.id, key="abandoned")
    assert isinstance(retried, ReceiptClaim)


@pytest.mark.asyncio
async def test_an_expired_receipt_is_deleted_and_not_replayed(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)
    await insert_receipt(
        session_maker,
        test_project.id,
        key="expired",
        status=RECEIPT_DONE,
        response=RESPONSE,
        created_at=write_receipts.write_receipt_utc_now() - timedelta(hours=25),
    )

    # Past the retention window this is a new request, not a replay of an old outcome.
    claimed = await begin(service, test_project.id, key="expired")
    assert isinstance(claimed, ReceiptClaim)

    rows = await receipt_rows(session_maker, test_project.id)
    assert [(row.idempotency_key, row.status) for row in rows] == [("expired", RECEIPT_PENDING)]


@pytest.mark.asyncio
async def test_a_recent_receipt_is_kept(session_maker, test_project):
    service = WriteReceiptService(session_maker=session_maker)
    claimed = await begin(service, test_project.id, key="recent")
    assert isinstance(claimed, ReceiptClaim)
    await service.finish(claim=claimed, response=RESPONSE)

    assert len(await receipt_rows(session_maker, test_project.id)) == 1
