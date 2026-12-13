"""Schema management CLI commands for Basic Memory.

Provides CLI access to schema validation, inference, and drift detection.
Registered as a subcommand group: `bm schema validate`, `bm schema infer`, `bm schema diff`.

Each command calls its schema MCP tool (bm_schema_validate, bm_schema_infer, bm_schema_diff) with output_format="json" and
renders the result as Rich tables.
"""

import json
from typing import Any, Annotated, Optional

import typer
from loguru import logger
from rich.console import Console
from rich.table import Table

from basic_memory.cli.app import app
from basic_memory.cli.commands.command_utils import project_or_default, run_schema_tool
from basic_memory.cli.commands.routing import force_routing, validate_routing_flags
from basic_memory.cli.markup import literal

# MCP tool functions are imported inside each command: importing
# basic_memory.mcp.tools loads the entire tool stack (fastmcp, mcp SDK,
# SQLAlchemy), which would slow every CLI invocation, including --help (#886).

console = Console()

# Where `bm schema infer --save` puts a schema note. The resolver never looks at the
# folder, only at `type: schema` and `entity`, so the directory is a convention.
SCHEMA_DIRECTORY = "schema"

schema_app = typer.Typer(help="Schema management commands")
app.add_typer(schema_app, name="schema")


def _schema_note_identifier(note_type: str) -> str:
    """The note path an inferred schema for `note_type` is saved at.

    A note type names one file, so a type that cannot be a file name directly under
    `schema/` is refused rather than turned into a nested folder or an escaped path.
    """
    # A type of only dots (".", "..", "...") is a relative-path token on some platforms.
    if (
        not note_type.strip()
        or set(note_type) == {"."}
        or any(character in note_type for character in ("/", "\\", "~"))
        or any(ord(character) < 32 for character in note_type)
    ):
        raise ValueError(
            f"note type {note_type!r} cannot name a file in {SCHEMA_DIRECTORY}/; "
            "it must be a single file name, with no folder and no control character"
        )
    return f"{SCHEMA_DIRECTORY}/{note_type}.md"


# --- Rendering helpers ---


def _render_validate_table(data: dict[str, Any]) -> None:
    """Render a validation report dict as a Rich table."""
    note_type = data.get("note_type")
    title_label = note_type or "all"

    table = Table(title=f"Schema Validation: {title_label}")
    table.add_column("Note", style="cyan")
    table.add_column("Status", justify="center")
    table.add_column("Warnings", justify="right")
    table.add_column("Errors", justify="right")

    for result in data.get("results", []):
        warnings = result.get("warnings", [])
        errors = result.get("errors", [])
        passed = result.get("passed", True)

        if passed and not warnings:
            status = "[green]pass[/green]"
        elif passed:
            status = "[yellow]warn[/yellow]"
        else:
            status = "[red]fail[/red]"

        table.add_row(
            result.get("note_identifier", ""),
            status,
            str(len(warnings)),
            str(len(errors)),
        )

    console.print(table)
    console.print(
        f"\nSummary: {data.get('valid_count', 0)}/{data.get('total_notes', 0)} valid, "
        f"{data.get('warning_count', 0)} warnings, {data.get('error_count', 0)} errors"
    )


def _render_infer_table(data: dict[str, Any]) -> None:
    """Render an inference report dict as a Rich table."""
    note_type = data.get("note_type", "")
    notes_analyzed = data.get("notes_analyzed", 0)
    suggested_required = data.get("suggested_required", [])
    suggested_optional = data.get("suggested_optional", [])

    console.print(
        f"\n[bold]Analyzing {notes_analyzed} notes with type: {literal(note_type)}...[/bold]\n"
    )

    table = Table(title="Field Frequencies")
    table.add_column("Field", style="cyan")
    table.add_column("Source")
    table.add_column("Count", justify="right")
    table.add_column("Percentage", justify="right")
    table.add_column("Suggested")

    for freq in data.get("field_frequencies", []):
        pct = f"{freq.get('percentage', 0):.0%}"
        name = freq.get("name", "")
        if name in suggested_required:
            suggested = "[green]required[/green]"
        elif name in suggested_optional:
            suggested = "[yellow]optional[/yellow]"
        else:
            suggested = "[dim]excluded[/dim]"

        table.add_row(
            name,
            freq.get("source", ""),
            str(freq.get("count", 0)),
            pct,
            suggested,
        )

    console.print(table)

    suggested_schema = data.get("suggested_schema", {})
    if suggested_schema:
        console.print("\n[bold]Suggested schema:[/bold]")
        console.print(json.dumps(suggested_schema, indent=2))


