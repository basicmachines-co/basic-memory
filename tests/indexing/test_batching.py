"""Tests for deterministic indexing batch planning."""

import pytest

from basic_memory.indexing.models import IndexFileMetadata
from basic_memory.indexing.batching import build_index_batches, plan_index_batch_ranges


def test_build_index_batches_respects_max_files() -> None:
    metadata = {
        f"note-{index}.md": IndexFileMetadata(path=f"note-{index}.md", size=10)
        for index in range(5)
    }

    batches = build_index_batches(
        list(metadata),
        metadata,
        max_files=2,
        max_bytes=10_000,
    )

    assert [batch.paths for batch in batches] == [
        ["note-0.md", "note-1.md"],
        ["note-2.md", "note-3.md"],
        ["note-4.md"],
    ]


def test_build_index_batches_respects_max_bytes() -> None:
    metadata = {
        "a.md": IndexFileMetadata(path="a.md", size=30),
        "b.md": IndexFileMetadata(path="b.md", size=40),
        "c.md": IndexFileMetadata(path="c.md", size=50),
    }

    batches = build_index_batches(
        ["c.md", "a.md", "b.md"],
        metadata,
        max_files=10,
        max_bytes=70,
    )

    assert [(batch.paths, batch.total_bytes) for batch in batches] == [
        (["a.md", "b.md"], 70),
        (["c.md"], 50),
    ]


def test_build_index_batches_puts_giant_file_in_single_file_batch() -> None:
    metadata = {
        "alpha.md": IndexFileMetadata(path="alpha.md", size=10),
        "giant.md": IndexFileMetadata(path="giant.md", size=500),
        "omega.md": IndexFileMetadata(path="omega.md", size=10),
    }

    batches = build_index_batches(
        list(metadata),
        metadata,
        max_files=10,
        max_bytes=100,
    )

    assert [(batch.paths, batch.total_bytes) for batch in batches] == [
        (["alpha.md"], 10),
        (["giant.md"], 500),
        (["omega.md"], 10),
    ]


def test_build_index_batches_is_deterministic() -> None:
    metadata = {
        "notes/b.md": IndexFileMetadata(path="notes/b.md", size=10),
        "notes/a.md": IndexFileMetadata(path="notes/a.md", size=10),
        "notes/c.md": IndexFileMetadata(path="notes/c.md", size=10),
    }

    batches = build_index_batches(
        ["notes/c.md", "notes/a.md", "notes/b.md"],
        metadata,
        max_files=2,
        max_bytes=1_000,
    )

    assert [batch.paths for batch in batches] == [
        ["notes/a.md", "notes/b.md"],
        ["notes/c.md"],
    ]


def test_plan_index_batch_ranges_keeps_caller_order() -> None:
    sizes = [50, 10, 40, 20]

    ranges = plan_index_batch_ranges(sizes, max_files=10, max_bytes=70)

    # Nothing is sorted: the caller's 50, 10, 40, 20 order decides the groups
    # (sorting first would give [10, 20, 40] then [50]).
    assert ranges == (range(0, 2), range(2, 4))


def test_plan_index_batch_ranges_count_bound_without_byte_budget() -> None:
    ranges = plan_index_batch_ranges([10, 10, 10, 10, 10], max_files=2)

    assert ranges == (range(0, 2), range(2, 4), range(4, 5))


def test_plan_index_batch_ranges_byte_bound() -> None:
    ranges = plan_index_batch_ranges([10, 10, 10], max_files=10, max_bytes=25)

    assert ranges == (range(0, 2), range(2, 3))


def test_plan_index_batch_ranges_exact_byte_boundary_stays_together() -> None:
    ranges = plan_index_batch_ranges([10, 15, 1], max_files=10, max_bytes=25)

    assert ranges == (range(0, 2), range(2, 3))


def test_plan_index_batch_ranges_puts_oversized_file_alone() -> None:
    ranges = plan_index_batch_ranges([10, 100, 10], max_files=10, max_bytes=25)

    assert ranges == (range(0, 1), range(1, 2), range(2, 3))


def test_plan_index_batch_ranges_keeps_unknown_sizes_and_never_drops_them() -> None:
    ranges = plan_index_batch_ranges([None, None, None], max_files=10, max_bytes=1)

    assert ranges == (range(0, 3),)


def test_plan_index_batch_ranges_count_bound_still_applies_to_unknown_sizes() -> None:
    ranges = plan_index_batch_ranges([None, None, None], max_files=2)

    assert ranges == (range(0, 2), range(2, 3))


def test_plan_index_batch_ranges_of_nothing_is_empty() -> None:
    assert plan_index_batch_ranges([], max_files=10, max_bytes=25) == ()


def test_plan_index_batch_ranges_rejects_non_positive_limits() -> None:
    with pytest.raises(ValueError, match="max_files must be greater than zero"):
        plan_index_batch_ranges([10], max_files=0)
    with pytest.raises(ValueError, match="max_bytes must be greater than zero"):
        plan_index_batch_ranges([10], max_files=1, max_bytes=0)
    with pytest.raises(ValueError, match="max_bytes must be greater than zero"):
        plan_index_batch_ranges([10], max_files=1, max_bytes=-1)
