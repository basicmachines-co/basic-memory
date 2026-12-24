"""A search cutoff resolves to an instant, whatever the host's UTC offset (#2425)."""

from datetime import datetime, timedelta, timezone

import pytest

from basic_memory.schemas.base import parse_after_date


@pytest.mark.parametrize(
    ("value", "age"),
    [
        ("today", timedelta(days=1)),
        ("Today", timedelta(days=1)),
        ("1 hour ago", timedelta(hours=1)),
        ("last 7 days", timedelta(days=7)),
    ],
)
def test_phrase_resolves_to_an_aware_cutoff(value: str, age: timedelta) -> None:
    cutoff = parse_after_date(value)

    assert cutoff is not None
    assert abs(cutoff - (datetime.now() - age).astimezone()) < timedelta(minutes=1)


@pytest.mark.parametrize("value", ["2026-03-04", "2026-03-04T05:06:07"])
def test_date_without_an_offset_is_local_time(value: str) -> None:
    assert parse_after_date(value) == datetime.fromisoformat(value).astimezone()


def test_explicit_offset_is_kept() -> None:
    expected = datetime(2026, 3, 3, 20, 6, 7, tzinfo=timezone.utc)

    assert parse_after_date("2026-03-04T05:06:07+09:00") == expected


def test_date_before_1970_is_utc() -> None:
    """Naive astimezone() raises on Windows, and some local offsets then had seconds."""
    cutoff = parse_after_date("1900-01-01")

    assert cutoff is not None
    assert cutoff.tzinfo is timezone.utc


def test_text_that_does_not_parse_returns_none() -> None:
    assert parse_after_date("not-a-date") is None
