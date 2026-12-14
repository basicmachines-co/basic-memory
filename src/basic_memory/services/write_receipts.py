"""Receipts that make a retried note write land once.

A note write may carry an idempotency key. The call claims the key before it mutates
anything and completes the claim inside the transaction that accepts the mutation, so a
retry of a call whose response was lost reads the first call's outcome back instead of
applying the change twice. Because the completion shares the mutation's transaction, a
failure between accepting the change and recording it cannot leave a receipt that a retry
would re-apply: both land or neither does.

Nothing here holds a lock across the mutation: the claim commits in its own short
transaction first and the mutation runs in its own. A claim left ``pending`` by a call that
died is taken over after a few minutes, which is the only way to let a dead key through
without ever running two applies side by side. Each acquisition carries its own token, so
the call that lost its key cannot complete or abandon the row its successor now owns.

Retention is enforced twice: every claim deletes receipts past the retention window in a
transaction of its own, and a key whose own row is past the window is reclaimed in place,
so an expired receipt is a new request even when the bounded purge never reached it.
"""

import hashlib
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from sqlalchemy import ColumnElement, CursorResult, delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.models.write_receipt import WriteReceipt

# A pending claim older than this belongs to a call that died, so a retry may take it over.
# A shorter window would let a slow first call and its retry both apply the change.
TAKEOVER_AFTER = timedelta(minutes=5)

# Receipts outlive any agent retry loop without letting the table grow without bound.
RETENTION = timedelta(hours=24)

# Each claim deletes at most this many expired receipts, which keeps that delete bounded.
PURGE_LIMIT = 500

RECEIPT_PENDING = "pending"
RECEIPT_DONE = "done"

type WriteReceiptOperation = Literal["write", "edit"]


def write_receipt_utc_now() -> datetime:
    """The clock the retention and takeover windows read, so tests can move it."""
    return datetime.now(timezone.utc)


