"""Read current facts by recorded time and independently by authored validity."""

from datetime import UTC, datetime, timedelta
import re
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from basic_memory.schemas.search import TemporalResultMetadata
from basic_memory.temporal import TemporalFilter, parse_temporal_filter


class ObservationQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    identifier: str | None = None
    path: str | None = None
    categories: list[str] | None = Field(None, min_length=1, max_length=100)
    tags: list[str] | None = Field(None, min_length=1, max_length=50)
    query: str | None = Field(None, min_length=1, max_length=4000)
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
        _ = self.boundary, self.temporal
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
    temporal: list[TemporalResultMetadata]


class ObservationPage(BaseModel):
    observations: list[TimelineObservation]
    next_cursor: str | None
