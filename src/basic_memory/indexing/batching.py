"""Deterministic helpers for planning bounded indexing batches."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from basic_memory.indexing.models import IndexBatch, IndexFileMetadata


def plan_index_batch_ranges(
    sizes: Sequence[int | None],
    *,
    max_files: int,
    max_bytes: int | None = None,
) -> tuple[range, ...]:
    """Group consecutive positions into batches bounded by file count and total bytes.

    Positions keep the caller's order: nothing is sorted here. ``max_bytes=None``
    leaves only the count bound. A position with an unknown size costs no bytes, so
    it never splits a batch on its own and is never dropped; the count bound still
    applies to it. One file larger than ``max_bytes`` gets a batch of its own that
    may exceed the budget.
    """
    if max_files <= 0:
        raise ValueError("max_files must be greater than zero")
    if max_bytes is not None and max_bytes <= 0:
        raise ValueError("max_bytes must be greater than zero")

    batches: list[range] = []
    start = 0
    held_bytes = 0
    for position, size in enumerate(sizes):
        file_bytes = max(size, 0) if size is not None else 0
        # Trigger: the active batch already holds max_files entries, or this file
        #   would push its total bytes past the budget.
        # Why: the batch reader keeps every loaded file alive until the batch is
        #   indexed, so retention is the batch's total bytes, not its file count (#382).
        # Outcome: close the batch here and start the next one at this file, so an
        #   oversized file ends up alone and is never merged into a neighbour.
        if position > start and (
            position - start >= max_files
            or (max_bytes is not None and held_bytes + file_bytes > max_bytes)
        ):
            batches.append(range(start, position))
            start = position
            held_bytes = 0
        held_bytes += file_bytes
    if start < len(sizes):
        batches.append(range(start, len(sizes)))
    return tuple(batches)


def build_index_batches(
    paths: Sequence[str],
    metadata_by_path: Mapping[str, IndexFileMetadata],
    *,
    max_files: int,
    max_bytes: int,
) -> list[IndexBatch]:
    """Build deterministic batches bounded by file count and total bytes."""
    ordered_paths = sorted(paths)
    ordered_sizes: list[int] = []
    for path in ordered_paths:
        metadata = metadata_by_path.get(path)
        if metadata is None:
            raise KeyError(f"Missing metadata for path: {path}")
        ordered_sizes.append(max(metadata.size, 0))

    return [
        IndexBatch(
            paths=[ordered_paths[position] for position in batch_range],
            total_bytes=sum(ordered_sizes[position] for position in batch_range),
        )
        for batch_range in plan_index_batch_ranges(
            ordered_sizes,
            max_files=max_files,
            max_bytes=max_bytes,
        )
    ]