def _render_diff_output(data: dict[str, Any]) -> None:
    """Render a drift report dict as Rich output."""
    note_type = data.get("note_type", "")
    new_fields = data.get("new_fields", [])
    dropped_fields = data.get("dropped_fields", [])
    cardinality_changes = data.get("cardinality_changes", [])

    has_drift = new_fields or dropped_fields or cardinality_changes

    if not has_drift:
        console.print(f"[green]No drift detected for {literal(note_type)} schema.[/green]")
        return

    console.print(f"\n[bold]Schema drift detected for {literal(note_type)}:[/bold]\n")

    if new_fields:
        console.print("[green]+ New fields (common in notes, not in schema):[/green]")
        for f in new_fields:
            console.print(
                f"  + {literal(f['name'])}: {f.get('percentage', 0):.0%} of notes ({literal(f.get('source', ''))})"
            )

    if dropped_fields:
        console.print("[red]- Dropped fields (in schema, rare in notes):[/red]")
        for f in dropped_fields:
            console.print(
                f"  - {literal(f['name'])}: {f.get('percentage', 0):.0%} of notes ({literal(f.get('source', ''))})"
            )

    if cardinality_changes:
        console.print("[yellow]~ Cardinality changes:[/yellow]")
        for change in cardinality_changes:
            console.print(f"  ~ {literal(change)}")


# --- Saving an inferred schema ---


async def _save_inferred_schema(report: dict[str, Any], *, project: str, threshold: float) -> str:
    """Write an inference report as a schema note; return the path actually written.

    The note carries the same frontmatter contract the schema resolver and validate
    read (`type: schema`, `entity`, `version`, `schema`, `settings.validation`), so the
    YAML is serialized by the note-write machinery rather than built here.
    """
    # Deferred: loading the MCP tool stack at module import slows CLI startup (#886).
    from basic_memory.mcp.refusals import Refusal, refusal
    from basic_memory.mcp.tools import bm_schema_diff, bm_write

    # The report's type is already canonical (normalize_note_type), so `Person` and
    # `person` both save to one file.
    note_type = report["note_type"]
    identifier = _schema_note_identifier(note_type)

    # Trigger: the project already holds a schema note for this type.
    # Why: the resolver takes the oldest schema note for a type, so a second note is
    #      ignored — the save would report success and change nothing.
    # Outcome: refuse before writing, leaving the existing schema untouched.
    try:
        drift = await bm_schema_diff(note_type=note_type, project=project, output_format="json")
    except Refusal as refused:
        if refused.code != "NOT_FOUND":
            raise
        # NOT_FOUND here means "no schema for this type": _diff raises the same code
        # when the type has no notes, but the report we are saving analyzed some.
        drift = None
    if drift is not None:
        raise refusal(
            "ALREADY_EXISTS",
            f"note type '{note_type}' already has a schema note; nothing was written",
            output_format="text",
        )

    written = await bm_write(
        content=(
            f"# {note_type}\n\n"
            f"Inferred schema for `{note_type}` notes, from "
            f"{report['notes_analyzed']} notes at threshold {threshold:g}.\n"
        ),
        identifier=identifier,
        note_type="schema",
        metadata={
            "entity": note_type,
            "version": 1,
            "schema": report["suggested_schema"],
            "settings": {"validation": "warn"},
        },
        # Explicit, so a user's write_note_overwrite_default cannot turn this into a
        # replacement, and never expected_checksum, which would imply overwrite.
        overwrite=False,
        output_format="json",
        project=project,
        context=None,
    )
    # output_format="json" guarantees a dict return
    assert isinstance(written, dict)
    return str(written["file_path"])


