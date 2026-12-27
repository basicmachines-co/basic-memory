"""Summarize complete, paired MIRACL benchmark logs without query text."""

import argparse
import csv
import json
import sys
from math import ceil
from pathlib import Path
from statistics import mean, median
from typing import Any

NAMES = ("current", "metadata", "narrow", "hnsw1000", "hnsw200")


def summarize(log: Path, rounds: int, expected: int) -> list[dict[str, Any]]:
    lines = log.read_text().splitlines()
    rows = [json.loads(line[6:]) for line in lines if line.startswith("BATCH ")]
    verified = [line for line in lines if line.startswith("MATCH ")]
    if len(verified) * len(NAMES) != len(rows) or rounds < 1:
        raise ValueError("Missing paired result checks")
    reference = {v["key"]: v for b in rows if b["mode"] == 0 and b["rep"] == 0 for v in b["cases"]}
    assert len(reference) == expected
    out = []
    for mode, name in enumerate(NAMES):
        batches = [b for b in rows if b["mode"] == mode]
        samples = [v for b in batches if b["rep"] == 0 for v in b["cases"]]
        assert len(samples) == len({s["key"] for s in samples}) == expected
        assert {v["key"] for v in samples} == reference.keys()
        timed = [b for b in batches if b["rep"] > 0]
        for rep in range(1, rounds + 1):
            keys = [v["key"] for b in timed if b["rep"] == rep for v in b["cases"]]
            assert len(keys) == expected and set(keys) == reference.keys()
        ms = sorted(v["ms"] for b in timed for v in b["cases"])
        assert len(ms) == rounds * expected
        assert all(len(s["vectors"]) == 100 for s in samples)
        overhead = {
            k: sum(b["server"][k] for b in timed) / len(ms)
            for k in ("db_ms", "hits", "reads", "temp_writes", "calls")
        }
        out.append(
            dict(
                mode=name,
                queries=len(ms),
                p50=median(ms),
                p95=ms[ceil(len(ms) * 0.95) - 1],
                qps=len(ms) / sum(b["wall"] for b in timed),
                **overhead,
                payload=mean(v["bytes"] for v in samples),
                recall=mean(v["recall"] for v in samples),
                mrr=mean(v["mrr"] for v in samples),
                ndcg=mean(v["ndcg"] for v in samples),
                overlap=mean(
                    len(set(v["vectors"]) & set(reference[v["key"]]["vectors"])) / 100
                    for v in samples
                ),
                changed=sum(v["ids"] != reference[v["key"]]["ids"] for v in samples),
                lost=sum(v["recall"] < reference[v["key"]]["recall"] for v in samples),
                gained=sum(v["recall"] > reference[v["key"]]["recall"] for v in samples),
            )
        )
    return out


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("log", type=Path)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--expected", type=int, default=40)
    args = parser.parse_args()
    summary = summarize(args.log, args.rounds, args.expected)
    writer = csv.DictWriter(sys.stdout, fieldnames=list(summary[0]), lineterminator="\n")
    writer.writeheader()
    for row in summary:
        writer.writerow({k: round(v, 5) if isinstance(v, float) else v for k, v in row.items()})
