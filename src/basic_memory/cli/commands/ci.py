"""GitHub CI project update commands."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Annotated, Any, Optional, cast

import typer
from pydantic import ValidationError
from rich.console import Console

from basic_memory.ci.project_updates import (
    DEFAULT_CONFIG_PATH,
    DEFAULT_GITHUB_API_URL,
    DEFAULT_PROMPT_PATH,
    DEFAULT_SOUL_PATH,
    DEFAULT_SYNTHESIS_MODEL,
    DEFAULT_WORKFLOW_PATH,
    AgentSynthesis,
    GitHubApi,
    ProjectUpdateConfig,
    ProjectUpdateContext,
    ProjectUpdateNote,
    build_project_update_note,
    collect_project_update_context,
    detect_github_repo,
    fetch_pull_request_context,
    fetch_workflow_run_context,
    load_project_update_config,
    render_agent_synthesis_schema,
    render_capture_prompt,
    render_soul_template,
    render_workflow,
    schema_seed_specs,
    write_project_update_config,
)
from basic_memory.cli.app import app
from basic_memory.cli.commands.command_utils import run_with_cleanup
from basic_memory.cli.commands.routing import force_routing, validate_routing_flags
from basic_memory.cli.markup import literal
from basic_memory.config import ConfigManager

# MCP tool functions are imported inside the async helpers below: importing
# basic_memory.mcp.tools loads the entire tool stack (fastmcp, mcp SDK,
# SQLAlchemy), which would slow every CLI invocation, including --help (#886).


console = Console()
ci_app = typer.Typer(help="Capture GitHub delivery moments into Basic Memory")
app.add_typer(ci_app, name="ci")


@ci_app.command()
def setup(
    project: Annotated[str, typer.Option(help="Basic Memory project for project updates")],
    repo_root: Annotated[
        Path,
        typer.Option("--repo-root", help="GitHub repository root to configure"),
    ] = Path("."),
    project_id: Annotated[
        Optional[str],
        typer.Option("--project-id", help="Basic Memory project external_id"),
    ] = None,
    workspace: Annotated[
        Optional[str],
        typer.Option("--workspace", help="Cloud workspace slug for generated config"),
    ] = None,
    deploy_workflow: Annotated[
        Optional[list[str]],
        typer.Option("--deploy-workflow", help="Production deploy workflow name"),
    ] = None,
    environment: Annotated[
        Optional[list[str]],
        typer.Option("--environment", help="Production environment name"),
    ] = None,
    force: bool = typer.Option(False, "--force", help="Overwrite generated Auto BM files"),
    yes: bool = typer.Option(False, "--yes", help="Skip confirmation prompts"),
    local: bool = typer.Option(False, "--local", help="Force local API routing for schema seeding"),
    cloud: bool = typer.Option(False, "--cloud", help="Force cloud API routing for schema seeding"),
    refresh_schemas: bool = typer.Option(
        False,
        "--refresh-schemas",
        "--update-schemas",
        "--refresh",
        "--update",
        help="Update existing Auto BM schema notes instead of only seeding missing ones",
    ),
) -> None:
    """Install the GitHub Actions workflow and seed project update schemas."""
    try:
        validate_routing_flags(local, cloud)
        repo_root = repo_root.resolve()
        owner, repo = detect_github_repo(repo_root)
        config = ProjectUpdateConfig(
            project=project,
            project_id=project_id,
            workspace=workspace,
            deploy_workflows=deploy_workflow or ["Deploy Production"],
            production_environments=environment or ["production"],
        )

        if not yes:
            confirmed = typer.confirm(
                f"Install Auto BM for {owner}/{repo} and write updates to {project}?"
            )
            if not confirmed:
                raise typer.Exit(1)

        wrote_generated_files = _write_generated_files(
            repo_root,
            config,
            force=force,
            preserve_existing=refresh_schemas,
        )

        with force_routing(local=local, cloud=cloud):
            seeded = run_with_cleanup(
                seed_project_update_schemas(
                    project=project,
                    project_id=project_id,
                    workspace=workspace,
                    refresh=refresh_schemas,
                )
            )

        if wrote_generated_files:
            console.print("[green]Auto BM GitHub workflow installed[/green]")
        else:
            console.print(
                "[yellow]Auto BM GitHub workflow already exists; generated files unchanged[/yellow]"
            )
        console.print(f"Repository: {literal(owner)}/{literal(repo)}")
        console.print(f"Project: {literal(project)}")
        if seeded:
            verb = "Updated" if refresh_schemas else "Seeded"
            console.print(f"{verb} schemas: {literal(', '.join(seeded))}")
        else:
            console.print("Schema notes already exist; nothing seeded")
        console.print("\nAdd these GitHub secrets before enabling the workflow:")
        console.print("- OPENAI_API_KEY")
        console.print("- BASIC_MEMORY_API_KEY")
    except ValueError as exc:
        console.print(f"[red]{literal(exc)}[/red]")
        raise typer.Exit(1) from exc


@ci_app.command()
def collect(
    output: Annotated[
        Path,
        typer.Option("--output", help="Where to write ProjectUpdateContext JSON"),
    ],
    config_path: Annotated[
        Path,
        typer.Option("--config", help="Auto BM repository config path"),
    ] = Path(DEFAULT_CONFIG_PATH),
    event_name: Annotated[
        Optional[str],
        typer.Option("--event-name", help="GitHub event name; defaults to GITHUB_EVENT_NAME"),
    ] = None,
    event_path: Annotated[
        Optional[Path],
        typer.Option("--event-path", help="GitHub event payload; defaults to GITHUB_EVENT_PATH"),
    ] = None,
    repo: Annotated[
        Optional[str],
        typer.Option(
            "--repo", help="owner/name: read the event from the GitHub API, not a payload"
        ),
    ] = None,
    pr_number: Annotated[
        Optional[int],
        typer.Option("--pr", help="With --repo: the merged pull request number"),
    ] = None,
    workflow_run_id: Annotated[
        Optional[int],
        typer.Option("--workflow-run", help="With --repo: the deploy workflow run ID"),
    ] = None,
    api_url: Annotated[
        Optional[str],
        typer.Option(
            "--api-url",
            help=f"GitHub API base URL; defaults to GITHUB_API_URL, then {DEFAULT_GITHUB_API_URL}",
        ),
    ] = None,
) -> None:
    """Normalize a GitHub event into project update context JSON.

    In GitHub Actions it reads the event payload. Anywhere else, pass --repo with
    --pr or --workflow-run and a token in GITHUB_TOKEN (or GH_TOKEN).
    """
    try:
        config = load_project_update_config(config_path)
        api = _github_api(api_url)

        # Trigger: --repo names the event instead of an Actions payload.
        # Why: devbox runs and local reruns have no GITHUB_EVENT_PATH.
        # Outcome: the same context, built from GitHub API responses.
        if repo is not None:
            context = _collect_from_api(
                repo=repo,
                pr_number=pr_number,
                workflow_run_id=workflow_run_id,
                config=config,
                api=api,
            )
        else:
            if pr_number is not None or workflow_run_id is not None:
                raise ValueError("--pr and --workflow-run need --repo owner/name.")
            effective_event_name = event_name or os.environ.get("GITHUB_EVENT_NAME")
            if not effective_event_name:
                raise ValueError("Missing event name. Pass --event-name or set GITHUB_EVENT_NAME.")

            event_path_value = event_path or (
                Path(os.environ["GITHUB_EVENT_PATH"])
                if os.environ.get("GITHUB_EVENT_PATH")
                else None
            )
            if event_path_value is None:
                raise ValueError(
                    "Missing event payload. Pass --event-path or set GITHUB_EVENT_PATH."
                )
            context = collect_project_update_context(
                event_name=effective_event_name,
                event_path=event_path_value,
                config=config,
                api=api,
            )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(context.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        _write_github_output("eligible", str(context.eligible).lower())
        _write_github_output("skip_reason", context.skip_reason or "")
        console.print(f"Wrote project update context to {literal(output)}")
        if not context.eligible:
            console.print(f"Skipped: {literal(context.skip_reason)}")
    except ValueError as exc:
        console.print(f"[red]{literal(exc)}[/red]")
        raise typer.Exit(1) from exc


@ci_app.command()
def synthesize(
    context_path: Annotated[
        Path,
        typer.Option("--context", help="ProjectUpdateContext JSON from bm ci collect"),
    ],
    output: Annotated[
        Path,
        typer.Option("--out", help="Where to write AgentSynthesis JSON for bm ci publish"),
    ],
    model: Annotated[
        str,
        typer.Option("--model", help="Pydantic AI model name, provider:model"),
    ] = DEFAULT_SYNTHESIS_MODEL,
    base_url: Annotated[
        Optional[str],
        typer.Option("--base-url", help="Model API base URL, for a gateway"),
    ] = None,
    soul_path: Annotated[
        Optional[Path],
        typer.Option("--soul", help="Repository voice guide (SOUL.md) to shape the tone"),
    ] = None,
) -> None:
    """Write the project update synthesis with a Pydantic AI agent.

    The agent gets the context and nothing else: no tools, no Basic Memory
    credentials. The model's API key comes from its provider's environment
    variable (ANTHROPIC_API_KEY for the default model).
    """
    # Deferred: pydantic-ai is the optional basic-memory[pydantic-ai] extra, and
    # importing it at module load would slow every CLI invocation (#886).
    try:
        from basic_memory.ci.synthesis import synthesis_model, synthesize_project_update
    except ImportError as exc:
        console.print(
            "[red]bm ci synthesize needs the pydantic-ai extra: "
            "pip install 'basic-memory[pydantic-ai]'[/red]"
        )
        raise typer.Exit(1) from exc

    try:
        context = ProjectUpdateContext.model_validate(_read_json(context_path))
        if not context.eligible:
            console.print(f"Auto BM skipped: {literal(context.skip_reason)}")
            return
        soul = soul_path.read_text(encoding="utf-8") if soul_path is not None else None
        synthesis = asyncio.run(
            synthesize_project_update(context, model=synthesis_model(model, base_url), soul=soul)
        )
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(
            json.dumps(synthesis.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        console.print(f"Wrote agent synthesis to {literal(output)}")
    except (ValueError, ValidationError, OSError) as exc:
        console.print(f"[red]{literal(exc)}[/red]")
        raise typer.Exit(1) from exc


@ci_app.command("agent-schema")
def agent_schema(
    output: Annotated[
        Path,
        typer.Option("--output", help="Where to write the temporary AgentSynthesis schema"),
    ],
) -> None:
    """Write the temporary Codex structured-output schema."""
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_agent_synthesis_schema(), encoding="utf-8")
    console.print(f"Wrote agent synthesis schema to {literal(output)}")


@ci_app.command()
def publish(
    context_path: Annotated[
        Path,
        typer.Option("--context", help="ProjectUpdateContext JSON from bm ci collect"),
    ],
    synthesis_path: Annotated[
        Path,
        typer.Option("--synthesis", help="AgentSynthesis JSON from bm ci synthesize or Codex"),
    ],
    config_path: Annotated[
        Path,
        typer.Option("--config", help="Auto BM repository config path"),
    ] = Path(DEFAULT_CONFIG_PATH),
    local: bool = typer.Option(
        False, "--local", help="Force local API routing (ignore cloud mode)"
    ),
    cloud: bool = typer.Option(False, "--cloud", help="Force cloud API routing"),
    delivers: Annotated[
        Optional[str],
        typer.Option("--delivers", help="Permalink of the task note this work delivered"),
    ] = None,
) -> None:
    """Publish an agent synthesis as an idempotent Basic Memory project update."""
    try:
        validate_routing_flags(local, cloud)
        config = load_project_update_config(config_path)
        context = ProjectUpdateContext.model_validate(_read_json(context_path))
        if not context.eligible:
            console.print(f"Auto BM skipped: {literal(context.skip_reason)}")
            return

        synthesis = AgentSynthesis.model_validate(_read_json(synthesis_path))
        note = build_project_update_note(
            context=context, synthesis=synthesis, config=config, delivers=delivers
        )

        with force_routing(local=local, cloud=cloud):
            result = run_with_cleanup(
                publish_project_update_note(config=config, context=context, note=note)
            )

        console.print(json.dumps(result, indent=2, sort_keys=True, default=str))
    except (ValueError, ValidationError) as exc:
        console.print(f"[red]{literal(exc)}[/red]")
        raise typer.Exit(1) from exc


async def seed_project_update_schemas(
    *,
    project: str | None,
    project_id: str | None = None,
    workspace: str | None = None,
    refresh: bool = False,
) -> list[str]:
    """Seed Auto BM schema notes without overwriting customized schemas."""
    # Deferred: loading the MCP tool stack at module import slows CLI startup (#886).
    from basic_memory.mcp.tools import bm_search, bm_write

    seeded: list[str] = []
    routed_project = _routed_project(project=project, project_id=project_id, workspace=workspace)
    for spec in schema_seed_specs():
        existing = await bm_search(
            filters={"type": "schema", "entity": spec.entity},
            page_size=1,
            output_format="json",
            project=routed_project,
            context=None,
        )
        existing_results = _search_results(existing)
        if existing_results and not refresh:
            continue

        title, directory = _note_write_target(
            existing,
            default_title=spec.title,
            default_directory="schemas",
        )

        await bm_write(
            content=spec.content,
            title=title,
            directory=directory,
            note_type="schema",
            metadata=spec.metadata,
            overwrite=bool(existing_results) and refresh,
            output_format="json",
            project=routed_project,
            context=None,
        )
        seeded.append(spec.entity)
    return seeded


async def publish_project_update_note(
    *,
    config: ProjectUpdateConfig,
    context: ProjectUpdateContext,
    note: ProjectUpdateNote,
) -> dict[str, Any]:
    """Search by idempotency key and then upsert the deterministic note path."""
    # Deferred: loading the MCP tool stack at module import slows CLI startup (#886).
    from basic_memory.mcp.tools import bm_search, bm_write

    routed_project = _routed_project(
        project=config.project,
        project_id=config.project_id,
        workspace=config.workspace,
    )
    existing = await bm_search(
        filters={"type": "project_update", "idempotency_key": context.idempotency_key},
        page_size=1,
        output_format="json",
        project=routed_project,
        context=None,
    )
    title, directory = _note_write_target(
        existing, default_title=note.title, default_directory=note.directory
    )
    result = await bm_write(
        content=note.content,
        title=title,
        directory=directory,
        note_type="project_update",
        tags=note.tags,
        metadata=note.metadata,
        overwrite=True,
        output_format="json",
        project=routed_project,
        context=None,
    )
    if isinstance(result, dict):
        return result
    return {"result": result}


def _note_write_target(
    search_payload: object,
    *,
    default_title: str,
    default_directory: str,
) -> tuple[str, str]:
    """Use an existing idempotency match's path when one exists."""
    results = _search_results(search_payload)
    if not results:
        return default_title, default_directory

    match = results[0]
    if not isinstance(match, dict):
        return default_title, default_directory

    raw_title = match.get("title")
    title = raw_title if isinstance(raw_title, str) else default_title
    file_path = match.get("file_path")
    if isinstance(file_path, str) and file_path.strip():
        parent = Path(file_path).parent.as_posix()
        directory = "" if parent == "." else parent
        return title, directory

    return title, default_directory


