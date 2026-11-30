"""Tests for the `bm config` command group (issue #991)."""

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from typer.testing import CliRunner

from basic_memory.cli.app import app
from basic_memory.config import BasicMemoryConfig

# Importing registers the config subcommands on the shared app instance.
import basic_memory.cli.commands.config as config_cmd  # noqa: F401
from typing import Any


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def write_config(tmp_path, monkeypatch):
    """Write config.json under a temporary HOME and return the file path."""

    def _write(config_data: dict[str, Any]) -> Path:
        from basic_memory import config as config_module

        config_module._CONFIG_CACHE = None
        config_module._CONFIG_MTIME = None
        config_module._CONFIG_SIZE = None

        config_dir = tmp_path / ".basic-memory"
        config_dir.mkdir(parents=True, exist_ok=True)
        config_file = config_dir / "config.json"
        config_file.write_text(json.dumps(config_data, indent=2))
        monkeypatch.setenv("HOME", str(tmp_path))
        return config_file

    return _write


def _base_config(**overrides) -> dict[str, Any]:
    data = {
        "env": "dev",
        "projects": {"main": {"path": "/tmp/main", "mode": "local"}},
        "default_project": "main",
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# CONFIGURABLE_FIELDS derivation
# ---------------------------------------------------------------------------


def test_configurable_fields_excludes_structured_types():
    """Structured fields need dedicated commands or richer parsing, so they're excluded."""
    assert "projects" not in config_cmd.CONFIGURABLE_FIELDS
    assert "auto_update_last_checked_at" not in config_cmd.CONFIGURABLE_FIELDS


def test_configurable_fields_includes_scalar_settings():
    """Scalar settings (str/bool/int/float/Literal/Enum) are derived from the model."""
    for expected in ("cli_output_style", "log_level", "kebab_filenames", "database_backend"):
        assert expected in config_cmd.CONFIGURABLE_FIELDS


def test_configurable_fields_matches_model_field_count():
    """Every configurable field name must be a real BasicMemoryConfig field."""
    assert set(config_cmd.CONFIGURABLE_FIELDS) <= set(BasicMemoryConfig.model_fields)


# ---------------------------------------------------------------------------
# get / list default behavior
# ---------------------------------------------------------------------------


def test_config_get_default_value(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "get", "cli_output_style"])

    assert result.exit_code == 0, result.output
    assert "cli_output_style = rich" in result.output


def test_config_get_unknown_key(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "get", "not_a_real_setting"])

    assert result.exit_code == 1
    assert "not a recognized setting" in result.output


@pytest.mark.parametrize("key", ["proj [x]", "a[/b]c"])
def test_config_get_unknown_key_prints_bracketed_key_verbatim(runner, write_config, key):
    """A bracketed key is echoed as typed, not read as Rich markup (#1720)."""
    write_config(_base_config())

    result = runner.invoke(app, ["config", "get", key])

    assert result.exit_code == 1
    assert f"'{key}' is not a recognized setting" in " ".join(result.output.split())


def test_config_get_renders_enum_value_not_repr(runner, write_config):
    """Enum-typed settings (e.g. database_backend) must show their value, not `Class.MEMBER`."""
    write_config(_base_config())

    result = runner.invoke(app, ["config", "get", "database_backend"])

    assert result.exit_code == 0, result.output
    assert "database_backend = sqlite" in result.output
    assert "DatabaseBackend" not in result.output


def test_config_list_shows_default_source(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "list"])

    assert result.exit_code == 0, result.output
    assert "cli_output_style" in result.output
    assert "default" in result.output


def test_config_list_shows_file_source_for_set_field(runner, write_config):
    write_config(_base_config(log_level="DEBUG"))

    result = runner.invoke(app, ["config", "list", "--json"])

    assert result.exit_code == 0, result.output
    rows = {row["key"]: row for row in json.loads(result.output)}
    assert rows["log_level"]["value"] == "DEBUG"
    assert rows["log_level"]["source"] == "file"


def test_config_list_json_output_is_valid_json(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "list", "--json"])

    assert result.exit_code == 0, result.output
    rows = json.loads(result.output)
    assert any(row["key"] == "cli_output_style" for row in rows)


# ---------------------------------------------------------------------------
# set: validation through BasicMemoryConfig
# ---------------------------------------------------------------------------


def test_config_set_valid_value_round_trips(runner, write_config):
    config_file = write_config(_base_config())

    result = runner.invoke(app, ["config", "set", "cli_output_style", "plain"])
    assert result.exit_code == 0, result.output
    assert "cli_output_style = plain" in result.output

    on_disk = json.loads(config_file.read_text())
    assert on_disk["cli_output_style"] == "plain"

    get_result = runner.invoke(app, ["config", "get", "cli_output_style"])
    assert "cli_output_style = plain" in get_result.output


