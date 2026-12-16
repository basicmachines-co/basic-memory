"""Tests for CLI schema command plumbing.

The commands run end to end against a real project in
test-int/cli/test_schema_commands_integration.py.
"""

import pytest
from typer.testing import CliRunner

from basic_memory.cli.commands.command_utils import run_schema_tool
from basic_memory.cli.commands.schema import _save_inferred_schema, _schema_note_identifier
from basic_memory.cli.main import app as cli_app
from basic_memory.mcp.refusals import Refusal, refusal
from basic_memory.schemas.schema import InferenceReport

runner = CliRunner()

INFERENCE_REPORT = InferenceReport(
    note_type="person", notes_analyzed=2, suggested_schema={"name": "string"}
)


@pytest.mark.parametrize(
    ("note_type", "expected"),
    [
        ("person", "schema/person.md"),
        ("project-update", "schema/project-update.md"),
    ],
)
def test_schema_note_identifier_accepts_a_single_file_name(note_type, expected):
    """A note type is one file name under schema/, so the path is schema/<type>.md."""
    assert _schema_note_identifier(note_type) == expected


@pytest.mark.parametrize(
    "note_type",
    ["ci/cd", "..", "../escape", "a\\b", "~me", "", "   ", "bad\x00type", "..."],
)
def test_schema_note_identifier_rejects_a_type_that_is_not_one_file_name(note_type):
    """Anything that would nest a folder, escape schema/, or break a file name is refused."""
    with pytest.raises(ValueError, match="cannot name a file in schema/"):
        _schema_note_identifier(note_type)


@pytest.mark.asyncio
async def test_save_inferred_schema_never_shadows_a_schema(monkeypatch):
    """A type that already has a schema note is refused before anything is written."""

    async def existing_schema(**kwargs):
        return {"note_type": "person", "schema_found": True}

    async def write_never_runs(**kwargs):  # pragma: no cover - the refusal comes first
        raise AssertionError("bm_write must not run when a schema note already exists")

    from basic_memory.mcp import tools

    monkeypatch.setattr(tools, "bm_schema_diff", existing_schema)
    monkeypatch.setattr(tools, "bm_write", write_never_runs)

    with pytest.raises(Refusal) as refused:
        await _save_inferred_schema(INFERENCE_REPORT, project="demo", threshold=0.25)

    assert refused.value.code == "ALREADY_EXISTS"
    assert "note type 'person' already has a schema note" in refused.value.message


@pytest.mark.asyncio
async def test_save_inferred_schema_reraises_a_refusal_other_than_nothing_to_report(monkeypatch):
    """Only NOT_FOUND means "this type has no schema"; every other refusal still fails."""

    async def broken(**kwargs):
        raise refusal("INVALID_ARGUMENTS", "bad", output_format="json")

    from basic_memory.mcp import tools

    monkeypatch.setattr(tools, "bm_schema_diff", broken)

    with pytest.raises(Refusal) as refused:
        await _save_inferred_schema(INFERENCE_REPORT, project="demo", threshold=0.25)

    assert refused.value.code == "INVALID_ARGUMENTS"


def test_schema_routing_both_flags_error():
    """Schema commands exit with error when both --local and --cloud are specified."""
    result = runner.invoke(
        cli_app,
        ["schema", "validate", "person", "--local", "--cloud"],
    )

    assert result.exit_code == 1


def test_run_schema_tool_keeps_nothing_to_report_and_reraises_the_rest():
    """NOT_FOUND is "nothing to report" for the CLI; any other refusal still fails."""

    async def nothing() -> None:
        raise refusal("NOT_FOUND", "No schemas defined in this project", output_format="json")

    async def broken() -> None:
        raise refusal("INVALID_ARGUMENTS", "bad", output_format="json")

    assert run_schema_tool(nothing()) == {"error": "No schemas defined in this project"}
    with pytest.raises(Refusal):
        run_schema_tool(broken())