def write_receipt_payload_hash(
    *,
    operation: WriteReceiptOperation,
    project_external_id: str,
    target: str,
    payload: Mapping[str, Any],
) -> str:
    """Digest a request so the same retry always produces the same value.

    The operation, the project and the target are part of the digest: the same key sent to
    another note, or to the other tool, is a different request even when the body matches.
    """
    canonical = json.dumps(
        [operation, project_external_id, target, payload],
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class ReceiptClaimLost(Exception):
    """The claim was superseded before it could record its outcome.

    Raised inside the mutation's transaction, so the mutation rolls back with it. The call
    that took the key over is the one that applies the change, and the caller's next retry
    answers from that call's receipt.
    """


@dataclass(frozen=True, slots=True)
class ReceiptClaim:
    """This call owns the key and must complete or abandon it."""

    project_id: int
    idempotency_key: str
    payload_hash: str
    claim_token: str


@dataclass(frozen=True, slots=True)
class ReceiptReplay:
    """The key already finished; return its stored outcome and change nothing."""

    response: Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class ReceiptKeyReused:
    """The key already carried a different request."""


@dataclass(frozen=True, slots=True)
class ReceiptInProgress:
    """Another call holds the key and has not finished yet."""


type ReceiptBegun = ReceiptClaim | ReceiptReplay | ReceiptKeyReused | ReceiptInProgress


def _owned(claim: ReceiptClaim) -> tuple[ColumnElement[bool], ...]:
    # The token is the acquisition's identity: a takeover rewrites it, so only the call that
    # still holds it can complete or abandon the row.
    return (
        WriteReceipt.project_id == claim.project_id,
        WriteReceipt.idempotency_key == claim.idempotency_key,
        WriteReceipt.payload_hash == claim.payload_hash,
        WriteReceipt.claim_token == claim.claim_token,
    )


def _claim(*, project_id: int, idempotency_key: str, payload_hash: str) -> ReceiptClaim:
    return ReceiptClaim(
        project_id=project_id,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash,
        claim_token=uuid.uuid4().hex,
    )


def _as_utc(value: datetime) -> datetime:
    """Read a stored timestamp as UTC.

    SQLite does not keep the offset on a ``DateTime(timezone=True)`` column and hands the
    value back naive, so both backends must compare against the same kind of datetime.
    """
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _one_row(result: Any) -> bool:
    """Whether an UPDATE or DELETE touched the row it was fenced to."""
    return isinstance(result, CursorResult) and result.rowcount == 1


class WriteReceiptService:
    """Claim, complete and abandon the idempotency keys of note writes."""

    def __init__(self, *, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self.session_maker = session_maker

    async def begin(
        self,
        *,
        project_id: int,
        idempotency_key: str,
        operation: WriteReceiptOperation,
        payload_hash: str,
    ) -> ReceiptBegun:
        """Claim the key, or report what the call that owns it already did."""
        now = write_receipt_utc_now()
        # Trigger: some receipts are past the retention window.
        # Why: the table must not grow without bound, and this is the only sweep there is.
        # Outcome: expired rows are deleted in a transaction of their own, so a failed claim
        # below cannot roll the deletion back.
        await self._purge_expired(now=now)

        claim = _claim(
            project_id=project_id,
            idempotency_key=idempotency_key,
            payload_hash=payload_hash,
        )
        if await self._insert_pending(
            claim=claim,
            operation=operation,
            now=now,
        ):
            return claim

        receipt = await self._load(
            project_id=project_id,
            idempotency_key=idempotency_key,
        )
        # Trigger: the claiming call gave its key up between our insert and this read.
        # Why: no row means no finished outcome to replay and no holder to wait for.
        # Outcome: report a call in flight; the caller's retry claims the key next time.
        if receipt is None:  # pragma: no cover - needs an abandon racing this insert
            return ReceiptInProgress()
        return await self._resolve_claim(
            receipt,
            operation=operation,
            payload_hash=payload_hash,
            now=now,
        )

    async def complete_in_session(
        self,
        session: AsyncSession,
        *,
        claim: ReceiptClaim,
        response: Mapping[str, Any],
    ) -> None:
        """Record the outcome on the caller's session, so it commits with the mutation.

        A mutation that commits without its receipt turns the caller's retry into a second
        apply once the takeover window passes, so the two must share one transaction.
        """
        result = await session.execute(
            update(WriteReceipt)
            .where(*_owned(claim))
            .values(status=RECEIPT_DONE, response=dict(response))
        )
        # Trigger: the update matched no row.
        # Why: this claim was taken over, so another call owns the key and is applying the
        # change; recording here would hand that call's receipt to this one's outcome.
        # Outcome: raise inside the mutation's transaction so the change rolls back with it.
        if not _one_row(result):
            raise ReceiptClaimLost(
                f"The idempotency_key {claim.idempotency_key!r} was taken over by another call"
            )

    async def finish(
        self,
        *,
        claim: ReceiptClaim,
        response: Mapping[str, Any],
    ) -> None:
        """Record the outcome in a transaction of its own, for a call that changed nothing."""
        async with db.scoped_session(self.session_maker) as session:
            await self.complete_in_session(session, claim=claim, response=response)

    async def abandon(self, *, claim: ReceiptClaim) -> None:
        """Drop the claim of a mutation that raised or refused, so a corrected retry runs.

        Fenced on the claim's token: a stale call whose key was taken over leaves the
        successor's row alone.
        """
        async with db.scoped_session(self.session_maker) as session:
            await session.execute(delete(WriteReceipt).where(*_owned(claim)))

    async def _insert_pending(
        self,
        *,
        claim: ReceiptClaim,
        operation: WriteReceiptOperation,
        now: datetime,
    ) -> bool:
        """Insert the pending claim; false when another call already holds the key."""
        receipt = WriteReceipt(
            project_id=claim.project_id,
            idempotency_key=claim.idempotency_key,
            operation=operation,
            payload_hash=claim.payload_hash,
            claim_token=claim.claim_token,
            status=RECEIPT_PENDING,
            response=None,
            created_at=now,
        )
        try:
            async with db.scoped_session(self.session_maker) as session:
                session.add(receipt)
        # Trigger: the key's unique constraint rejected the claim.
        # Why: another call inserted it first, completed or still running.
        # Outcome: the caller reads that row and answers from it.
        except IntegrityError:
            return False
        return True

    async def _resolve_claim(
        self,
        receipt: WriteReceipt,
        *,
        operation: WriteReceiptOperation,
        payload_hash: str,
        now: datetime,
    ) -> ReceiptBegun:
        """Say what the caller should do about the row that refused the insert."""
        # Trigger: this key's own receipt is past the retention window.
        # Why: the window must hold for a key the bounded purge never reached, or an
        # expired receipt would replay and its row would stay forever.
        # Outcome: the expired row is reclaimed for this request instead of replayed.
        if _as_utc(receipt.created_at) < now - RETENTION:
            return await self._reclaim_expired(
                receipt,
                operation=operation,
                payload_hash=payload_hash,
                now=now,
            )

        # Trigger: the same key, but the request behind it was different.
        # Why: the stored outcome answers another question, and applying this one would let
        # a client mistake two requests for one.
        # Outcome: refuse without changing anything.
        if receipt.operation != operation or receipt.payload_hash != payload_hash:
            return ReceiptKeyReused()

        if receipt.status == RECEIPT_DONE and receipt.response is not None:
            return ReceiptReplay(response=receipt.response)

        return await self._take_over(
            receipt,
            operation=operation,
            payload_hash=payload_hash,
            now=now,
        )

    async def _reclaim_expired(
        self,
        receipt: WriteReceipt,
        *,
        operation: WriteReceiptOperation,
        payload_hash: str,
        now: datetime,
    ) -> ReceiptBegun:
        """Reuse an expired receipt for this request, atomically."""
        claim = _claim(
            project_id=receipt.project_id,
            idempotency_key=receipt.idempotency_key,
            payload_hash=payload_hash,
        )
        async with db.scoped_session(self.session_maker) as session:
            result = await session.execute(
                update(WriteReceipt)
                .where(
                    WriteReceipt.id == receipt.id,
                    WriteReceipt.claim_token == receipt.claim_token,
                    WriteReceipt.created_at < now - RETENTION,
                )
                .values(
                    operation=operation,
                    payload_hash=payload_hash,
                    claim_token=claim.claim_token,
                    status=RECEIPT_PENDING,
                    response=None,
                    created_at=now,
                )
            )
        # One row means this call owns the key now; zero means a concurrent retry reclaimed
        # it first and is already applying the change.
        return claim if _one_row(result) else ReceiptInProgress()

    async def _take_over(
        self,
        receipt: WriteReceipt,
        *,
        operation: WriteReceiptOperation,
        payload_hash: str,
        now: datetime,
    ) -> ReceiptBegun:
        """Take a stale pending claim over; report it in flight when it is still live."""
        claim = _claim(
            project_id=receipt.project_id,
            idempotency_key=receipt.idempotency_key,
            payload_hash=payload_hash,
        )
        async with db.scoped_session(self.session_maker) as session:
            result = await session.execute(
                update(WriteReceipt)
                .where(
                    WriteReceipt.id == receipt.id,
                    WriteReceipt.claim_token == receipt.claim_token,
                    WriteReceipt.status == RECEIPT_PENDING,
                    WriteReceipt.created_at < now - TAKEOVER_AFTER,
                )
                .values(
                    payload_hash=payload_hash,
                    operation=operation,
                    claim_token=claim.claim_token,
                    created_at=now,
                )
            )
        # The rowcount decides: one row means this call now owns the key, zero means the
        # original call is still running or a concurrent retry took it first.
        return claim if _one_row(result) else ReceiptInProgress()

    async def _purge_expired(self, *, now: datetime) -> None:
        """Delete a bounded slice of the receipts past the retention window."""
        expired = (
            select(WriteReceipt.id)
            .where(WriteReceipt.created_at < now - RETENTION)
            .limit(PURGE_LIMIT)
            .scalar_subquery()
        )
        async with db.scoped_session(self.session_maker) as session:
            await session.execute(delete(WriteReceipt).where(WriteReceipt.id.in_(expired)))

    async def _load(
        self,
        *,
        project_id: int,
        idempotency_key: str,
    ) -> WriteReceipt | None:
        async with db.scoped_session(self.session_maker) as session:
            result = await session.execute(
                select(WriteReceipt).where(
                    WriteReceipt.project_id == project_id,
                    WriteReceipt.idempotency_key == idempotency_key,
                )
            )
            return result.scalar_one_or_none()