def test_config_set_invalid_value_fails_with_pydantic_error(runner, write_config):
    config_file = write_config(_base_config())

    result = runner.invoke(app, ["config", "set", "cli_output_style", "bogus"])

    assert result.exit_code == 1
    assert "invalid value" in result.output.lower()
    assert "cli_output_style" in result.output

    # Config file must be untouched by a failed validation.
    on_disk = json.loads(config_file.read_text())
    assert "cli_output_style" not in on_disk


def test_config_set_coerces_bool_from_string(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "set", "skip_initialization_sync", "true"])

    assert result.exit_code == 0, result.output
    assert "skip_initialization_sync = True" in result.output


def test_config_set_default_project_rejects_unknown_project(runner, write_config):
    """An unknown default_project fails instead of being swapped for the first project (#1635)."""
    config_file = write_config(_base_config())

    result = runner.invoke(app, ["config", "set", "default_project", "nosuch"])

    assert result.exit_code == 1
    assert "'nosuch' is not a configured project" in result.output
    assert "main" in result.output
    assert json.loads(config_file.read_text())["default_project"] == "main"


def test_config_set_default_project_accepts_known_project(runner, write_config):
    config_file = write_config(
        _base_config(
            projects={
                "main": {"path": "/tmp/main", "mode": "local"},
                "research": {"path": "/tmp/research", "mode": "local"},
            }
        )
    )

    result = runner.invoke(app, ["config", "set", "default_project", "research"])

    assert result.exit_code == 0, result.output
    assert "default_project = research" in result.output
    assert json.loads(config_file.read_text())["default_project"] == "research"


def test_config_set_default_project_stores_the_canonical_key_for_a_display_name(
    runner, write_config
):
    """ "My Test Project" names the project keyed `my-test-project`, as `bm project default` does."""
    config_file = write_config(
        _base_config(
            projects={
                "main": {"path": "/tmp/main", "mode": "local"},
                "my-test-project": {"path": "/tmp/my-test-project", "mode": "local"},
            }
        )
    )

    result = runner.invoke(app, ["config", "set", "default_project", "My Test Project"])

    assert result.exit_code == 0, result.output
    assert "default_project = my-test-project" in result.output
    assert json.loads(config_file.read_text())["default_project"] == "my-test-project"


def test_config_set_rejects_structured_field(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "set", "projects", '{"x": "/tmp/x"}'])

    assert result.exit_code == 1
    assert "not a recognized setting" in result.output


def test_config_set_unknown_key(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "set", "not_a_real_setting", "value"])

    assert result.exit_code == 1
    assert "not a recognized setting" in result.output


# ---------------------------------------------------------------------------
# unset: revert to default
# ---------------------------------------------------------------------------


def test_config_unset_reverts_to_default(runner, write_config):
    write_config(_base_config(cli_output_style="plain"))

    result = runner.invoke(app, ["config", "unset", "cli_output_style"])

    assert result.exit_code == 0, result.output
    assert "reverted to default: rich" in result.output

    get_result = runner.invoke(app, ["config", "get", "cli_output_style"])
    assert "cli_output_style = rich" in get_result.output


def test_config_unset_unknown_key(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "unset", "not_a_real_setting"])

    assert result.exit_code == 1
    assert "not a recognized setting" in result.output


# ---------------------------------------------------------------------------
# Redaction: cloud_api_key must never print, database_url credentials masked
# ---------------------------------------------------------------------------


def test_config_get_never_prints_cloud_api_key(runner, write_config):
    write_config(_base_config(cloud_api_key="bmc_super_secret_token"))

    result = runner.invoke(app, ["config", "get", "cloud_api_key"])

    assert result.exit_code == 0, result.output
    assert "bmc_super_secret_token" not in result.output
    assert "cloud_api_key = ********" in result.output


def test_config_get_never_prints_reranker_api_key(runner, write_config):
    write_config(_base_config(reranker_api_key="reranker-super-secret"))

    result = runner.invoke(app, ["config", "get", "reranker_api_key"])

    assert result.exit_code == 0, result.output
    assert "reranker-super-secret" not in result.output
    assert "reranker_api_key = ********" in result.output


def test_config_get_never_prints_milvus_token(runner, write_config):
    write_config(_base_config(milvus_token="milvus-super-secret"))

    result = runner.invoke(app, ["config", "get", "milvus_token"])

    assert result.exit_code == 0, result.output
    assert "milvus-super-secret" not in result.output
    assert "milvus_token = ********" in result.output


