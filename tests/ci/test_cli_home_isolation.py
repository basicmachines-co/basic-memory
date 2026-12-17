"""The `bm ci` tests never write the runner's own Basic Memory data directory."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from basic_memory.cli.main import app as cli_app
from basic_memory.config import resolve_data_dir

runner = CliRunner()


def test_a_cli_command_migrates_only_the_test_home(tmp_path: Path) -> None:
    # Trigger: a test in this directory invokes the CLI app, whose callback
    #   migrates a SQLite database before the command runs.
    # Why: the runner's home is shared by every xdist worker, so concurrent
    #   workers migrated one `memory.db` and failed with `table entity already
    #   exists`, `No such index uix_entity_permalink` and a zero-row
    #   `alembic_version` update.
    # Outcome: the data directory, config and DB land under `tmp_path`, so each
    #   test owns its own database.
    result = runner.invoke(
        cli_app,
        ["ci", "agent-schema", "--output", str(tmp_path / "agent-synthesis.schema.json")],
    )

    assert result.exit_code == 0, result.output
    data_dir = resolve_data_dir()
    assert data_dir.is_relative_to(tmp_path)
    assert (data_dir / "memory.db").exists()
