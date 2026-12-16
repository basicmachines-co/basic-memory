"""Pydantic schemas for Basic Memory Cloud API responses.

These schemas mirror the API response models from basic-memory-cloud
for type-safe parsing of API responses in CLI commands.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field


class BucketSnapshotFileInfo(BaseModel):
    """File info from snapshot browse response."""

    key: str
    size: int
    last_modified: datetime
    etag: str | None = None


class BucketSnapshotBrowseResponse(BaseModel):
    """Response from browsing snapshot contents."""

    files: list[BucketSnapshotFileInfo]
    prefix: str
    snapshot_version: str


class BucketSnapshotResponse(BaseModel):
    """Response model for bucket snapshot data."""

    id: UUID
    bucket_name: str
    snapshot_version: str
    name: str
    description: str | None
    auto: bool
    created_at: datetime
    created_by: UUID | None = None


class BucketSnapshotListResponse(BaseModel):
    """Response from listing bucket snapshots."""

    snapshots: list[BucketSnapshotResponse]
    total: int


class BucketSnapshotRestoreResponse(BaseModel):
    """Response from restore operation."""

    restored: list[str]
    snapshot_version: str
    snapshot_id: UUID


class UsageComponent(BaseModel):
    """Credits one metered component spent in the billing period."""

    component: str
    credits: Decimal


class UsagePlanResponse(BaseModel):
    """A workspace on a usage plan, with this period's credits already counted.

    Credits are the unit the Cloud meters in; they are not dollars and not a
    prepaid wallet balance. ``overage_credits`` is reported separately from
    ``credits_used`` and is never summed back into it here.
    """

    kind: Literal["usage_plan"]
    account_kind: str
    plan: str | None = None
    period_start: datetime
    period_end: datetime
    included_credits: int
    credits_used: Decimal
    overage_credits: Decimal
    counted_through: date | None = None
    computed_at: datetime
    components: list[UsageComponent]


class UsagePendingResponse(BaseModel):
    """A workspace on a usage plan whose period has not been counted yet."""

    kind: Literal["usage_pending"]
    account_kind: str
    plan: str | None = None
    period_start: datetime
    period_end: datetime
    included_credits: int


class NotOnUsagePlanResponse(BaseModel):
    """A workspace the Cloud meters some other way, so it has no usage numbers."""

    kind: Literal["not_on_usage_plan"]
    reason: str


# The Cloud discriminates this response by ``kind``; an unknown value means the
# Cloud is newer than this bm, so parsing fails rather than guessing at fields.
type BillingUsageResponse = Annotated[
    UsagePlanResponse | UsagePendingResponse | NotOnUsagePlanResponse,
    Field(discriminator="kind"),
]
