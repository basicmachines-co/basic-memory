"""Regression tests for inter-process config file locking (#2181)."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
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


def test_replace_with_windows_retry_recovers_from_permission_error(tmp_path: Path, monkeypatch):
    """Windows replace helper retries transient PermissionError from concurrent unlocked readers."""
    src = tmp_path / "config.json.tmp"
    dst = tmp_path / "config.json"
    src.write_text('{"new": true}', encoding="utf-8")
    dst.write_text('{"old": true}', encoding="utf-8")

    attempts = 0
    real_replace = os.replace

    def flaky_replace(s, d):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError(5, "Access is denied")
        return real_replace(s, d)

    monkeypatch.setattr(config_module.os, "name", "nt")
    monkeypatch.setattr(config_module.os, "replace", flaky_replace)
    monkeypatch.setattr(config_module.time, "sleep", lambda _: None)

    config_module._replace_with_windows_retry(src, dst)

    assert attempts == 3
    assert dst.read_text(encoding="utf-8") == '{"new": true}'


def test_read_text_with_windows_retry_recovers_from_permission_error(tmp_path: Path, monkeypatch):
    """Windows read helper retries transient PermissionError from concurrent os.replace."""
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text('{"log_level": "INFO"}', encoding="utf-8")

    attempts = 0
    real_read_text = Path.read_text

    def flaky_read_text(self: Path, *args, **kwargs) -> str:
        nonlocal attempts
        if self == cfg_file:
            attempts += 1
            if attempts < 3:
                raise PermissionError(13, "Permission denied")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(config_module.os, "name", "nt")
    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    monkeypatch.setattr(config_module.time, "sleep", lambda _: None)

    assert config_module._read_text_with_windows_retry(cfg_file) == '{"log_level": "INFO"}'
    assert attempts == 3


def test_locked_writes_survive_concurrent_unlocked_readers(tmp_path: Path, monkeypatch):
    """Concurrent unlocked load_config() readers and update_config() writers both succeed."""
    config_dir = tmp_path / ".basic-memory"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", str(config_dir))
    config_module._CONFIG_CACHE = None
    config_module._CONFIG_MTIME = None
    config_module._CONFIG_SIZE = None

    mgr = ConfigManager()
    mgr.save_config(BasicMemoryConfig())

    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["BASIC_MEMORY_CONFIG_DIR"] = str(config_dir)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
    reader_script = """
from basic_memory import config as config_module
from basic_memory.config import ConfigManager

mgr = ConfigManager()
for _ in range(100):
    config_module._CONFIG_CACHE = None
    config_module._CONFIG_MTIME = None
    config_module._CONFIG_SIZE = None
    cfg = mgr.load_config()
    assert cfg.log_level in ("INFO", "DEBUG")
"""
    readers = [subprocess.Popen([sys.executable, "-c", reader_script], env=env) for _ in range(3)]
    try:
        for i in range(15):
            err = mgr.update_config(
                lambda cfg, i=i: setattr(cfg, "log_level", "DEBUG" if i % 2 else "INFO")
            )
            assert err is None, err
    finally:
        for proc in readers:
            assert proc.wait(timeout=15) == 0


def test_mutate_config_locked_does_not_leak_uncommitted_cache(tmp_path: Path, monkeypatch):
    """In-process load_config() never sees uncommitted mutations from _mutate_config_locked()."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", str(tmp_path / ".basic-memory"))
    config_module._CONFIG_CACHE = None
    config_module._CONFIG_MTIME = None
    config_module._CONFIG_SIZE = None

    mgr = ConfigManager()
    mgr.save_config(BasicMemoryConfig(log_level="INFO"))

    entered = threading.Event()
    proceed = threading.Event()
    observed: list[str] = []

    def mutate(cfg: BasicMemoryConfig) -> None:
        cfg.log_level = "ERROR"
        entered.set()
        assert proceed.wait(timeout=5)

    def reader() -> None:
        assert entered.wait(timeout=5)
        observed.append(mgr.load_config().log_level)
        proceed.set()

    t = threading.Thread(target=reader)
    t.start()
    err = mgr.update_config(mutate)
    t.join(timeout=5)

    assert err is None
    assert observed == ["INFO"]
    assert mgr.load_config().log_level == "ERROR"


def test_cli_config_set_unset_and_promo_preserve_concurrent_projects(tmp_path: Path, monkeypatch):
    """config_set, config_unset, and promo use update_config so external edits are preserved."""
    from basic_memory.cli.commands.config import config_set, config_unset
    from basic_memory.cli.promo import maybe_show_cloud_promo
    from basic_memory.config_models import ProjectEntry

    config_dir = tmp_path / ".basic-memory"
    config_file = config_dir / "config.json"
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BASIC_MEMORY_CONFIG_DIR", str(config_dir))
    config_module._CONFIG_CACHE = None
    config_module._CONFIG_MTIME = None
    config_module._CONFIG_SIZE = None

    mgr = ConfigManager()
    mgr.save_config(BasicMemoryConfig())

    real_update = ConfigManager.update_config

    def inject_concurrent_project(self, mutate, *, persist_env_keys=frozenset()):
        # Simulate another process adding a project right before the locked update runs.
        raw = json.loads(config_file.read_text(encoding="utf-8"))
        raw.setdefault("projects", {})["concurrent-proj"] = ProjectEntry(
            path=str(tmp_path / "c")
        ).model_dump()
        config_file.write_text(json.dumps(raw), encoding="utf-8")
        return real_update(self, mutate, persist_env_keys=persist_env_keys)

    monkeypatch.setattr(ConfigManager, "update_config", inject_concurrent_project)

    config_set("log_level", "DEBUG")
    assert "concurrent-proj" in json.loads(config_file.read_text(encoding="utf-8"))["projects"]

    config_unset("log_level")
    assert "concurrent-proj" in json.loads(config_file.read_text(encoding="utf-8"))["projects"]

    import io
    from rich.console import Console

    monkeypatch.delenv("BASIC_MEMORY_NO_PROMOS", raising=False)
    with patch("basic_memory.cli.auth.CLIAuth.load_tokens", return_value=None):
        maybe_show_cloud_promo(
            "status",
            is_interactive=True,
            console=Console(file=io.StringIO()),
        )
    final_data = json.loads(config_file.read_text(encoding="utf-8"))
    assert "concurrent-proj" in final_data["projects"]
    assert final_data["cloud_promo_first_run_shown"] is True
