"""Convert two completed test_search_cost.py logs into a per-case CSV."""

import csv
import sys
from math import ceil
from pathlib import Path
from statistics import median
from typing import Literal

from pydantic import BaseModel


class Measurement(BaseModel):
    db: Literal["sqlite", "postgres"]
    name: str
    size: int
    offset: int
    rank: int
    hits: int
    candidates: int
    rows: int
    calls: int
    payload: tuple[int, int]
    ms: list[list[float]]
    cpu: list[list[float]]
    buffers: tuple[int, int]


def read_results(log: Path) -> list[Measurement]:
    content = log.read_text()
    if "2 passed" not in content:
        raise ValueError(f"Expected a completed cost suite in {log}")
    return [
        Measurement.model_validate_json(line.partition("COST ")[2])
        for line in content.splitlines()
        if "COST {" in line
    ]


def report(sqlite: Path, postgres: Path) -> None:
    local, server = read_results(sqlite), read_results(postgres)
    cases = [(r.name, r.size, r.offset) for r in local]
    assert cases and len(cases) == len(set(cases))
    assert cases == [(r.name, r.size, r.offset) for r in server]
    output = csv.writer(sys.stdout, lineterminator="\n")
    output.writerow(
        [
            "db",
            "case",
            "scale_rows",
            "offset",
            "rank",
            "hits",
            "candidate_rows",
            "sql_rows",
            "selects",
            "variant",
            "result_bytes_est",
            "pg_projection_buffers",
            "trials",
            "median_ms",
            "p95_ms",
            "median_process_cpu_ms",
        ]
    )
    for case in [*local, *server]:
        modes = (
            ["current", "defer", "lookup", "both"] if case.db == "sqlite" else ["current", "defer"]
        )
        for name, times, cpu in zip(modes, case.ms, case.cpu, strict=True):
            deferred = int(name in ("defer", "both"))
            output.writerow(
                [
                    case.db,
                    case.name,
                    case.size or "",
                    case.offset,
                    case.rank if not case.size else "",
                    case.hits,
                    case.candidates,
                    case.rows,
                    case.calls,
                    name,
                    case.payload[deferred],
                    case.buffers[deferred] if case.db == "postgres" else "",
                    len(times),
                    round(median(times), 3),
                    sorted(times)[ceil(0.95 * len(times)) - 1],
                    round(median(cpu), 3),
                ]
            )


if __name__ == "__main__":
    report(Path(sys.argv[1]), Path(sys.argv[2]))
