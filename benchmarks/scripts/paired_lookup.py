"""Alternate searches between two copies of a completed bm-local LoCoMo home."""

import argparse
import json
import os
import random
import shutil
import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

from basic_memory_benchmarks.bm_runtime import WarmMcpClient
from basic_memory_benchmarks.providers.bm_local import BasicMemoryLocalProvider
from basic_memory_benchmarks.runner import load_queries


def replay(home: Path, project: str, count: int) -> None:
    root = Path.cwd().parent
    homes = Path("benchmarks/.bm-homes").resolve()
    if home.resolve().parent != homes or not project.startswith("bm-bench-"):
        raise ValueError("Expected a completed benchmark home and project")
    queries = load_queries(Path("benchmarks/generated/locomo/queries.json"))
    if not 1 <= count <= len(queries):
        raise ValueError(count)
    random.Random(2429).shuffle(queries)
    clients = []
    times: list[list[float]] = [[], []]
    with ExitStack() as stack:
        for indexed in (False, True):
            directory = Path(stack.enter_context(TemporaryDirectory(dir=homes)))
            shutil.copyfile(home / "config.json", directory / "config.json")
            with (
                closing(
                    sqlite3.connect(f"{(home / 'memory.db').resolve().as_uri()}?mode=ro", uri=True)
                ) as src,
                closing(sqlite3.connect(directory / "memory.db")) as dest,
            ):
                src.backup(dest)
                assert dest.execute(
                    "SELECT count(*) FROM project WHERE name=?", (project,)
                ).fetchone() == (1,)
            env = dict(
                os.environ,
                BASIC_MEMORY_CONFIG_DIR=str(directory),
                BASIC_MEMORY_HOME=str(directory / "default-home"),
                BASIC_MEMORY_FORCE_LOCAL="true",
            )
            args = (
                [str(root / "test-int/semantic/lookup_mcp.py")]
                if indexed
                else [str(root / ".venv/bin/basic-memory")]
            )
            client = WarmMcpClient(
                command=str(root / ".venv/bin/python"), args=[*args, "mcp"], env=env
            )
            client.start()
            stack.callback(client.stop)
            clients.append(client)
        for i, case in enumerate([queries[0], *queries[:count]], -1):
            payloads = []
            for mode in (i % 2, 1 - i % 2):
                start = perf_counter()
                response = clients[mode].call_tool(
                    "bm_search",
                    dict(
                        project=project,
                        query=case.query,
                        page=1,
                        page_size=10,
                        mode="hybrid",
                        output_format="json",
                    ),
                )
                rows = BasicMemoryLocalProvider._payload_from_call_tool_result(response)["results"]
                hits = [BasicMemoryLocalProvider._row_to_hit(row) for row in rows]
                if i >= 0:
                    times[mode].append(1000 * (perf_counter() - start))
                payloads.append(hits)
            assert payloads[0] == payloads[1], case.id
    print(
        json.dumps(
            dict(
                count=count,
                median_ms=[median(t) for t in times],
                p95_ms=[sorted(t)[(95 * count - 1) // 100] for t in times],
                paired_delta_ms=median(b - a for a, b in zip(*times, strict=True)),
            )
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("home", type=Path)
    parser.add_argument("project")
    parser.add_argument("--count", type=int, default=200)
    args = parser.parse_args()
    replay(args.home, args.project, args.count)
