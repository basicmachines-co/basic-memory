"""Receipts that make a retried note write land once.

A note write may carry an idempotency key. The call claims the key before it mutates
anything and completes the claim once the mutation commits, so a retry of a call whose
response was lost reads the first call's outcome back instead of applying the change twice.

Nothing here holds a lock across the mutation: the claim commits in its own short
transaction first, the mutation runs in its own, and completing the claim is a third. A
claim left ``pending`` by a call that died is taken over after a few minutes, which is the
only way to let a dead key through without ever running two applies side by side.

Retention is enforced by the claim itself: every claim deletes the receipts past the
retention window in the same transaction, so a replay after that window is a new request
and the table never needs a scheduler.
"""

import hashlib
import json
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


@dataclass(frozen=True, slots=True)
class ReceiptClaim:
    """This call owns the key and must complete or abandon it."""

    project_id: int
    idempotency_key: str
    payload_hash: str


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


def _owned(
    project_id: int, idempotency_key: str, payload_hash: str
) -> tuple[ColumnElement[bool], ...]:
    # A takeover rewrites payload_hash, so the digest fences a claim against the call whose
    # key it took over.
    return (
        WriteReceipt.project_id == project_id,
        WriteReceipt.idempotency_key == idempotency_key,
        WriteReceipt.payload_hash == payload_hash,
    )


def _claim(project_id: int, idempotency_key: str, payload_hash: str) -> ReceiptClaim:
    return ReceiptClaim(
        project_id=project_id, idempotency_key=idempotency_key, payload_hash=payload_hash
    )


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
        if await self._insert_pending(
            project_id=project_id,
            idempotency_key=idempotency_key,
            operation=operation,
            payload_hash=payload_hash,
            now=now,
        ):
            return _claim(project_id, idempotency_key, payload_hash)
        return await self._resolve_claim(
            project_id=project_id,
            idempotency_key=idempotency_key,
            operation=operation,
            payload_hash=payload_hash,
            now=now,
        )

    async def finish(
        self,
        *,
        claim: ReceiptClaim,
        response: Mapping[str, Any],
    ) -> None:
        """Record the outcome of a mutation that committed."""
        async with db.scoped_session(self.session_maker) as session:
            await session.execute(
                update(WriteReceipt)
                .where(*_owned(claim.project_id, claim.idempotency_key, claim.payload_hash))
                .values(status=RECEIPT_DONE, response=dict(response))
            )

    async def abandon(self, *, claim: ReceiptClaim) -> None:
        """Drop the claim of a mutation that raised or refused, so a corrected retry runs."""
        async with db.scoped_session(self.session_maker) as session:
            await session.execute(
                delete(WriteReceipt).where(
                    *_owned(claim.project_id, claim.idempotency_key, claim.payload_hash)
                )
            )

    async def _insert_pending(
        self,
        *,
        project_id: int,
        idempotency_key: str,
        operation: WriteReceiptOperation,
        payload_hash: str,
        now: datetime,
    ) -> bool:
        """Insert the pending claim; false when another call already holds the key."""
        receipt = WriteReceipt(
            project_id=project_id,
            idempotency_key=idempotency_key,
            operation=operation,
            payload_hash=payload_hash,
            status=RECEIPT_PENDING,
            response=None,
            created_at=now,
        )
        try:
            async with db.scoped_session(self.session_maker) as session:
                await self._purge_expired(session, now=now)
                session.add(receipt)
        # Trigger: the key's unique constraint rejected the claim.
        # Why: another call inserted it first, completed or still running.
        # Outcome: the caller reads that row and answers from it.
        except IntegrityError:
            return False
        return True

    async def _resolve_claim(
        self,
        *,
        project_id: int,
        idempotency_key: str,
        operation: WriteReceiptOperation,
        payload_hash: str,
        now: datetime,
    ) -> ReceiptBegun:
        """Read the row that refused the insert and say what the caller should do."""
        async with db.scoped_session(self.session_maker) as session:
            receipt = await self._load(
                session,
                project_id=project_id,
                idempotency_key=idempotency_key,
            )

        # Trigger: the claiming call gave its key up between our insert and this read.
        # Why: no row means no finished outcome to replay and no holder to wait for.
        # Outcome: report a call in flight; the caller's retry claims the key next time.
        if receipt is None:  # pragma: no cover - needs an abandon racing this insert
            return ReceiptInProgress()

        # Trigger: the same key, but the request behind it was different.
        # Why: the stored outcome answers another question, and applying this one would let
        # a client mistake two requests for one.
        # Outcome: refuse without changing anything.
        if receipt.operation != operation or receipt.payload_hash != payload_hash:
            return ReceiptKeyReused()

        if receipt.status == RECEIPT_DONE and receipt.response is not None:
            return ReceiptReplay(response=receipt.response)

        if await self._take_over(
            project_id=project_id,
            idempotency_key=idempotency_key,
            operation=operation,
            payload_hash=payload_hash,
            now=now,
        ):
            return _claim(project_id, idempotency_key, payload_hash)
        return ReceiptInProgress()

    async def _take_over(
        self,
        *,
        project_id: int,
        idempotency_key: str,
        operation: WriteReceiptOperation,
        payload_hash: str,
        now: datetime,
    ) -> bool:
        """Take a stale pending claim over; false when it is still live or just taken."""
        async with db.scoped_session(self.session_maker) as session:
            result = await session.execute(
                update(WriteReceipt)
                .where(
                    WriteReceipt.project_id == project_id,
                    WriteReceipt.idempotency_key == idempotency_key,
                    WriteReceipt.status == RECEIPT_PENDING,
                    WriteReceipt.created_at < now - TAKEOVER_AFTER,
                )
                .values(payload_hash=payload_hash, operation=operation, created_at=now)
            )
            # The rowcount decides: one row means this call now owns the key, zero means a
            # concurrent retry took it first or the original call is still running.
            return isinstance(result, CursorResult) and result.rowcount == 1

    @staticmethod
    async def _purge_expired(session: AsyncSession, *, now: datetime) -> None:
        expired = (
            select(WriteReceipt.id)
            .where(WriteReceipt.created_at < now - RETENTION)
            .limit(PURGE_LIMIT)
            .scalar_subquery()
        )
        await session.execute(delete(WriteReceipt).where(WriteReceipt.id.in_(expired)))

    @staticmethod
    async def _load(
        session: AsyncSession,
        *,
        project_id: int,
        idempotency_key: str,
    ) -> WriteReceipt | None:
        result = await session.execute(
            select(WriteReceipt).where(
                WriteReceipt.project_id == project_id,
                WriteReceipt.idempotency_key == idempotency_key,
            )
        )
        return result.scalar_one_or_none()
