"""Environment overrides must never be written into config.json (#1631).

`load_config` merges `BASIC_MEMORY_*` env values over the file. Any later save
used to dump that merged model, so a one-off `BASIC_MEMORY_LOG_LEVEL=DEBUG
bm project add ...` became permanent, and a stray `BASIC_MEMORY_PROJECT_ROOT`
kept refusing slash project names after the variable was unset (#1598).
"""

import json
from pathlib import Path
from typing import Any

import pytest

from basic_memory import config as config_module
from basic_memory.config import ConfigManager


def _reset_config_cache() -> None:
    config_module._CONFIG_CACHE = None
    config_module._CONFIG_MTIME = None
    config_module._CONFIG_SIZE = None


def _read_file(config_manager: ConfigManager) -> dict[str, Any]:
    return json.loads(config_manager.config_file.read_text(encoding="utf-8"))


@pytest.fixture
def file_manager(config_home: Path) -> ConfigManager:
    """A ConfigManager over a hand-written config.json under the test HOME."""
    _reset_config_cache()
    manager = ConfigManager()
    manager.config_file.write_text(
        json.dumps(
            {
                "env": "test",
                "projects": {"main": {"path": str(config_home / "main"), "mode": "local"}},
                "default_project": "main",
                "log_level": "INFO",
                "skip_initialization_sync": False,
            }
        ),
        encoding="utf-8",
    )
    return manager


def test_project_add_keeps_file_values_under_env_override(
    file_manager: ConfigManager, config_home: Path, monkeypatch
):
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("BASIC_MEMORY_SKIP_INITIALIZATION_SYNC", "true")
    monkeypatch.setenv("BASIC_MEMORY_CLI_OUTPUT_STYLE", "plain")
    _reset_config_cache()

    # The env values are in effect for this process.
    loaded = file_manager.load_config()
    assert loaded.log_level == "DEBUG"
    assert loaded.skip_initialization_sync is True

    file_manager.add_project("leak", str(config_home / "leak"))

    written = _read_file(file_manager)
    assert "leak" in written["projects"]
    assert written["log_level"] == "INFO"
    assert written["skip_initialization_sync"] is False
    # The file never had this key, so the env value must not appear either.
    assert "cli_output_style" not in written


def test_lowercase_env_name_wins_and_is_not_persisted(
    file_manager: ConfigManager, config_home: Path, monkeypatch
):
    """pydantic-settings matches env names case-insensitively, so precedence must too.

    A lowercase name used to lose to the file value, and when the file lacked
    the key it took effect but was then written into config.json.
    """
    monkeypatch.setenv("basic_memory_log_level", "DEBUG")
    monkeypatch.setenv("basic_memory_cli_output_style", "plain")
    _reset_config_cache()

    loaded = file_manager.load_config()
    assert loaded.log_level == "DEBUG"
    assert loaded.cli_output_style == "plain"

    file_manager.add_project("leak", str(config_home / "leak"))

    written = _read_file(file_manager)
    assert written["log_level"] == "INFO"
    assert "cli_output_style" not in written


def test_project_root_env_does_not_stick_after_unset(
    file_manager: ConfigManager, config_home: Path, monkeypatch
):
    """#1598: a persisted project_root kept enforcing flat names forever."""
    monkeypatch.setenv("BASIC_MEMORY_PROJECT_ROOT", str(config_home / "root"))
    _reset_config_cache()
    assert file_manager.load_config().project_root == str(config_home / "root")

    file_manager.add_project("other", str(config_home / "other"))

    assert "project_root" not in _read_file(file_manager)

    monkeypatch.delenv("BASIC_MEMORY_PROJECT_ROOT")
    _reset_config_cache()
    assert file_manager.load_config().project_root is None


def test_first_run_save_does_not_persist_env_values(config_home: Path, monkeypatch):
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    _reset_config_cache()
    manager = ConfigManager()
    assert not manager.config_file.exists()

    assert manager.load_config().log_level == "DEBUG"

    written = _read_file(manager)
    assert "log_level" not in written
    assert "projects" in written


def test_explicit_key_is_persisted_despite_env_override(file_manager: ConfigManager, monkeypatch):
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("BASIC_MEMORY_SKIP_INITIALIZATION_SYNC", "true")
    _reset_config_cache()

    config = file_manager.load_config()
    config.log_level = "WARNING"
    file_manager.save_config(config, persist_env_keys={"log_level"})

    written = _read_file(file_manager)
    assert written["log_level"] == "WARNING"
    assert written["skip_initialization_sync"] is False