def test_config_get_masks_milvus_uri_credentials(runner, write_config):
    write_config(
        _base_config(
            milvus_uri=(
                "https://provider-user:provider-password@milvus.example.com"
                "?token=query-secret&timeout=30"
            )
        )
    )

    result = runner.invoke(app, ["config", "get", "milvus_uri"])

    assert result.exit_code == 0, result.output
    masked_url = result.output.split("milvus_uri = ", 1)[1].strip()
    assert masked_url == "https://***@milvus.example.com?token=%2A%2A%2A&timeout=30"


def test_config_list_never_prints_cloud_api_key(runner, write_config):
    write_config(_base_config(cloud_api_key="bmc_super_secret_token"))

    result = runner.invoke(app, ["config", "list", "--json"])

    assert result.exit_code == 0, result.output
    assert "bmc_super_secret_token" not in result.output
    rows = {row["key"]: row for row in json.loads(result.output)}
    assert rows["cloud_api_key"]["value"] == "********"


def test_config_list_never_prints_milvus_token(runner, write_config):
    write_config(_base_config(milvus_token="milvus-super-secret"))

    result = runner.invoke(app, ["config", "list", "--json"])

    assert result.exit_code == 0, result.output
    assert "milvus-super-secret" not in result.output
    rows = {row["key"]: row for row in json.loads(result.output)}
    assert rows["milvus_token"]["value"] == "********"


def test_config_list_redacts_reranker_credentials(runner, write_config):
    write_config(
        _base_config(
            reranker_api_key="reranker-super-secret",
            reranker_api_base=(
                "https://provider-user:provider-password@reranker.example.com/v1"
                "?api_key=query-secret&timeout=30"
            ),
        )
    )

    result = runner.invoke(app, ["config", "list", "--json"])

    assert result.exit_code == 0, result.output
    for secret in (
        "reranker-super-secret",
        "provider-user",
        "provider-password",
        "query-secret",
    ):
        assert secret not in result.output
    rows = {row["key"]: row for row in json.loads(result.output)}
    assert rows["reranker_api_key"]["value"] == "********"
    assert rows["reranker_api_base"]["value"] == (
        "https://***@reranker.example.com/v1?api_key=%2A%2A%2A&timeout=30"
    )


@pytest.mark.parametrize(
    ("redis_url", "expected"),
    [
        (
            "redis://cache-user:cache-password@redis.internal:6379/0"
            "?password=query-secret&timeout=30",
            "redis://***@redis.internal:6379/0?password=%2A%2A%2A&timeout=30",
        ),
        (
            "cache-user:cache-password@redis.internal:6379/0?password=query-secret&timeout=30",
            "***@redis.internal:6379/0?password=%2A%2A%2A&timeout=30",
        ),
    ],
)
def test_config_get_and_list_redact_redis_credentials(
    runner,
    write_config,
    redis_url: str,
    expected: str,
):
    write_config(_base_config(redis_url=redis_url))

    get_result = runner.invoke(app, ["config", "get", "redis_url"])
    list_result = runner.invoke(app, ["config", "list", "--json"])

    assert get_result.exit_code == 0, get_result.output
    assert list_result.exit_code == 0, list_result.output
    for secret in ("cache-user", "cache-password", "query-secret"):
        assert secret not in get_result.output
        assert secret not in list_result.output
    rows = {row["key"]: row for row in json.loads(list_result.output)}
    assert get_result.output.split("redis_url = ", 1)[1].strip() == expected
    assert rows["redis_url"]["value"] == expected


def test_config_set_never_prints_reranker_api_key(runner, write_config):
    config_file = write_config(_base_config())

    result = runner.invoke(
        app,
        ["config", "set", "reranker_api_key", "reranker-super-secret"],
    )

    assert result.exit_code == 0, result.output
    assert "reranker-super-secret" not in result.output
    assert "reranker_api_key = ********" in result.output
    assert json.loads(config_file.read_text())["reranker_api_key"] == "reranker-super-secret"


def test_config_get_masks_database_url_credentials(runner, write_config):
    write_config(_base_config(database_url="postgresql://dbuser:dbpass@host.example.com:5432/bm"))

    result = runner.invoke(app, ["config", "get", "database_url"])

    assert result.exit_code == 0, result.output
    assert "dbpass" not in result.output
    assert "dbuser" not in result.output
    # Parse the masked URL and compare the hostname exactly — a bare substring
    # check trips CodeQL's incomplete-URL-sanitization rule and proves less.
    masked_url = result.output.split("database_url = ", 1)[1].strip()
    assert urlsplit(masked_url).hostname == "host.example.com"


def test_config_get_shows_not_set_for_unset_secret(runner, write_config):
    write_config(_base_config())

    result = runner.invoke(app, ["config", "get", "cloud_api_key"])

    assert result.exit_code == 0, result.output
    assert "cloud_api_key = (not set)" in result.output


