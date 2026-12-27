"""Compare hybrid results and candidate sets against an exhaustive local vector scan."""

import argparse
import csv
import json
import sys
from pathlib import Path
from statistics import mean
from typing import Any

import numpy as np

from semantic.miracl_passages import LANGUAGES, StaticEncoder
from semantic.miracl_run import topics
from semantic.miracl_summary import NAMES


def exact(root: Path, count: int) -> dict[str, tuple[set[int], int, float]]:
    import pyarrow.parquet as pq

    model = StaticEncoder(root)
    keys = []
    parts = []
    for lang in LANGUAGES:
        table = pq.read_table(root / f"{lang}.parquet", columns=["key", "vector"])
        keys.extend(table["key"].to_pylist())
        # The loader writes 1-based IDs in file order. Each vector has a four-byte
        # pgvector header followed by big-endian floats.
        raw = b"".join(v[4:] for v in table["vector"].to_pylist())
        parts.append(np.frombuffer(raw, dtype=">f4").reshape(-1, model.dimensions))
    vectors = np.concatenate(parts)
    positions = {key: i for i, key in enumerate(keys)}
    assert len(keys) == len(positions) == len(vectors)
    result = {}
    for t in topics(root, count):
        scores = vectors @ model.encode(t.question)
        best = max(float(scores[positions[k]]) for k in t.positives)
        order = np.argsort(-scores, kind="stable")[:100] + 1
        rank = 1 + int(np.count_nonzero(scores > best))
        result[t.key] = (set(order.tolist()), rank, best)
    return result


def compare(root: Path, logs: list[Path], count: int) -> list[dict[str, Any]]:
    truth = exact(root, count)
    output = []
    for path in logs:
        batches = [
            json.loads(line[6:])
            for line in path.read_text().splitlines()
            if line.startswith("BATCH ")
        ]
        thresholds = {row.get("threshold", 0.55) for row in batches}
        assert len(thresholds) == 1
        threshold = thresholds.pop()
        samples = [
            {
                v["key"]: v
                for b in batches
                if b["mode"] == mode and b["rep"] == 0
                for v in b["cases"]
            }
            for mode in range(len(NAMES))
        ]
        assert all(group.keys() == truth.keys() for group in samples)
        baseline = samples[0]
        for lang in (*LANGUAGES, "all"):
            ids = [k for k in truth if lang == "all" or k.startswith(lang + "-")]
            for name, group in zip(NAMES, samples, strict=True):
                output.append(
                    dict(
                        threshold=threshold,
                        lang=lang,
                        mode=name,
                        questions=len(ids),
                        exact_top10=sum(truth[k][1] <= 10 for k in ids),
                        above_floor=sum(truth[k][2] >= threshold for k in ids),
                        vector_overlap=mean(
                            len(truth[k][0] & set(group[k]["vectors"])) / 100 for k in ids
                        ),
                        hybrid_changed=sum(group[k]["ids"] != baseline[k]["ids"] for k in ids),
                        empty=sum(not group[k]["hits"] for k in ids),
                        recall=mean(group[k]["recall"] for k in ids),
                        mrr=mean(group[k]["mrr"] for k in ids),
                        ndcg=mean(group[k]["ndcg"] for k in ids),
                        bytes=sum(group[k]["bytes"] for k in ids),
                    )
                )
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("logs", type=Path, nargs="+")
    parser.add_argument("--topics", type=int, default=8)
    args = parser.parse_args()
    rows = compare(args.root, args.logs, args.topics)
    writer = csv.DictWriter(sys.stdout, fieldnames=list(rows[0]), lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({k: round(v, 5) if isinstance(v, float) else v for k, v in row.items()})
