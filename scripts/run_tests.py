"""Run complete justfile test suites in optional timing-balanced file shards."""

import argparse
from pathlib import Path
import subprocess
import sys


def split_files(files: list[Path], groups: int) -> list[list[Path]]:
    """Greedily balance whole files by size, preserving disjoint, exhaustive ownership."""
    if groups < 1:
        raise ValueError("groups must be positive")

    # File size is a rough proxy for test work, but it is always current. Recorded
    # durations went stale as tests changed and needed a manual refresh to stay useful.
    weights = {path: path.stat().st_size for path in files}
    shards: list[list[Path]] = [[] for _ in range(groups)]
    totals = [0] * groups
    for path in sorted(files, key=lambda path: (-weights[path], path.as_posix())):
        group = min(range(groups), key=lambda index: (totals[index], len(shards[index]), index))
        shards[group].append(path)
        totals[group] += weights[path]
    return [sorted(shard) for shard in shards]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--splits", "--groups", dest="groups", type=int, default=1)
    parser.add_argument("--group", type=int, default=1, help="One-based shard number")
    parser.add_argument("--list-files", action="store_true")
    parser.add_argument("--file-list", type=Path, help="Save the assigned files for CI diagnostics")
    parser.add_argument(
        "--exclude",
        type=Path,
        action="append",
        default=[],
        help="Leave out test files under this directory (repeatable)",
    )
    args, pytest_args = parser.parse_known_args()
    if "--" in pytest_args:
        pytest_args.remove("--")
    if not 1 <= args.group <= args.groups:
        parser.error("group must be between 1 and groups")
    files = sorted(
        path
        for path in args.root.rglob("test_*.py")
        if not any(path.is_relative_to(excluded) for excluded in args.exclude)
    )
    if not files:
        parser.error(f"no test files found under {args.root}")
    selected = split_files(files, args.groups)[args.group - 1]
    file_list = "".join(f"{path.as_posix()}\n" for path in selected)
    if args.file_list:
        args.file_list.write_text(file_list)
    if args.list_files:
        print(file_list, end="")
        return 0
    # An empty partition is valid; never invoke pytest with no paths, which
    # would accidentally discover and run the entire suite.
    if not selected:
        print(f"Shard {args.group}/{args.groups} has no test files")
        return 0

    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            *pytest_args,
            *map(str, selected),
        ],
        check=False,
    )
    return result.returncode if result.returncode >= 0 else 128 - result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
