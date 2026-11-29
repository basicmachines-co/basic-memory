"""Temporary CI diagnostic: time the SessionStart brief search in fresh processes.

Runs the search cold in a fresh home, idle and then under pytest-xdist load, both
directly (_search_notes) and through _query (the hook's 10 s budget).
"""

import os
import subprocess
import sys
import tempfile
import time

PROBE = """
import asyncio, sys, time, traceback
t0 = time.perf_counter()
from basic_memory.cli.commands import hook
from basic_memory.config import ConfigManager
t1 = time.perf_counter()
mode = sys.argv[1]
project = ConfigManager().config.default_project
try:
    if mode == 'direct':
        r = asyncio.run(hook._search_notes(project=project, note_types=['decision']))
    else:
        r = asyncio.run(hook._query(None, note_types=['decision']))
    outcome = 'ok' if isinstance(r, dict) else f'returned {r!r}'
except BaseException as exc:
    outcome = 'raised ' + ''.join(traceback.format_exception(exc))
t2 = time.perf_counter()
print(f'mode={mode} import_hook={t1 - t0:.2f}s search={t2 - t1:.2f}s outcome={outcome}')
"""


def run_probes(label: str, rounds: int) -> None:
    for mode in ("query", "direct"):
        for i in range(rounds):
            with tempfile.TemporaryDirectory() as home:
                env = {**os.environ, "HOME": home, "USERPROFILE": home}
                env.pop("BASIC_MEMORY_HOME", None)
                env.pop("BASIC_MEMORY_CONFIG_DIR", None)
                start = time.perf_counter()
                proc = subprocess.run(
                    [sys.executable, "-c", PROBE, mode],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=600,
                )
                wall = time.perf_counter() - start
                print(
                    f"[{label} #{i + 1}] wall={wall:.2f}s rc={proc.returncode} "
                    f"{proc.stdout.strip()} {proc.stderr.strip()[-2000:] if proc.returncode else ''}",
                    flush=True,
                )


run_probes("idle", 3)
load = subprocess.Popen(
    [sys.executable, "-m", "pytest", "tests/mcp", "tests/services", "-n", "auto", "-q",
     "--no-cov", "-p", "no:cacheprovider"],
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
time.sleep(20)
run_probes("under xdist load", 4)
load.kill()
load.wait()
