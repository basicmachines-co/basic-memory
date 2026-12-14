"""Workspace billing reads for Basic Memory Cloud.

First slice of #3038: show what the Cloud already knows about a workspace's
credit usage, without changing anything.

- GET /billing/workspaces/{tenant_id}/usage -> usage

Auth, config lookup, and error handling reuse the shared `make_api_request()`
helper, matching the `shares.py` and `snapshot.py` command groups. The path
names the workspace, so the request needs no X-Workspace-ID routing header.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Optional
from uuid import UUID

import typer
from pydantic import TypeAdapter, ValidationError
from rich.console import Console
from rich.table import Table

from basic_memory.cli.commands.cloud.api_client import CloudAPIError, make_api_request
from basic_memory.cli.commands.cloud.schemas import (
    BillingUsageResponse,
    NotOnUsagePlanResponse,
    UsageComponent,
    UsagePendingResponse,
    UsagePlanResponse,
)
from basic_memory.cli.commands.command_utils import run_with_cleanup
from basic_memory.cli.markup import literal
from basic_memory.config import ConfigManager
from basic_memory.mcp.async_client import resolve_configured_workspace
from basic_memory.schemas.cloud import (
    format_workspace_choices,
    format_workspace_selection_choices,
    workspace_matches_identifier,
)

console = Console()

billing_app = typer.Typer(help="Show workspace billing and usage")

USAGE_RESPONSE = TypeAdapter(BillingUsageResponse)


def _is_uuid(value: str) -> bool:
    """Return True when value parses as a UUID in any standard textual form."""
    try:
        UUID(value)
    except ValueError:
        return False
    return True


async def _resolve_tenant_id(workspace: Optional[str]) -> str:
    """Resolve --workspace (or the configured default) to a workspace tenant UUID.

    Constraint: the billing route names the workspace by tenant UUID, while users
    pass slugs and display names everywhere else in the CLI. A UUID is forwarded
    verbatim with no workspace lookup; anything else costs one workspace listing.

    Trigger: no --workspace and no configured default workspace.
    Why: borrowing another workspace's numbers would be worse than saying nothing,
        so there is deliberately no fallback and no retry.
    Outcome: the command stops before any billing request is made.
    """
    resolved = resolve_configured_workspace(config=ConfigManager().config, workspace=workspace)
    if resolved is None:
        console.print(
            "[red]No workspace selected. Pass --workspace or run "
            "`bm cloud workspace set-default`.[/red]"
        )
        raise typer.Exit(1)

    if _is_uuid(resolved):
        return resolved

    # Deferred: get_available_workspaces pulls the MCP runtime, which must not
    # load at CLI startup (#886); only a slug/name lookup needs it.
    from basic_memory.mcp.project_context import get_available_workspaces

    workspaces = await get_available_workspaces()
    matches = [info for info in workspaces if workspace_matches_identifier(info, resolved)]

    if not matches:
        console.print(f"[red]Error: Workspace '{literal(resolved)}' not found[/red]")
        console.print(f"[dim]Available:\n{literal(format_workspace_choices(workspaces))}[/dim]")
        raise typer.Exit(1)

    if len(matches) > 1:
        console.print(
            f"[red]Error: Workspace '{literal(resolved)}' matches multiple workspaces.[/red]"
        )
        console.print(
            "[dim]Choose one of these matching workspaces by slug:\n"
            f"{literal(format_workspace_selection_choices(matches))}[/dim]"
        )
        raise typer.Exit(1)

    return matches[0].tenant_id


def _parse_usage(payload: Any) -> BillingUsageResponse:
    """Parse the kind-discriminated usage response, or explain the unknown shape."""
    kind = payload.get("kind") if isinstance(payload, dict) else None
    try:
        return USAGE_RESPONSE.validate_python(payload)
    except ValidationError:
        # Trigger: the Cloud answered with a kind this bm does not know, or with a
        # shape it cannot read (a newer Cloud, a proxy error page).
        # Why: guessing at a newer response would print wrong credit numbers.
        # Outcome: name the kind and stop, so the fix is an upgrade, not a retry.
        console.print(
            f"[red]Unrecognised billing response from Cloud "
            f"(kind={literal(kind if kind is not None else 'unknown')}); upgrade bm.[/red]"
        )
        raise typer.Exit(1)


def _print_api_error(error: CloudAPIError, tenant_id: str) -> None:
    """Explain a Cloud failure without echoing response bodies or credentials."""
    if error.status_code == 401:
        console.print(
            "[red]Authentication failed. Run `bm cloud login` or `bm cloud api-key save`.[/red]"
        )
        return
    if error.status_code == 403:
        # The Cloud restricts this route to billing managers. Name the workspace so
        # the user knows which one to ask about; never echo the response detail.
        console.print(
            "[red]Access denied: reading billing usage needs a billing manager role "
            f"in workspace {literal(tenant_id)}.[/red]"
        )
        return
    status = error.status_code if error.status_code is not None else "none"
    console.print(f"[red]Failed to read workspace usage (HTTP status: {literal(status)}).[/red]")


async def _fetch_usage(tenant_id: str) -> BillingUsageResponse:
    """Read the Cloud usage route for one tenant and parse it."""
    host_url = ConfigManager().config.cloud_host.rstrip("/")
    response = await make_api_request(
        method="GET",
        url=f"{host_url}/billing/workspaces/{tenant_id}/usage",
    )
    return _parse_usage(response.json())


def _read_usage(workspace: Optional[str]) -> BillingUsageResponse:
    """Resolve the workspace, then read its usage with exactly one GET."""
    try:
        tenant_id = run_with_cleanup(_resolve_tenant_id(workspace))
    except typer.Exit:
        raise
    except Exception as error:
        # Trigger: resolving a slug/name needs the workspace listing, and it failed:
        # no credential this run can use, the Cloud rejected the API key, or the
        # host was unreachable. `call_get` raises fastmcp ToolError for
        # HTTPStatusError and TransportError, so catching RuntimeError alone let a
        # rejected key escape as a traceback.
        # Why: falling back to another workspace would show the wrong tenant's
        # usage, so there is no fallback and no retry.
        # Outcome: report the reason and stop without touching the billing route.
        console.print(f"[red]Error: {literal(error)}[/red]")
        raise typer.Exit(1)

    try:
        return run_with_cleanup(_fetch_usage(tenant_id))
    except typer.Exit:
        raise
    except CloudAPIError as error:
        _print_api_error(error, tenant_id)
        raise typer.Exit(1)
    except Exception as error:  # pragma: no cover
        console.print(f"[red]Unexpected error: {literal(error)}[/red]")
        raise typer.Exit(1)


def _format_credits(value: Decimal) -> str:
    """Render a credit amount exactly, without scientific notation or thousands separators."""
    return format(value, "f")


def _format_moment(value: datetime) -> str:
    """Render a Cloud timestamp in its own offset, to the minute."""
    return value.isoformat(sep=" ", timespec="minutes")


def _format_day(value: date | None) -> str:
    """Render a calendar date, or '-' when the Cloud has not counted that far."""
    return value.isoformat() if value is not None else "-"


def _print_component_table(components: list[UsageComponent]) -> None:
    """Print the per-component credit breakdown, or say the period recorded nothing."""
    if not components:
        console.print("[dim]No usage recorded in this period[/dim]")
        return

    table = Table(title="Usage by component")
    table.add_column("Component", style="cyan")
    table.add_column("Credits", justify="right")
    for component in components:
        # Component names are server text: escape them or a name with brackets
        # crashes the command.
        table.add_row(literal(component.component), _format_credits(component.credits))
    console.print(table)


def _print_period(
    response: UsagePlanResponse | UsagePendingResponse,
) -> None:
    """Print the fields every on-usage-plan response carries."""
    console.print("[bold]Workspace billing[/bold]")
    console.print(f"Account kind: {literal(response.account_kind)}")
    # A trial has no plan name; show the account kind instead of inventing one.
    console.print(f"Plan: {literal(response.plan) if response.plan is not None else '-'}")
    console.print(
        f"Period: {_format_moment(response.period_start)} to {_format_moment(response.period_end)}"
    )
    console.print(f"Included credits: {response.included_credits}")


def _print_usage(response: BillingUsageResponse, *, show_components: bool) -> None:
    """Print one usage response for a person, in credits only.

    Trigger: `show_components` is set only by the `usage` subcommand.
    Why: bare `bm cloud billing` is the concise summary; the component table is
        the detail a caller asks for by naming `usage`.
    Outcome: the account/period/credit lines always print; the table is optional.
    """
    if isinstance(response, NotOnUsagePlanResponse):
        console.print("[bold]Workspace billing[/bold]")
        console.print(
            f"[yellow]This workspace is not on a usage plan: {literal(response.reason)}[/yellow]"
        )
        return

    _print_period(response)

    if isinstance(response, UsagePendingResponse):
        console.print(
            "[yellow]This period has not been counted yet, so there is no usage to show.[/yellow]"
        )
        return

    # Remaining is arithmetic on two credit fields, not a wallet balance: overage
    # is reported on its own line and never folded back into credits_used.
    remaining = max(Decimal(response.included_credits) - response.credits_used, Decimal(0))
    console.print(f"Credits used: {_format_credits(response.credits_used)}")
    console.print(f"Included credits remaining: {_format_credits(remaining)}")
    console.print(f"Overage credits: {_format_credits(response.overage_credits)}")
    console.print(f"Counted through: {_format_day(response.counted_through)}")
    console.print(f"Computed at: {_format_moment(response.computed_at)}")
    console.print("[dim]Figures are credits, not currency.[/dim]")

    if show_components:
        _print_component_table(list(response.components))


def _emit(response: BillingUsageResponse, *, json_output: bool, show_components: bool) -> None:
    """Print a usage response either as the raw Cloud JSON or for a person."""
    if json_output:
        # Echo the parsed model so the Cloud payload shape (and Decimal precision)
        # survives; do not reshape it for humans here.
        typer.echo(response.model_dump_json(indent=2))
        return

    _print_usage(response, show_components=show_components)


@billing_app.callback(invoke_without_command=True)
def billing(
    ctx: typer.Context,
    workspace: Optional[str] = typer.Option(
        None,
        "--workspace",
        help="Workspace slug, name, or tenant ID (defaults to the configured default workspace)",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Output the Cloud response as JSON",
    ),
) -> None:
    """Show this period's credit usage summary for one workspace.

    Reads the Cloud's existing usage numbers. It changes no plan, no spending
    limit, and no billing setting. `bm cloud billing usage` adds the
    per-component breakdown; `--json` prints the same Cloud payload for both.

    Examples:
      bm cloud billing
      bm cloud billing --workspace acme
      bm cloud billing --json
      bm cloud billing usage --workspace acme
    """
    # Trigger: a subcommand was named (`bm cloud billing usage ...`).
    # Why: the group callback runs for the subcommand too, and `usage` reads the
    #      route itself; reading it here would make every call a double GET.
    # Outcome: the group defers to the subcommand and issues no request of its own.
    if ctx.invoked_subcommand is not None:
        if workspace is not None or json_output:
            # Trigger: --workspace/--json placed before the subcommand name.
            # Why: Click parses group options before the subcommand and the
            #      subcommand has its own, so quietly ignoring these would read a
            #      different workspace than the one the user named.
            # Outcome: stop and show the form that selects the workspace.
            console.print(
                "[red]Put --workspace and --json after the subcommand: "
                "`bm cloud billing usage --workspace <workspace> --json`.[/red]"
            )
            raise typer.Exit(2)
        return

    _emit(_read_usage(workspace), json_output=json_output, show_components=False)


@billing_app.command("usage")
def usage(
    workspace: Optional[str] = typer.Option(
        None,
        "--workspace",
        help="Workspace slug, name, or tenant ID (defaults to the configured default workspace)",
    ),
    json_output: bool = typer.Option(
        False,
        "--json",
        help="Output the Cloud response as JSON",
    ),
) -> None:
    """Show this period's credit usage for one workspace, with the component breakdown.

    Reads the Cloud's existing usage numbers. It changes no plan, no spending
    limit, and no billing setting.

    Examples:
      bm cloud billing usage
      bm cloud billing usage --workspace acme
      bm cloud billing usage --workspace 11111111-1111-1111-1111-111111111111
      bm cloud billing usage --json
    """
    _emit(_read_usage(workspace), json_output=json_output, show_components=True)
