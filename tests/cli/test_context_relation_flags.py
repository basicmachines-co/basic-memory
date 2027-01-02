"""The CLI sends repeated relation filters to the context tool in order."""

from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from basic_memory.cli.commands.tool import tool_app
from basic_memory.mcp.tools import bm_context


@pytest.mark.parametrize("types", [None, ["depends_on", "blocked_by"]])
def test_context_relation_flags(types: list[str] | None) -> None:
    arguments = ["context", "plans/launch"]
    for relation_type in types or []:
        arguments.extend(["--relation-types", relation_type])
    with patch("basic_memory.cli.commands.tool.run_tool") as run_tool:
        result = CliRunner().invoke(tool_app, arguments)

    assert result.exit_code == 0, result.output
    assert run_tool.call_args.args == (bm_context,)
    assert run_tool.call_args.kwargs["relation_types"] == types