def test_legacy_sync_env_keeps_the_file_legacy_value(config_home: Path, monkeypatch):
    """A legacy `sync_changes` file value survives a save under the legacy env var.

    The dump only carries `index_changes`, so dropping the env value without
    carrying the file's legacy value over would lose the user's setting.
    """
    _reset_config_cache()
    manager = ConfigManager()
    manager.config_file.write_text(
        json.dumps(
            {
                "env": "test",
                "projects": {"main": {"path": str(config_home / "main"), "mode": "local"}},
                "default_project": "main",
                "sync_changes": False,
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BASIC_MEMORY_SYNC_CHANGES", "true")

    config = manager.load_config()
    assert config.index_changes is True
    manager.save_config(config)

    assert _read_file(manager)["index_changes"] is False


def test_set_default_project_persists_default_under_env_override(
    file_manager: ConfigManager, config_home: Path, monkeypatch
):
    """Choosing a default project names `default_project`, so it is written."""
    file_manager.add_project("other", str(config_home / "other"))
    monkeypatch.setenv("BASIC_MEMORY_DEFAULT_PROJECT", "main")
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    _reset_config_cache()

    file_manager.set_default_project("other")

    written = _read_file(file_manager)
    assert written["default_project"] == "other"
    assert written["log_level"] == "INFO"


def test_remove_project_clears_default_under_env_override(
    file_manager: ConfigManager, config_home: Path, monkeypatch
):
    """Removing the configured default clears it on disk despite the env override.

    The preference is cleared with the entry it named, so only `default_project`
    is exempt from the env-override restore; an unrelated env-overridden setting
    keeps the value the file had.
    """
    file_manager.add_project("other", str(config_home / "other"))
    file_manager.set_default_project("other")
    monkeypatch.setenv("BASIC_MEMORY_DEFAULT_PROJECT", "other")
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    _reset_config_cache()

    file_manager.remove_project("other")

    written = _read_file(file_manager)
    assert written.get("default_project") is None
    assert "other" not in written["projects"]
    assert written["log_level"] == "INFO"


def test_remove_project_keeps_the_stored_default_under_a_different_env_default(
    file_manager: ConfigManager, config_home: Path, monkeypatch
):
    """#2368: an env default must not decide — or leak into — what the file stores."""
    file_manager.add_project("beta", str(config_home / "beta"))
    file_manager.set_default_project("beta")
    monkeypatch.setenv("BASIC_MEMORY_DEFAULT_PROJECT", "main")
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    _reset_config_cache()

    assert file_manager.remove_project("main") is False

    written = _read_file(file_manager)
    assert "main" not in written["projects"]
    assert written["default_project"] == "beta"
    assert written["log_level"] == "INFO"

    monkeypatch.delenv("BASIC_MEMORY_DEFAULT_PROJECT")
    _reset_config_cache()
    assert file_manager.load_config().default_project == "beta"


def test_remove_project_clears_the_stored_default_not_the_env_value(
    file_manager: ConfigManager, config_home: Path, monkeypatch
):
    """Removing beta clears it on disk; the env's `main` is neither kept nor written."""
    file_manager.add_project("beta", str(config_home / "beta"))
    file_manager.set_default_project("beta")
    monkeypatch.setenv("BASIC_MEMORY_DEFAULT_PROJECT", "main")
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    _reset_config_cache()

    assert file_manager.remove_project("beta") is True

    written = _read_file(file_manager)
    assert "beta" not in written["projects"]
    assert written["default_project"] is None
    assert written["log_level"] == "INFO"

    monkeypatch.delenv("BASIC_MEMORY_DEFAULT_PROJECT")
    _reset_config_cache()
    assert file_manager.load_config().default_project is None


def test_remove_project_without_a_stored_default_does_not_persist_the_env_value(
    config_home: Path, monkeypatch
):
    """No preference on disk stays absent, even when the env names the removed project."""
    _reset_config_cache()
    manager = ConfigManager()
    manager.config_file.write_text(
        json.dumps(
            {
                "env": "test",
                "projects": {
                    "alpha": {"path": str(config_home / "alpha"), "mode": "local"},
                    "beta": {"path": str(config_home / "beta"), "mode": "local"},
                },
                "log_level": "INFO",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("BASIC_MEMORY_DEFAULT_PROJECT", "alpha")
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    _reset_config_cache()

    assert manager.remove_project("alpha") is False

    written = _read_file(manager)
    assert "alpha" not in written["projects"]
    assert "default_project" not in written
    assert written["log_level"] == "INFO"

    monkeypatch.delenv("BASIC_MEMORY_DEFAULT_PROJECT")
    _reset_config_cache()
    assert manager.load_config().default_project is None
