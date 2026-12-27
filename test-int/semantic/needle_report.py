"""Summarize paired prompts from run_needle.sh. Refuse truncated runs."""

import json
import sys
from collections import defaultdict
from math import ceil
from pathlib import Path
from statistics import mean, median

from pydantic import BaseModel


class Result(BaseModel):
    id: str
    policy: str
    rerank: bool
    rank: int
    ms: float
    fts_ms: float
    relaxed: bool
    candidates: int


def report(directory: Path, db: str) -> None:
    groups: dict[tuple[bool, str], dict[str, Result]] = defaultdict(dict)
    for mode in ("main", "coverage"):
        log = (directory / f"{db}-{mode}").read_text()
        if "passed" not in log:
            raise ValueError(f"Incomplete {db}-{mode}")
        for line in log.splitlines():
            if "NEEDLE {" in line:
                result = Result.model_validate_json(line.partition("NEEDLE ")[2])
                group = groups[result.rerank, result.policy]
                assert result.id not in group
                group[result.id] = result
    for rerank in (False, True):
        baseline = groups[rerank, "main"]
        if rerank and not baseline:
            continue
        for policy in ("main", "rare", "guarded", "coverage"):
            by_id = groups[rerank, policy]
            assert by_id and by_id.keys() == baseline.keys()
            rows = list(by_id.values())
            times = sorted(r.ms for r in rows)
            print(
                json.dumps(
                    dict(
                        db=db,
                        policy=policy,
                        rerank=rerank,
                        n=len(rows),
                        retries=sum(r.relaxed for r in rows),
                        hit1=sum(r.rank == 1 for r in rows),
                        hit10=sum(r.rank > 0 for r in rows),
                        mrr10=round(mean(1 / r.rank if r.rank else 0 for r in rows), 4),
                        gained=sum(r.rank > 0 and not baseline[r.id].rank for r in rows),
                        lost=sum(not r.rank and baseline[r.id].rank > 0 for r in rows),
                        candidates=median(r.candidates for r in rows),
                        fts50=round(median(r.fts_ms for r in rows), 2),
                        p50=round(median(times), 2),
                        p95=round(times[ceil(len(times) * 0.95) - 1], 2),
                    )
                )
            )


if __name__ == "__main__":
    for backend in ("sqlite", "postgres"):
        report(Path(sys.argv[1]), backend)
