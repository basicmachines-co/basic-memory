"""Receipts for note writes that carry an idempotency key.

A retried write whose response never arrived must not apply the change twice. The receipt
records the call under its key: ``pending`` while the mutation runs, ``done`` with the
outcome once the mutation commits. A retry that finds its own key ``done`` reads the stored
outcome back instead of writing again.
"""

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Integer, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from basic_memory.models.base import Base


class WriteReceipt(Base):
    """One idempotency key's claim on one note write."""

    __tablename__ = "write_receipt"
    # A key is scoped to its project: two projects may use the same key for their own writes.
    __table_args__ = (
        UniqueConstraint("project_id", "idempotency_key", name="uq_write_receipt_project_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[int] = mapped_column(
        ForeignKey("project.id", ondelete="CASCADE"), nullable=False
    )
    # The tools accept 1 to 200 characters, so the column holds exactly that.
    idempotency_key: Mapped[str] = mapped_column(String(200), nullable=False)
    # "write" or "edit": the same key reused for the other tool is a different request.
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    # SHA-256 of the canonical request, so a different payload under the same key is refused.
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # The acquisition's identity, minted per claim and rewritten by a takeover: a claim can
    # only complete or abandon the row while it still carries the token it was granted, so a
    # stale owner cannot touch the call that took the key over.
    claim_token: Mapped[str] = mapped_column(String(32), nullable=False)
    # "pending" while the mutation runs, "done" once it committed.
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    # The fields needed to rebuild the tool result (kind, external_id, db_checksum), never
    # note content: a receipt replays a result, it does not copy the note.
    response: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