# --- Commands ---


@schema_app.command()
def validate(
    target: Annotated[
        Optional[str],
        typer.Argument(help="Note path or note type to validate"),
    ] = None,
    project: Annotated[
        Optional[str],
        typer.Option(help="The project name."),
    ] = None,
    strict: bool = typer.Option(False, "--strict", help="Exit with error on validation failures"),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
    local: bool = typer.Option(
        False, "--local", help="Force local API routing (ignore cloud mode)"
    ),
    cloud: bool = typer.Option(False, "--cloud", help="Force cloud API routing"),
):
    """Validate notes against their schemas.

    TARGET can be a note path (e.g., people/ada-lovelace.md) or a note type
    (e.g., person). If omitted, validates all notes that have schemas.

    Use --json for machine-readable output.
    Use --strict to exit with error code 1 if any validation errors are found.
    Use --local to force local routing when cloud mode is enabled.
    Use --cloud to force cloud routing when cloud mode is disabled.
    """
    # Deferred: loading the MCP tool stack at module import slows CLI startup (#886).
    from basic_memory.mcp.tools import bm_schema_validate

    try:
        validate_routing_flags(local, cloud)
        project_name = project_or_default(project)

        # Heuristic: if target contains / or ., treat as identifier; otherwise as note type
        note_type, identifier = None, None
        if target:
            if "/" in target or "." in target:
                identifier = target
            else:
                note_type = target

        with force_routing(local=local, cloud=cloud):
            result = run_schema_tool(
                bm_schema_validate(
                    note_type=note_type,
                    identifier=identifier,
                    project=project_name,
                    output_format="json",
                )
            )

        # Handle error responses
        if isinstance(result, dict) and "error" in result:
            if json_output:
                print(json.dumps(result, indent=2, default=str))
            else:
                console.print(f"[yellow]{literal(result['error'])}[/yellow]")
            return

        # output_format="json" guarantees a dict return
        assert isinstance(result, dict)

        if json_output:
            print(json.dumps(result, indent=2, default=str))
        else:
            _render_validate_table(result)

        if strict and result.get("error_count", 0) > 0:
            raise typer.Exit(1)
    except ValueError as e:
        console.print(f"[red]Error: {literal(e)}[/red]")
        raise typer.Exit(1)
    except Exception as e:
        if not isinstance(e, typer.Exit):
            logger.error(f"Error during schema validate: {e}")
            typer.echo(f"Error during schema validate: {e}", err=True)
            raise typer.Exit(1)
        raise


