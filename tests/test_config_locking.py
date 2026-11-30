"""Regression tests for inter-process config file locking (#2181)."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

from filelock import FileLock, Timeout

from basic_memory import config as config_module
from basic_memory.cli.auto_update import _save_last_checked_timestamp
from basic_memory.config import (
    BasicMemoryConfig,
    ConfigManager,
    _config_lock_path,
    save_basic_memory_config,
)


def test_save_basic_memory_config_serializes_concurrent_processes(tmp_path: Path):
    """Concurrent subprocess writers preserve all updates without os.replace races."""
    config_dir = tmp_path / ".basic-memory"
    config_file = config_dir / "config.json"
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["BASIC_MEMORY_CONFIG_DIR"] = str(config_dir)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

    script = """
import sys
from datetime import datetime, timezone
from pathlib import Path
from basic_memory.config import ConfigManager, ProjectEntry
from basic_memory.cli.auto_update import _save_last_checked_timestamp

mode, idx = sys.argv[1], int(sys.argv[2])
mgr = ConfigManager()
if mode == "project":
    for j in range(5):
        name = f"proj-{idx}-{j}"
        def add(cfg, n=name):
            cfg.projects[n] = ProjectEntry(path=f"/tmp/{n}")
        err = mgr.update_config(add)
        assert err is None, err
else:
    for j in range(5):
        _save_last_checked_timestamp(mgr, datetime(2026, 11, 30, 1, idx, j, tzinfo=timezone.utc))
"""

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, "project" if i % 2 == 0 else "stamp", str(i)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]

    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"worker failed: stdout={stdout} stderr={stderr}"

    data = json.loads(config_file.read_text(encoding="utf-8"))
    for i in (0, 2):
        for j in range(5):
            assert f"proj-{i}-{j}" in data["projects"]
    assert data.get("auto_update_last_checked_at") is not None


def test_save_basic_memory_config_returns_timeout_when_lock_held(tmp_path: Path):
    """Lock contention returns the Timeout error cleanly instead of raising."""
    config_file = tmp_path / "config" / "config.json"
    config_file.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(_config_lock_path(config_file)))

    with lock:
        with patch.object(config_module, "CONFIG_LOCK_TIMEOUT_SECONDS", 0.05):
            err = save_basic_memory_config(config_file, BasicMemoryConfig())

    assert isinstance(err, Timeout)


def test_update_config_creates_missing_file_without_self_deadlock(tmp_path: Path, monkeypatch):
    """update_config handles initial config creation while holding the config lock."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", str(tmp_path / ".basic-memory"))
    config_module._CONFIG_CACHE = None
    config_module._CONFIG_MTIME = None
    config_module._CONFIG_SIZE = None

    mgr = ConfigManager()
    stamped = datetime(2026, 11, 30, 5, 0, tzinfo=timezone.utc)
    with patch.object(config_module, "CONFIG_LOCK_TIMEOUT_SECONDS", 0.5):
        _save_last_checked_timestamp(mgr, stamped)

    reloaded = mgr.load_config()
    assert reloaded.auto_update_last_checked_at == stamped


def test_add_project_serializes_concurrent_processes(tmp_path: Path):
    """Concurrent ConfigManager.add_project() calls preserve every project."""
    config_dir = tmp_path / ".basic-memory"
    config_file = config_dir / "config.json"
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["BASIC_MEMORY_CONFIG_DIR"] = str(config_dir)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")

    script = """
import sys
from basic_memory.config import ConfigManager

idx = int(sys.argv[1])
mgr = ConfigManager()
for j in range(4):
    name = f"worker-{idx}-{j}"
    mgr.add_project(name, f"/tmp/{name}")
"""

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(i)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]

    for proc in procs:
        stdout, stderr = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"worker failed: stdout={stdout} stderr={stderr}"

    data = json.loads(config_file.read_text(encoding="utf-8"))
    for i in range(4):
        for j in range(4):
            assert f"worker-{i}-{j}" in data["projects"]
