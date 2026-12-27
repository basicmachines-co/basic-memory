"""Import command for basic-memory CLI to import Claude Code session transcripts."""

# PEP 563 lazy annotations keep heavy importer types out of module import (#886).
from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer
from loguru import logger
from rich.console import Console
from rich.panel import Panel

from basic_memory.cli.app import import_app
from basic_memory.cli.commands.command_utils import run_with_cleanup
from basic_memory.cli.commands.import_claude_conversations import get_importer_dependencies
from basic_memory.cli.markup import literal
from basic_memory.config import get_project_config

console = Console()


@import_app.command(name="claude-code")
def import_claude_code(
    source: Annotated[
        Path,
        typer.Argument(
            exists=True, help="A session .jsonl file, or a directory such as ~/.claude/projects."
        ),
    ],
    project: Annotated[str, typer.Option("--project", "-p", help="The project to import into.")],
    folder: Annotated[
        str, typer.Option(help="The folder to place the files in.")
    ] = "conversations",
):
    """Save Claude Code sessions as notes, one note per session.

    Only the text you and Claude wrote is saved. Images, tool calls, tool results,
    thinking, and subagents are left out.

    Messages are copied as written. A password or key pasted in a session will be
    in the note.

    Importing a session again replaces its note. Changes made to the note are lost.

    A session with unreadable lines is skipped to protect existing notes.
    A fork with no unique turns gets a note naming the source sessions.

    Import the whole directory at once. Messages shared by a resumed or forked
    session are saved once only when both sessions are imported together.

    After importing, run 'bm reindex --search --project <name>' to index the new files.
    """
    if not project:
        raise typer.BadParameter("Name the project to import into.", param_hint="--project")

    try:
        config = get_project_config(project)
        # Trigger: a cloud-only project is configured with an empty path.
        # Why: that resolves to the current directory, so private conversations
        #      would be written wherever the command happens to run.
        # Outcome: stop before writing anything.
        if not config.home.is_absolute():
            raise ValueError(f"Project '{config.name}' has no local directory")
        markdown_processor, file_service = run_with_cleanup(get_importer_dependencies(project))

        # Deferred: importer stack loads at import-command run time only (#886).
        from basic_memory.importers.claude_code_importer import (
            ClaudeCodeImporter,
            read_sessions,
            to_conversations,
        )

        importer = ClaudeCodeImporter(
            config.home, markdown_processor, file_service, project_name=config.name
        )
        console.print(
            f"\nImporting sessions from {literal(source)}...writing to "
            f"{literal(config.home / folder)}"
        )
        sessions = read_sessions(source)
        if lines := sum(session.unreadable_lines for session in sessions):
            console.print(
                f"[yellow]Skipped incomplete sessions with {lines} unreadable lines[/yellow]"
            )
        if not any(session.is_complete for session in sessions):
            raise ValueError(f"No readable Claude Code conversations in {source}")
        result = run_with_cleanup(importer.import_data(to_conversations(sessions), folder))
    except Exception as e:
        logger.error("Import failed")
        typer.echo(f"Error during import: {e}", err=True)
        raise typer.Exit(1)

    if not result.success:  # pragma: no cover
        typer.echo(f"Error during import: {result.error_message}", err=True)
        raise typer.Exit(1)

    console.print(
        Panel(
            f"[green]Import complete![/green]\n\n"
            f"Imported {result.conversations} sessions\n"
            f"Containing {result.messages} messages",
            expand=False,
        )
    )
    if files := sum(session.unreadable_files for session in sessions):
        console.print(f"[yellow]Skipped {files} unreadable files[/yellow]")

    console.print(f"\nRun 'bm reindex --search --project {literal(config.name)}' to index them.")
