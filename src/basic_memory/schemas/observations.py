"""Read current facts by recorded time and independently by authored validity."""

from datetime import UTC, datetime, timedelta
import re
from typing import ClassVar, Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from basic_memory.schemas.search import TemporalResultMetadata
from basic_memory.temporal import TemporalFilter, parse_temporal_filter


type ObservationMode = Literal["literal", "semantic", "hybrid"]


class ObservationQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_rank_offset: ClassVar[int] = 10_000
    identifier: str | None = None
    path: str | None = None
    categories: list[str] | None = Field(None, min_length=1, max_length=100)
    tags: list[str] | None = Field(None, min_length=1, max_length=50)
    query: str | None = Field(None, min_length=1, max_length=4000)
    # Older timeline servers reject unknown fields. Keep default requests wire-compatible.
    mode: ObservationMode = Field(default="literal", exclude_if=lambda mode: mode == "literal")
    since: datetime | None = None
    until: datetime | None = None
    valid_at: str | None = None
    valid_overlaps: str | None = None
    time_kind: str | None = None
    limit: int = Field(50, ge=1, le=200)
    cursor: str | None = Field(None, max_length=80)

    @field_validator("since", "until", mode="before")
    @classmethod
    def relative_time(cls, value: object) -> object:
        if isinstance(value, str) and (match := re.fullmatch(r"(\d{1,5})([hdw])", value)):
            hours = {"h": 1, "d": 24, "w": 168}[match[2]] * int(match[1])
            try:
                return datetime.now(UTC) - timedelta(hours=hours)
            except OverflowError as error:
                raise ValueError("Recorded time outside supported range") from error
        return value

    @field_validator("since", "until")
    @classmethod
    def utc_time(cls, value: datetime | None) -> datetime | None:
        if value is None:
            return None
        return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)

    @property
    def boundary(self) -> tuple[datetime, int] | None:
        if self.cursor is None:
            return None
        try:
            stamp, number = self.cursor.split("|")
            when = datetime.fromisoformat(stamp)
            key = int(number)
            if not when.tzinfo or not 0 < key < 2**63:
                raise ValueError
            return when.astimezone(UTC), key
        except (ValueError, OverflowError) as error:
            raise ValueError("Invalid observation cursor") from error

    @property
    def rank_offset(self) -> int:
        if self.cursor is None:
            return 0
        mode, _, position = self.cursor.partition("|")
        if mode != self.mode or not position.isdecimal():
            raise ValueError("Invalid ranked observation cursor")
        # The vector candidate window grows with depth. Refuse excessive offsets explicitly.
        offset = int(position)
        if offset == 0:
            raise ValueError("Invalid ranked observation cursor")
        if offset > self.max_rank_offset:
            raise ValueError("Narrow the observation filters to page beyond 10,000 ranked hits")
        return offset

    @property
    def temporal(self) -> TemporalFilter | None:
        return parse_temporal_filter(
            valid_at=self.valid_at, valid_overlaps=self.valid_overlaps, time_kind=self.time_kind
        )

    @model_validator(mode="after")
    def validate_filters(self) -> "ObservationQuery":
        if self.since and self.until and self.since >= self.until:
            raise ValueError("since must precede until")
        if self.identifier is not None and self.path is not None:
            raise ValueError("Specify either identifier or path")
        _ = self.temporal
        if self.mode == "literal":
            _ = self.boundary
        else:
            if not self.query or not self.query.strip():
                raise ValueError("Ranked observation search requires a non-empty query")
            _ = self.rank_offset
        return self


class TimelineObservation(BaseModel):
    entity_external_id: str
    title: str
    file_path: str
    permalink: str
    category: str
    content: str
    context: str | None
    tags: list[str]
    created_at: datetime
    inferred: bool
    score: float | None = Field(default=None, exclude_if=lambda value: value is None)
    temporal: list[TemporalResultMetadata]


class ObservationPage(BaseModel):
    observations: list[TimelineObservation]
    next_cursor: str | None
    truncated: bool = Field(default=False, exclude_if=lambda value: not value)
    semantic_index_current_as_of: datetime | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