@schema_app.command()
def infer(
    note_type: Annotated[
        str,
        typer.Argument(help="Note type to analyze (e.g., person, meeting)"),
    ],
    project: Annotated[
        Optional[str],
        typer.Option(help="The project name."),
    ] = None,
    threshold: float = typer.Option(
        0.25, "--threshold", help="Minimum frequency for optional fields (0-1)"
    ),
    save: bool = typer.Option(
        False, "--save", help="Save inferred schema to schema/ (never overwrites an existing one)"
    ),
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
    local: bool = typer.Option(
        False, "--local", help="Force local API routing (ignore cloud mode)"
    ),
    cloud: bool = typer.Option(False, "--cloud", help="Force cloud API routing"),
):
    """Infer schema from existing notes of a type.

    Analyzes all notes with the given type and suggests a Picoschema
    definition based on observation and relation frequency.

    Fields present in 95%+ of notes become required. Fields above the
    threshold (default 25%) become optional. Fields below threshold are excluded.

    Use --save to write the schema to schema/<type>.md; an existing schema is
    never overwritten, and a type that already has a schema note is refused.

    Use --json for machine-readable output.
    Use --local to force local routing when cloud mode is enabled.
    Use --cloud to force cloud routing when cloud mode is disabled.
    """
    # Deferred: loading the MCP tool stack at module import slows CLI startup (#886).
    from basic_memory.mcp.tools import bm_schema_infer

    try:
        validate_routing_flags(local, cloud)
        # Trigger: --save with a type that cannot name a file in schema/.
        # Why: refusing here keeps the command from calling any tool, so nothing is
        #      written and inferring such a type without --save still works.
        # Outcome: the command exits 1 naming the type.
        if save:
            _schema_note_identifier(note_type)
        project_name = project_or_default(project)

        with force_routing(local=local, cloud=cloud):
            result = run_schema_tool(
                bm_schema_infer(
                    note_type=note_type,
                    threshold=threshold,
                    project=project_name,
                    output_format="json",
                )
            )

        # Handle error responses
        if isinstance(result, dict) and "error" in result:
            if json_output:
                print(json.dumps(result, indent=2, default=str))
            else:
                console.print(f"[yellow]{literal(result['error'])}[/yellow]")
            return

        # output_format="json" guarantees a dict return
        assert isinstance(result, dict)

        if json_output:
            print(json.dumps(result, indent=2, default=str))
        else:
            _render_infer_table(result)

        if save:
            # Deferred: refusals and the cleanup wrapper load the MCP stack and DB (#886).
            from basic_memory.cli.commands.command_utils import run_with_cleanup
            from basic_memory.mcp.refusals import Refusal

            try:
                with force_routing(local=local, cloud=cloud):
                    saved_path = run_with_cleanup(
                        _save_inferred_schema(result, project=project_name, threshold=threshold)
                    )
            except Refusal as refused:
                # The refusal's message alone: its MCP "Try instead" hint is not shell advice.
                typer.echo(f"Schema not saved: {refused.message}", err=True)
                raise typer.Exit(1)
            if json_output:
                # stdout stays exactly the report, so a --json caller keeps parsing it.
                typer.echo(f"Saved schema to {saved_path}", err=True)
            else:
                console.print(f"\n[green]Saved schema to {literal(saved_path)}[/green]")
    except ValueError as e:
        console.print(f"[red]Error: {literal(e)}[/red]")
        raise typer.Exit(1)
    except Exception as e:
        if not isinstance(e, typer.Exit):
            logger.error(f"Error during schema infer: {e}")
            typer.echo(f"Error during schema infer: {e}", err=True)
            raise typer.Exit(1)
        raise


@schema_app.command()
def diff(
    note_type: Annotated[
        str,
        typer.Argument(help="Note type to check for drift"),
    ],
    project: Annotated[
        Optional[str],
        typer.Option(help="The project name."),
    ] = None,
    json_output: bool = typer.Option(False, "--json", help="Output in JSON format"),
    local: bool = typer.Option(
        False, "--local", help="Force local API routing (ignore cloud mode)"
    ),
    cloud: bool = typer.Option(False, "--cloud", help="Force cloud API routing"),
):
    """Show drift between schema and actual usage.

    Compares the existing schema definition against how notes of that type
    are actually structured. Identifies new fields,
    dropped fields, and cardinality changes.

    Use --json for machine-readable output.
    Use --local to force local routing when cloud mode is enabled.
    Use --cloud to force cloud routing when cloud mode is disabled.
    """
    # Deferred: loading the MCP tool stack at module import slows CLI startup (#886).
    from basic_memory.mcp.tools import bm_schema_diff

    try:
        validate_routing_flags(local, cloud)
        project_name = project_or_default(project)

        with force_routing(local=local, cloud=cloud):
            result = run_schema_tool(
                bm_schema_diff(
                    note_type=note_type,
                    project=project_name,
                    output_format="json",
                )
            )

        # Handle error responses
        if isinstance(result, dict) and "error" in result:
            if json_output:
                print(json.dumps(result, indent=2, default=str))
            else:
                console.print(f"[yellow]{literal(result['error'])}[/yellow]")
            return

        # output_format="json" guarantees a dict return
        assert isinstance(result, dict)

        if json_output:
            print(json.dumps(result, indent=2, default=str))
        else:
            _render_diff_output(result)
    except ValueError as e:
        console.print(f"[red]Error: {literal(e)}[/red]")
        raise typer.Exit(1)
    except Exception as e:
        if not isinstance(e, typer.Exit):
            logger.error(f"Error during schema diff: {e}")
            typer.echo(f"Error during schema diff: {e}", err=True)
            raise typer.Exit(1)
        raise