def _write_generated_files(
    repo_root: Path,
    config: ProjectUpdateConfig,
    *,
    force: bool,
    preserve_existing: bool = False,
) -> bool:
    files = {
        repo_root / DEFAULT_WORKFLOW_PATH: render_workflow(config),
        repo_root / DEFAULT_PROMPT_PATH: render_capture_prompt(),
        repo_root / DEFAULT_SOUL_PATH: render_soul_template(),
    }
    config_path = repo_root / DEFAULT_CONFIG_PATH
    targets = [*files, config_path]
    if preserve_existing and not force and any(path.exists() for path in targets):
        return False

    _validate_generated_targets(targets, force=force)
    for path, content in files.items():
        _write_generated_file(path, content, force=force)
    write_project_update_config(config_path, config)
    return True


def _validate_generated_targets(paths: list[Path], *, force: bool) -> None:
    if force:
        return
    for path in paths:
        if path.exists():
            raise ValueError(f"{path} already exists; pass --force to overwrite")


def _write_generated_file(path: Path, content: str, *, force: bool) -> None:
    if path.exists() and not force:
        raise ValueError(f"{path} already exists; pass --force to overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _github_api(api_url: str | None) -> GitHubApi | None:
    """The GitHub API client the environment allows, or None without a token."""
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        return None
    base_url = api_url or os.environ.get("GITHUB_API_URL") or DEFAULT_GITHUB_API_URL
    return GitHubApi(token=token, base_url=base_url)


def _collect_from_api(
    *,
    repo: str,
    pr_number: int | None,
    workflow_run_id: int | None,
    config: ProjectUpdateConfig,
    api: GitHubApi | None,
) -> ProjectUpdateContext:
    if api is None:
        raise ValueError("--repo reads the GitHub API: set GITHUB_TOKEN or GH_TOKEN.")
    if pr_number is not None and workflow_run_id is None:
        return fetch_pull_request_context(repo=repo, pr_number=pr_number, api=api)
    if workflow_run_id is not None and pr_number is None:
        return fetch_workflow_run_context(repo=repo, run_id=workflow_run_id, config=config, api=api)
    raise ValueError("With --repo, pass exactly one of --pr or --workflow-run.")


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ValueError(f"JSON file not found: {path}") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{path} must contain a JSON object")
    return payload


def _write_github_output(key: str, value: str) -> None:
    output_path = os.environ.get("GITHUB_OUTPUT")
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as handle:
        handle.write(f"{key}={value}\n")


def _routed_project(
    *,
    project: str | None,
    project_id: str | None,
    workspace: str | None,
) -> str:
    """Return the one project route the bm_* tools take: id, workspace/project, or name."""
    if project_id:
        return project_id
    if project and workspace and "/" not in project:
        return f"{workspace.strip('/')}/{project}"
    route = project or ConfigManager().config.default_project
    if route is None:
        raise ValueError("No project is configured; set `project` in the CI config.")
    return route


def _search_results(payload: object) -> list[Any]:
    if isinstance(payload, dict):
        payload_dict = cast(dict[str, Any], payload)
        results = payload_dict.get("results")
        if isinstance(results, list):
            return results
        nested = payload_dict.get("result")
        if isinstance(nested, dict) and isinstance(nested.get("results"), list):
            return nested["results"]
    return []
