"""`bm tool` mirrors the bm_* MCP tools: one subcommand per tool, flags named after
the tool's parameters."""

import inspect

import pytest
import typer

from basic_memory.cli.commands.tool import call_tool, tool_app
from basic_memory.mcp import tools
from basic_memory.mcp.refusals import refusal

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


def test_a_required_checksum_refusal_exits_1(capsys: pytest.CaptureFixture[str]) -> None:
    """A refusal prints its code to stderr and exits 1, so a shell script can branch."""

    async def refuse(**arguments: object) -> str:
        raise refusal(
            "CHECKSUM_REQUIRED",
            "This server requires expected_checksum for changes to existing notes.",
            try_instead="bm_read(identifier='notes/plan.md', include_content=false)",
        )

    with pytest.raises(typer.Exit) as exited:
        call_tool(
            refuse,
            project="main",
            output_format="text",
            local=False,
            cloud=False,
            default_to_config_project=False,
        )

    assert exited.value.exit_code == 1
    assert "CHECKSUM_REQUIRED" in capsys.readouterr().err
