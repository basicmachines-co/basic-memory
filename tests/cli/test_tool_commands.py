"""`bm tool` mirrors the bm_* MCP tools: one subcommand per tool, flags named after
the tool's parameters."""

import inspect
import json
from pathlib import Path

import pytest

from basic_memory.cli.commands.tool import tool_app
from basic_memory.mcp import tools
from tests.cli.test_project_add_indexing import (
    _bm,
    _pristine_env,
)


# The CLI indexes with the real embedding model, so one temporary cache keeps the
# download out of the developer's or runner's real profile.
@pytest.fixture(scope="module")
def cli_embedding_cache(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("fastembed_cache_checksum")


# Parameters every subcommand adds for the shell, not passed to the tool.
SHELL_ONLY = {"json_output", "local", "cloud"}
# Tool parameters the shell sets itself.
SET_BY_SHELL = {"context", "output_format"}

COMMAND_TOOLS = {
    "read": tools.bm_read,
    "write": tools.bm_write,
    "edit": tools.bm_edit,
    "move": tools.bm_move,
    "delete": tools.bm_delete,
    "list": tools.bm_list,
    "find": tools.bm_find,
    "search": tools.bm_search,
    "context": tools.bm_context,
    "project-list": tools.bm_project_list,
    "project-create": tools.bm_project_create,
    "recent": tools.bm_recent,
    "schema-validate": tools.bm_schema_validate,
    "schema-infer": tools.bm_schema_infer,
    "schema-diff": tools.bm_schema_diff,
}


def test_one_subcommand_per_tool() -> None:
    assert {command.name for command in tool_app.registered_commands} == set(COMMAND_TOOLS)


@pytest.mark.parametrize("name", sorted(COMMAND_TOOLS))
def test_flags_are_the_tool_parameters(name: str) -> None:
    command = next(command for command in tool_app.registered_commands if command.name == name)
    assert command.callback is not None
    cli_parameters = set(inspect.signature(command.callback).parameters) - SHELL_ONLY
    tool_parameters = set(inspect.signature(COMMAND_TOOLS[name]).parameters) - SET_BY_SHELL

    assert cli_parameters == tool_parameters


@pytest.mark.slow
def test_bm_tool_edit_refuses_an_unpinned_edit_end_to_end(tmp_path, cli_embedding_cache):
    """The real CLI against a real strict-mode server: 428, then the pinned success.

    A stub cannot prove this: the 428 has to survive the CLI -> API -> refusal
    rendering path as CHECKSUM_REQUIRED rather than OUTCOME_UNKNOWN, and the
    --expected-checksum flag has to reach the tool as the pin that clears it.
    """
    home = tmp_path / "home"
    home.mkdir()
    env = _pristine_env(home, cli_embedding_cache)
    env["BASIC_MEMORY_REQUIRE_NOTE_CHECKSUM"] = "true"
    notes = tmp_path / "pinned"
    notes.mkdir()
    (notes / "plan.md").write_text("# Plan\n\nA note to edit.\n")

    add = _bm(["project", "add", "pinned", str(notes)], env)
    assert add.returncode == 0, add.stderr

    refused = _bm(
        [
            "tool",
            "edit",
            "plan.md",
            "--command",
            "append",
            "--content",
            "Tailfact",
            "--project",
            "pinned",
        ],
        env,
    )
    assert refused.returncode == 1, refused.stdout
    assert "CHECKSUM_REQUIRED" in refused.stderr
    assert "bm_read(identifier='plan.md'" in refused.stderr
    # Nothing landed: the refusal arrives before the note is accepted.
    read = _bm(["tool", "read", "plan.md", "--project", "pinned", "--json"], env)
    assert read.returncode == 0, read.stderr
    assert "Tailfact" not in read.stdout

    checksum = json.loads(read.stdout[read.stdout.index("{") :])["checksum"]
    edited = _bm(
        [
            "tool",
            "edit",
            "plan.md",
            "--command",
            "append",
            "--content",
            "Tailfact",
            "--project",
            "pinned",
            "--expected-checksum",
            checksum,
        ],
        env,
    )
    assert edited.returncode == 0, edited.stderr
    reread = _bm(["tool", "read", "plan.md", "--project", "pinned"], env)
    assert "Tailfact" in reread.stdout
