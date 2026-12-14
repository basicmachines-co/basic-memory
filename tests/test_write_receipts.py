"""Write receipts: claiming a key once, replaying it, refusing it and expiring it.

These run against the real database the `session_maker` fixture provides.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from basic_memory import db
from basic_memory.models.write_receipt import WriteReceipt
from basic_memory.services import write_receipts
from basic_memory.services.write_receipts import (
    RECEIPT_DONE,
    RECEIPT_PENDING,
    ReceiptClaim,
    ReceiptClaimLost,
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


class FakeClock:
    """A clock the receipt windows read, so a test can wait out five minutes in no time."""

    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


@pytest.fixture(name="clock")
def _clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    clock = FakeClock(datetime.now(timezone.utc))
    monkeypatch.setattr(write_receipts, "write_receipt_utc_now", clock)
    return clock


async def insert_receipt(
    session_maker,
    project_id: int,
    *,
    key: str,
    status: str,
    payload_hash: str | None = None,
    operation: str = OPERATION,
    response: dict[str, object] | None = None,
    created_at: datetime | None = None,
) -> None:
    async with db.scoped_session(session_maker) as session:
        session.add(
            WriteReceipt(
                project_id=project_id,
                idempotency_key=key,
                operation=operation,
                payload_hash=payload_hash if payload_hash is not None else digest(),
                claim_token=f"token-{key}",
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


async def stored_receipt(session_maker, project_id: int, key: str) -> WriteReceipt:
    async with db.scoped_session(session_maker) as session:
        return (
            await session.execute(
                select(WriteReceipt).where(
                    WriteReceipt.project_id == project_id,
                    WriteReceipt.idempotency_key == key,
                )
            )
        ).scalar_one()


async def begin(service: WriteReceiptService, project_id: int, *, key: str, payload_hash=None):
    return await service.begin(
        project_id=project_id,
        idempotency_key=key,
        operation=OPERATION,
        payload_hash=payload_hash if payload_hash is not None else digest(),
    )


@pytest.mark.asyncio
async def test_a_key_is_claimed_once_then_replayed(session_maker, test_project, clock):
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
async def test_a_key_reused_for_another_payload_is_refused(session_maker, test_project, clock):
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
async def test_a_key_reused_by_the_other_tool_is_refused(session_maker, test_project, clock):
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
async def test_a_live_pending_claim_is_not_taken_over(session_maker, test_project, clock):
    service = WriteReceiptService(session_maker=session_maker)
    await insert_receipt(session_maker, test_project.id, key="live", status=RECEIPT_PENDING)

    assert isinstance(await begin(service, test_project.id, key="live"), ReceiptInProgress)


@pytest.mark.asyncio
async def test_a_stale_pending_claim_is_taken_over_once(session_maker, test_project, clock):
    service = WriteReceiptService(session_maker=session_maker)
    await insert_receipt(
        session_maker,
        test_project.id,
        key="stale",
        status=RECEIPT_PENDING,
        created_at=clock() - timedelta(minutes=6),
    )

    taken = await begin(service, test_project.id, key="stale")
    assert isinstance(taken, ReceiptClaim)

    # The takeover refreshed the claim, so a third call waits for it instead of applying
    # the change a second time.
    assert isinstance(await begin(service, test_project.id, key="stale"), ReceiptInProgress)


@pytest.mark.asyncio
async def test_a_stale_claim_cannot_abandon_the_claim_that_took_it_over(
    session_maker, test_project, clock
):
    service = WriteReceiptService(session_maker=session_maker)
    stale = await begin(service, test_project.id, key="taken")
    assert isinstance(stale, ReceiptClaim)

    clock.advance(timedelta(minutes=6))
    successor = await begin(service, test_project.id, key="taken")
    assert isinstance(successor, ReceiptClaim)
    assert successor.claim_token != stale.claim_token

    # Trigger: the call that lost its key gives up after its successor claimed it.
    # Why: its delete must not remove a row another call now owns, or a third retry would
    # claim the key and apply the change beside the successor.
    # Outcome: the successor's claim survives and a third call still waits for it.
    await service.abandon(claim=stale)
    assert (await stored_receipt(session_maker, test_project.id, "taken")).claim_token == (
        successor.claim_token
    )
    assert isinstance(await begin(service, test_project.id, key="taken"), ReceiptInProgress)


@pytest.mark.asyncio
async def test_a_stale_claim_cannot_complete_the_claim_that_took_it_over(
    session_maker, test_project, clock
):
    service = WriteReceiptService(session_maker=session_maker)
    stale = await begin(service, test_project.id, key="superseded")
    assert isinstance(stale, ReceiptClaim)

    clock.advance(timedelta(minutes=6))
    assert isinstance(await begin(service, test_project.id, key="superseded"), ReceiptClaim)

    with pytest.raises(ReceiptClaimLost):
        await service.finish(claim=stale, response=RESPONSE)

    # The successor's pending row is untouched, so its retry keeps waiting instead of
    # replaying an outcome recorded against a different call.
    row = await stored_receipt(session_maker, test_project.id, "superseded")
    assert (row.status, row.response) == (RECEIPT_PENDING, None)


@pytest.mark.asyncio
async def test_completing_in_the_mutations_session_rolls_back_with_it(
    session_maker, test_project, clock
):
    service = WriteReceiptService(session_maker=session_maker)
    claim = await begin(service, test_project.id, key="transactional")
    assert isinstance(claim, ReceiptClaim)

    # Trigger: the caller's transaction fails after the receipt is written into it.
    # Why: a receipt that committed on its own would replay an outcome whose note never
    # landed, and the corrected retry would answer from it.
    # Outcome: the completion rolls back with the mutation and the key stays claimable.
    with pytest.raises(RuntimeError):
        async with db.scoped_session(session_maker) as session:
            await service.complete_in_session(session, claim=claim, response=RESPONSE)
            raise RuntimeError("the mutation failed after completing its receipt")

    assert (await stored_receipt(session_maker, test_project.id, "transactional")).status == (
        RECEIPT_PENDING
    )


@pytest.mark.asyncio
async def test_concurrent_calls_with_one_key_claim_it_once(session_maker, test_project, clock):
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
async def test_abandoning_a_claim_lets_a_corrected_retry_through(
    session_maker, test_project, clock
):
    service = WriteReceiptService(session_maker=session_maker)
    claimed = await begin(service, test_project.id, key="abandoned")
    assert isinstance(claimed, ReceiptClaim)

    await service.abandon(claim=claimed)
    assert await receipt_rows(session_maker, test_project.id) == []

    retried = await begin(service, test_project.id, key="abandoned")
    assert isinstance(retried, ReceiptClaim)


@pytest.mark.asyncio
async def test_an_expired_receipt_is_deleted_and_not_replayed(session_maker, test_project, clock):
    service = WriteReceiptService(session_maker=session_maker)
    await insert_receipt(
        session_maker,
        test_project.id,
        key="expired",
        status=RECEIPT_DONE,
        response=RESPONSE,
        created_at=clock() - timedelta(hours=25),
    )

    # Past the retention window this is a new request, not a replay of an old outcome.
    claimed = await begin(service, test_project.id, key="expired")
    assert isinstance(claimed, ReceiptClaim)

    rows = await receipt_rows(session_maker, test_project.id)
    assert [(row.idempotency_key, row.status) for row in rows] == [("expired", RECEIPT_PENDING)]


@pytest.mark.asyncio
async def test_an_expired_key_past_the_purge_limit_is_still_new(session_maker, test_project, clock):
    """The retention window holds for a key the bounded purge never reaches."""
    expired_at = clock() - timedelta(hours=25)
    for index in range(write_receipts.PURGE_LIMIT + 2):
        await insert_receipt(
            session_maker,
            test_project.id,
            key=f"expired-{index}",
            status=RECEIPT_DONE,
            response=RESPONSE,
            created_at=expired_at,
        )
    service = WriteReceiptService(session_maker=session_maker)

    # The key's own row is past the window and past the purge's reach in one pass, so it must
    # not replay: the expiry is decided by the row itself, not only by the sweep.
    claimed = await begin(service, test_project.id, key=f"expired-{write_receipts.PURGE_LIMIT + 1}")
    assert isinstance(claimed, ReceiptClaim)

    reclaimable = await stored_receipt(
        session_maker, test_project.id, f"expired-{write_receipts.PURGE_LIMIT + 1}"
    )
    assert (reclaimable.status, reclaimable.claim_token) == (RECEIPT_PENDING, claimed.claim_token)
    # The sweep is bounded, so rows older than the window can outlive one claim; they are
    # collected by the claims that follow and never replayed in the meantime.
    assert len(await receipt_rows(session_maker, test_project.id)) < (
        write_receipts.PURGE_LIMIT + 2
    )


@pytest.mark.asyncio
async def test_a_recent_receipt_is_kept(session_maker, test_project, clock):
    service = WriteReceiptService(session_maker=session_maker)
    claimed = await begin(service, test_project.id, key="recent")
    assert isinstance(claimed, ReceiptClaim)
    await service.finish(claim=claimed, response=RESPONSE)

    assert len(await receipt_rows(session_maker, test_project.id)) == 1
