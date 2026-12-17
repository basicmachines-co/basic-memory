"""The experimental Tau installer removed in 1.0 leaves no command behind (#1496)."""

import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from basic_memory.cli.main import app

runner = CliRunner()


def _plain(text: str) -> str:
    """Strip console styling and wrapping so assertions read against the words."""
    return " ".join(re.sub(r"\x1b\[[0-9;]*m", "", text).split())


@pytest.fixture
def tau_user(tmp_path, monkeypatch) -> Path:
    """A user with an existing Tau install, which a removed command must not touch."""
    home = tmp_path / "home"
    tau = home / ".tau"
    (tau / "extensions/basic-memory").mkdir(parents=True)
    (tau / "extensions/basic-memory/pyproject.toml").write_text(
        '[project]\nname = "basic-memory-tau"\n'
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def test_install_tau_is_gone_and_leaves_existing_installs_alone(tau_user):
    """The command is not registered, and the old install directory is untouched."""
    before = sorted(path.relative_to(tau_user) for path in tau_user.rglob("*"))

    result = runner.invoke(app, ["install", "tau"])

    assert result.exit_code != 0
    assert "No such command" in _plain(result.output)
    assert sorted(path.relative_to(tau_user) for path in tau_user.rglob("*")) == before


def test_install_help_lists_remaining_hosts_only(tau_user):
    """The installer help names the maintained hosts and no Tau command."""
    # A wide console keeps Rich from wrapping the command list mid-word.
    result = runner.invoke(app, ["install", "--help"], env={"COLUMNS": "200"})

    assert result.exit_code == 0, result.output
    commands = _plain(result.output)
    for host in ("codex", "claude-code", "pi"):
        assert host in commands
    assert "tau" not in commands