# ---------------------------------------------------------------------------
# Env var overrides
# ---------------------------------------------------------------------------


def test_config_get_shows_env_override(runner, write_config, monkeypatch):
    write_config(_base_config())
    monkeypatch.setenv("BASIC_MEMORY_CLI_OUTPUT_STYLE", "plain")

    result = runner.invoke(app, ["config", "get", "cli_output_style"])

    assert result.exit_code == 0, result.output
    assert "cli_output_style = plain" in result.output
    assert "BASIC_MEMORY_CLI_OUTPUT_STYLE" in result.output


def test_config_get_masks_secret_env_override(runner, write_config, monkeypatch):
    write_config(_base_config())
    monkeypatch.setenv("BASIC_MEMORY_CLOUD_API_KEY", "bmc_env_secret_token")

    result = runner.invoke(app, ["config", "get", "cloud_api_key"])

    assert result.exit_code == 0, result.output
    assert "bmc_env_secret_token" not in result.output
    assert "********" in result.output


def test_config_list_shows_env_source(runner, write_config, monkeypatch):
    write_config(_base_config())
    monkeypatch.setenv("BASIC_MEMORY_CLI_OUTPUT_STYLE", "plain")

    result = runner.invoke(app, ["config", "list", "--json"])

    assert result.exit_code == 0, result.output
    rows = {row["key"]: row for row in json.loads(result.output)}
    assert rows["cli_output_style"]["value"] == "plain"
    assert "env" in rows["cli_output_style"]["source"]
    assert "BASIC_MEMORY_CLI_OUTPUT_STYLE" in rows["cli_output_style"]["source"]


def test_config_set_warns_when_env_var_overrides(runner, write_config, monkeypatch):
    write_config(_base_config())
    monkeypatch.setenv("BASIC_MEMORY_CLI_OUTPUT_STYLE", "plain")

    result = runner.invoke(app, ["config", "set", "cli_output_style", "rich"])

    assert result.exit_code == 0, result.output
    assert "BASIC_MEMORY_CLI_OUTPUT_STYLE is set" in result.output

    # The named key is written even though the env var overrides it.
    written = json.loads((Path.home() / ".basic-memory" / "config.json").read_text())
    assert written["cli_output_style"] == "rich"


def test_config_set_keeps_other_env_overrides_out_of_the_file(runner, write_config, monkeypatch):
    """Setting one key must not persist a different key's env override (#1631)."""
    config_file = write_config(_base_config(log_level="INFO"))
    monkeypatch.setenv("BASIC_MEMORY_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("BASIC_MEMORY_CLI_OUTPUT_STYLE", "plain")

    result = runner.invoke(app, ["config", "set", "kebab_filenames", "true"])

    assert result.exit_code == 0, result.output
    written = json.loads(config_file.read_text())
    assert written["kebab_filenames"] is True
    assert written["log_level"] == "INFO"
    assert "cli_output_style" not in written


def test_config_unset_writes_the_default_for_an_env_overridden_key(
    runner, write_config, monkeypatch
):
    config_file = write_config(_base_config(cli_output_style="plain"))
    monkeypatch.setenv("BASIC_MEMORY_CLI_OUTPUT_STYLE", "plain")

    result = runner.invoke(app, ["config", "unset", "cli_output_style"])

    assert result.exit_code == 0, result.output
    assert json.loads(config_file.read_text())["cli_output_style"] == "rich"


def test_config_set_validation_failure_does_not_log_update_error(runner, write_config, monkeypatch):
    write_config(_base_config(log_level="INFO"))
    logged_errors: list[str] = []
    monkeypatch.setattr(
        "basic_memory.config.logger.error", lambda msg: logged_errors.append(str(msg))
    )

    result = runner.invoke(app, ["config", "set", "cli_output_style", "invalid"])

    assert result.exit_code == 1
    assert logged_errors == []


def test_config_set_and_unset_exit_nonzero_when_update_config_fails(
    runner, write_config, monkeypatch
):
    write_config(_base_config(log_level="INFO"))
    monkeypatch.setattr(
        "basic_memory.config.ConfigManager.update_config",
        lambda self, *args, **kwargs: PermissionError("Access is denied"),
    )

    set_res = runner.invoke(app, ["config", "set", "log_level", "DEBUG"])
    assert set_res.exit_code == 1
    assert "could not save config" in set_res.output
    assert "log_level = DEBUG" not in set_res.output

    unset_res = runner.invoke(app, ["config", "unset", "log_level"])
    assert unset_res.exit_code == 1
    assert "could not save config" in unset_res.output
    assert "reverted to default" not in unset_res.output
