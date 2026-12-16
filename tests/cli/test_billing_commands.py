"""Tests for the `bm cloud billing` commands (first slice of #3038).

Every test runs the CLI with the Cloud HTTP call, the config, and the workspace
listing stubbed: no real account, credential, or network is involved.
"""

import json
import re
from unittest.mock import Mock, patch

import pytest
from fastmcp.exceptions import ToolError
from typer.testing import CliRunner

from basic_memory.cli.app import app
from basic_memory.cli.commands.cloud.api_client import CloudAPIError
from basic_memory.schemas.cloud import WorkspaceInfo

# Real workspace/tenant UUIDs are forwarded verbatim; the billing route names the
# workspace in its path, so the URL carries this UUID and no X-Workspace-ID header.
TENANT_UUID = "5ccbae40-ca03-43a2-b23d-9931eb130e22"
OTHER_TENANT_UUID = "7d5a5d33-9f9e-4b3c-8d2f-1a2b3c4d5e6f"
CLOUD_HOST = "https://cloud.example.com"
API_KEY = "bmc_supersecretvalue"

USAGE_PLAN_RESPONSE = {
    "kind": "usage_plan",
    "account_kind": "team",
    "plan": "team-usage",
    "period_start": "2026-12-01T00:00:00Z",
    "period_end": "2027-01-01T00:00:00Z",
    "included_credits": 500,
    "credits_used": "12.5",
    "overage_credits": "0",
    "counted_through": "2026-12-13",
    "computed_at": "2026-12-13T12:00:00Z",
    "components": [
        {"component": "indexing", "credits": "10"},
        {"component": "embeddings", "credits": "2.5"},
    ],
}


def _workspace(slug: str, tenant_id: str, name: str, workspace_type: str = "organization"):
    """Build a WorkspaceInfo for workspace-resolution tests."""
    return WorkspaceInfo(
        tenant_id=tenant_id,
        workspace_type=workspace_type,
        slug=slug,
        name=name,
        role="owner",
        is_default=False,
    )


def _mock_config_manager(default_workspace: str | None = None) -> Mock:
    """Config stand-in: a fixed cloud host and an explicit default workspace."""
    mock_config = Mock()
    mock_config.cloud_host = CLOUD_HOST
    mock_config.default_workspace = default_workspace
    mock_config.cloud_api_key = API_KEY
    mock_config_manager = Mock()
    mock_config_manager.config = mock_config
    return mock_config_manager


def _invoke(
    args: list[str],
    *,
    payload=None,
    default_workspace: str | None = TENANT_UUID,
    workspaces=None,
    api_error: Exception | None = None,
):
    """Run `bm cloud billing ...` with the Cloud call and workspace list stubbed.

    The configured default workspace is the test tenant UUID unless a test passes
    its own value, so a plain `usage` run needs no --workspace.

    Returns the CliRunner result plus what the command actually sent, so tests can
    assert both the printed output and the request (URL, method, absence of one).
    """
    captured: dict[str, object] = {}
    requested: list[str] = []
    response = Mock()
    response.status_code = 200
    if isinstance(payload, ValueError):
        response.json.side_effect = payload
    else:
        response.json.return_value = payload

    async def fake_api_request(method, url, **kwargs):
        captured["method"] = method
        captured["url"] = url
        captured["kwargs"] = kwargs
        # Every call is recorded, so a command that reads the route twice fails
        # its assertion instead of hiding behind the last URL it sent.
        requested.append(url)
        captured["requests"] = requested
        if api_error is not None:
            raise api_error
        return response

    async def fake_get_available_workspaces(context=None, *, identity=None):
        captured["lookup"] = True
        if isinstance(workspaces, Exception):
            raise workspaces
        return workspaces or []

    with (
        patch(
            "basic_memory.cli.commands.cloud.billing.make_api_request",
            side_effect=fake_api_request,
        ),
        patch(
            "basic_memory.cli.commands.cloud.billing.ConfigManager",
            return_value=_mock_config_manager(default_workspace),
        ),
        patch(
            "basic_memory.mcp.project_context.get_available_workspaces",
            side_effect=fake_get_available_workspaces,
        ),
    ):
        result = CliRunner().invoke(app, ["cloud", "billing", *args])

    return result, captured


def _usage_url(tenant_id: str = TENANT_UUID) -> str:
    """The Cloud route the command must call: /billing, with no /api prefix."""
    return f"{CLOUD_HOST}/billing/workspaces/{tenant_id}/usage"


def _plain(text: str) -> str:
    """Strip console styling so assertions read against the words alone.

    Rich emits escape sequences for styled output (``[dim]`` survives even
    NO_COLOR), which would otherwise split the phrases these tests look for.
    """
    return " ".join(re.sub(r"\x1b\[[0-9;]*m", "", text).split())


class TestBillingUsageOutput:
    """Human output for each kind the Cloud can answer with."""

    def test_usage_plan_prints_credits_and_components(self):
        result, captured = _invoke(["usage"], payload=USAGE_PLAN_RESPONSE)

        assert result.exit_code == 0
        assert captured["method"] == "GET"
        assert captured["url"] == _usage_url()
        # One command is one read: the group callback must not repeat the call.
        assert captured["requests"] == [_usage_url()]
        # The path names the workspace, so the request carries no routing header.
        assert captured["kwargs"] == {}
        # Credits are never rendered as currency.
        assert "$" not in _plain(result.stdout)

        assert "Account kind: team" in _plain(result.stdout)
        assert "Plan: team-usage" in _plain(result.stdout)
        assert "Period: 2026-12-01 00:00+00:00 to 2027-01-01 00:00+00:00" in _plain(result.stdout)
        assert "Included credits: 500" in _plain(result.stdout)
        assert "Credits used: 12.5" in _plain(result.stdout)
        assert "Included credits remaining: 487.5" in _plain(result.stdout)
        assert "Overage credits: 0" in _plain(result.stdout)
        assert "Counted through: 2026-12-13" in _plain(result.stdout)
        assert "Computed at: 2026-12-13 12:00+00:00" in _plain(result.stdout)
        assert "credits, not currency" in _plain(result.stdout)

        assert "Usage by component" in _plain(result.stdout)
        assert "indexing" in _plain(result.stdout)
        assert "10" in _plain(result.stdout)
        assert "embeddings" in _plain(result.stdout)
        assert "2.5" in _plain(result.stdout)

    def test_usage_plan_zero_usage_and_overage(self):
        """Zero usage renders as 0, overage stays on its own line, no components."""
        result, _ = _invoke(
            ["usage"],
            payload={
                "kind": "usage_plan",
                "account_kind": "personal",
                "plan": "solo-usage",
                "period_start": "2026-12-01T00:00:00Z",
                "period_end": "2027-01-01T00:00:00Z",
                "included_credits": 100,
                "credits_used": "0",
                "overage_credits": "3.75",
                "counted_through": None,
                "computed_at": "2026-12-13T12:00:00Z",
                "components": [],
            },
        )

        assert result.exit_code == 0
        assert "Credits used: 0" in _plain(result.stdout)
        assert "Included credits remaining: 100" in _plain(result.stdout)
        assert "Overage credits: 3.75" in _plain(result.stdout)
        # Overage is never added into credits used.
        assert "Credits used: 3.75" not in _plain(result.stdout)
        assert "Counted through: -" in _plain(result.stdout)
        assert "No usage recorded in this period" in _plain(result.stdout)

    def test_usage_plan_remaining_never_goes_negative(self):
        """Used credits beyond the included amount floor remaining at zero."""
        payload = dict(
            USAGE_PLAN_RESPONSE, included_credits=10, credits_used="25", overage_credits="15"
        )

        result, _ = _invoke(["usage"], payload=payload)

        assert result.exit_code == 0
        assert "Included credits remaining: 0" in _plain(result.stdout)
        assert "Overage credits: 15" in _plain(result.stdout)

    def test_trial_without_plan_prints_dash_not_a_guessed_plan(self):
        """A trial has no plan name; the account kind says so instead."""
        payload = dict(USAGE_PLAN_RESPONSE, account_kind="trial", plan=None)

        result, _ = _invoke(["usage"], payload=payload)

        assert result.exit_code == 0
        assert "Account kind: trial" in _plain(result.stdout)
        assert "Plan: -" in _plain(result.stdout)
        assert "Trial" not in _plain(result.stdout).replace("trial", "")

    def test_usage_pending_prints_included_credits_without_usage(self):
        result, captured = _invoke(
            ["usage"],
            payload={
                "kind": "usage_pending",
                "account_kind": "team",
                "plan": "team-usage",
                "period_start": "2026-12-01T00:00:00Z",
                "period_end": "2027-01-01T00:00:00Z",
                "included_credits": 250,
            },
        )

        assert result.exit_code == 0
        assert captured["url"] == _usage_url()
        assert "Included credits: 250" in _plain(result.stdout)
        assert "has not been counted yet" in _plain(result.stdout)
        # No usage numbers exist yet, so none are invented.
        assert "Credits used" not in _plain(result.stdout)
        assert "Usage by component" not in _plain(result.stdout)

    def test_not_on_usage_plan_prints_the_cloud_reason(self):
        result, _ = _invoke(
            ["usage"],
            payload={"kind": "not_on_usage_plan", "reason": "Workspace bills by seats"},
        )

        assert result.exit_code == 0
        assert "not on a usage plan" in _plain(result.stdout)
        assert "Workspace bills by seats" in _plain(result.stdout)
        assert "Included credits" not in _plain(result.stdout)

    def test_not_on_usage_plan_reason_is_escaped_for_rich(self):
        """Server text with markup brackets must not crash or restyle the line."""
        result, _ = _invoke(
            ["usage"],
            payload={"kind": "not_on_usage_plan", "reason": "seats[/bold] at [x]"},
        )

        assert result.exit_code == 0
        assert "seats[/bold] at [x]" in _plain(result.stdout)


class TestBillingUsageJson:
    """`--json` preserves the Cloud payload shape for each kind."""

    def test_json_usage_plan_keeps_decimal_strings(self):
        result, _ = _invoke(["usage", "--json"], payload=USAGE_PLAN_RESPONSE)

        assert result.exit_code == 0
        data = json.loads(result.stdout)
        assert data["kind"] == "usage_plan"
        # Pydantic v2 serialises Decimal as a JSON string: precision survives.
        assert data["credits_used"] == "12.5"
        assert data["overage_credits"] == "0"
        assert data["included_credits"] == 500
        assert data["components"] == [
            {"component": "indexing", "credits": "10"},
            {"component": "embeddings", "credits": "2.5"},
        ]
        # JSON output is the payload, not the human rendering.
        assert "credits, not currency" not in _plain(result.stdout)

    def test_json_usage_pending(self):
        result, _ = _invoke(
            ["usage", "--json"],
            payload={
                "kind": "usage_pending",
                "account_kind": "team",
                "plan": None,
                "period_start": "2026-12-01T00:00:00Z",
                "period_end": "2027-01-01T00:00:00Z",
                "included_credits": 250,
            },
        )

        assert result.exit_code == 0
        assert json.loads(result.stdout) == {
            "kind": "usage_pending",
            "account_kind": "team",
            "plan": None,
            "period_start": "2026-12-01T00:00:00Z",
            "period_end": "2027-01-01T00:00:00Z",
            "included_credits": 250,
        }

    def test_json_not_on_usage_plan(self):
        result, _ = _invoke(
            ["usage", "--json"],
            payload={"kind": "not_on_usage_plan", "reason": "No usage plan"},
        )

        assert result.exit_code == 0
        assert json.loads(result.stdout) == {
            "kind": "not_on_usage_plan",
            "reason": "No usage plan",
        }


class TestBillingUsageWorkspaceChoice:
    """--workspace resolution, with no automatic fallback."""

    def test_slug_resolves_to_tenant_uuid_in_the_url(self):
        result, captured = _invoke(
            ["usage", "--workspace", "acme"],
            payload=USAGE_PLAN_RESPONSE,
            workspaces=[_workspace("acme", TENANT_UUID, "Acme")],
        )

        assert result.exit_code == 0
        assert captured["lookup"] is True
        assert captured["url"] == _usage_url()

    def test_display_name_resolves_to_tenant_uuid(self):
        result, captured = _invoke(
            ["usage", "--workspace", "Acme Team"],
            payload=USAGE_PLAN_RESPONSE,
            workspaces=[_workspace("acme", TENANT_UUID, "Acme Team")],
        )

        assert result.exit_code == 0
        assert captured["url"] == _usage_url()

    def test_uuid_is_forwarded_without_a_workspace_lookup(self):
        result, captured = _invoke(
            ["usage", "--workspace", TENANT_UUID],
            payload=USAGE_PLAN_RESPONSE,
            workspaces=[_workspace("acme", OTHER_TENANT_UUID, "Acme")],
        )

        assert result.exit_code == 0
        assert captured["url"] == _usage_url()
        assert "lookup" not in captured

    def test_default_workspace_slug_is_resolved(self):
        result, captured = _invoke(
            ["usage"],
            payload=USAGE_PLAN_RESPONSE,
            default_workspace="acme",
            workspaces=[_workspace("acme", TENANT_UUID, "Acme")],
        )

        assert result.exit_code == 0
        assert captured["lookup"] is True
        assert captured["url"] == _usage_url()

    def test_default_workspace_uuid_needs_no_lookup(self):
        result, captured = _invoke(
            ["usage"],
            payload=USAGE_PLAN_RESPONSE,
            default_workspace=TENANT_UUID,
            workspaces=[_workspace("acme", OTHER_TENANT_UUID, "Acme")],
        )

        assert result.exit_code == 0
        assert captured["url"] == _usage_url()
        assert "lookup" not in captured

    def test_no_workspace_selected_stops_before_any_request(self):
        result, captured = _invoke(["usage"], payload=USAGE_PLAN_RESPONSE, default_workspace=None)

        assert result.exit_code == 1
        assert "No workspace selected" in _plain(result.stdout)
        assert "bm cloud workspace set-default" in _plain(result.stdout)
        assert "url" not in captured
        assert "lookup" not in captured

    def test_unknown_workspace_identifier_lists_choices_and_stops(self):
        result, captured = _invoke(
            ["usage", "--workspace", "nope"],
            payload=USAGE_PLAN_RESPONSE,
            workspaces=[_workspace("acme", TENANT_UUID, "Acme")],
        )

        assert result.exit_code == 1
        assert "Workspace 'nope' not found" in _plain(result.stdout)
        assert "slug=acme" in _plain(result.stdout)
        # No workspace is picked and no request is sent.
        assert "url" not in captured

    def test_ambiguous_workspace_identifier_asks_for_a_slug(self):
        result, captured = _invoke(
            ["usage", "--workspace", "organization"],
            payload=USAGE_PLAN_RESPONSE,
            workspaces=[
                _workspace("team-alpha", TENANT_UUID, "Team Alpha"),
                _workspace("team-beta", OTHER_TENANT_UUID, "Team Beta"),
            ],
        )

        assert result.exit_code == 1
        assert "matches multiple workspaces" in _plain(result.stdout)
        assert "workspace: team-alpha" in _plain(result.stdout)
        assert "workspace: team-beta" in _plain(result.stdout)
        assert "url" not in captured

    @pytest.mark.parametrize(
        "listing_error",
        [
            # The real failure modes: `call_get` raises fastmcp ToolError for a
            # rejected credential (HTTPStatusError) and for an unreachable host
            # (TransportError), before any billing request is attempted.
            ToolError(
                "Authentication failed: the configured cloud API key was rejected by the server."
            ),
            ToolError(
                "Request timed out (ReadTimeout): the server did not respond to "
                "GET /workspaces/ within 30s"
            ),
            RuntimeError("Workspace discovery requires OAuth login."),
        ],
    )
    def test_workspace_listing_failure_reports_and_never_falls_back(self, listing_error):
        result, captured = _invoke(
            ["usage", "--workspace", "acme"],
            payload=USAGE_PLAN_RESPONSE,
            workspaces=listing_error,
        )

        assert result.exit_code == 1
        # The Cloud's reason is reported, not a traceback from the failed listing.
        assert _plain(str(listing_error)) in _plain(result.stdout)
        assert "Traceback" not in result.output
        # A failed listing never turns into a billing request for another tenant.
        assert "url" not in captured

    def test_invalid_workspace_list_stops_before_billing(self):
        result, captured = _invoke(
            ["usage", "--workspace", "acme"], workspaces=ValueError("private content")
        )

        assert result.exit_code == 1
        assert "Invalid workspace list" in result.stdout
        assert "private content" not in result.output
        assert "url" not in captured


class TestBillingUsageErrors:
    """Cloud failures are explained without echoing bodies or credentials."""

    def test_401_points_at_login(self):
        result, _ = _invoke(
            ["usage", "--workspace", TENANT_UUID],
            api_error=CloudAPIError("API request failed: 401 Unauthorized", status_code=401),
        )

        assert result.exit_code == 1
        assert "Authentication failed" in _plain(result.stdout)
        assert "bm cloud login" in _plain(result.stdout)
        assert "bm cloud api-key save" in _plain(result.stdout)
        assert API_KEY not in _plain(result.stdout)

    def test_403_names_the_workspace_without_leaking_the_api_key(self):
        result, _ = _invoke(
            ["usage", "--workspace", TENANT_UUID],
            api_error=CloudAPIError(
                "API request failed: 403 Forbidden", status_code=403, detail={"detail": "nope"}
            ),
        )

        assert result.exit_code == 1
        assert "Access denied" in _plain(result.stdout)
        assert "billing manager" in _plain(result.stdout)
        assert TENANT_UUID in _plain(result.stdout)
        assert API_KEY not in _plain(result.stdout)
        # The Cloud's own detail is not echoed to the terminal.
        assert "nope" not in _plain(result.stdout)

    def test_other_statuses_report_only_the_code(self):
        result, _ = _invoke(
            ["usage", "--workspace", TENANT_UUID],
            api_error=CloudAPIError("API request failed: 500 Server Error", status_code=500),
        )

        assert result.exit_code == 1
        assert "HTTP status: 500" in _plain(result.stdout)
        assert "API request failed" not in _plain(result.stdout)

    def test_transport_error_without_status(self):
        result, _ = _invoke(
            ["usage", "--workspace", TENANT_UUID],
            api_error=CloudAPIError("API request failed: connection reset"),
        )

        assert result.exit_code == 1
        assert "HTTP status: none" in _plain(result.stdout)


class TestBillingUsageParseErrors:
    """A response this bm cannot read is named, never guessed at."""

    def test_invalid_json_does_not_print_the_response(self):
        result, _ = _invoke(["usage"], payload=ValueError("private response content"))

        assert result.exit_code == 1
        assert "Invalid JSON" in result.stdout
        assert "private response content" not in result.output

    def test_unknown_kind_is_named(self):
        result, captured = _invoke(
            ["usage", "--workspace", TENANT_UUID],
            payload={"kind": "usage_forecast", "credits_used": "1"},
        )

        assert result.exit_code == 1
        assert captured["url"] == _usage_url()
        assert "Unrecognised billing response from Cloud" in _plain(result.stdout)
        assert "kind=usage_forecast" in _plain(result.stdout)
        assert "upgrade bm" in _plain(result.stdout)
        # Nothing is printed as if it were usage.
        assert "Credits used" not in _plain(result.stdout)

    def test_known_kind_with_missing_fields_is_named(self):
        result, _ = _invoke(
            ["usage", "--workspace", TENANT_UUID],
            payload={"kind": "usage_plan", "account_kind": "team"},
        )

        assert result.exit_code == 1
        assert "kind=usage_plan" in _plain(result.stdout)
        assert "upgrade bm" in _plain(result.stdout)

    def test_non_object_payload_is_named_unknown(self):
        result, _ = _invoke(
            ["usage", "--workspace", TENANT_UUID],
            payload={"detail": "Not Found"},
        )

        assert result.exit_code == 1
        assert "kind=unknown" in _plain(result.stdout)


class TestBillingGroupSummary:
    """Bare `bm cloud billing` prints a concise credit summary, not an error."""

    def test_summary_prints_credits_without_the_component_table(self):
        result, captured = _invoke([], payload=USAGE_PLAN_RESPONSE)

        assert result.exit_code == 0
        assert captured["requests"] == [_usage_url()]

        assert "Account kind: team" in _plain(result.stdout)
        assert "Plan: team-usage" in _plain(result.stdout)
        assert "Included credits: 500" in _plain(result.stdout)
        assert "Credits used: 12.5" in _plain(result.stdout)
        assert "Included credits remaining: 487.5" in _plain(result.stdout)
        assert "Overage credits: 0" in _plain(result.stdout)
        assert "Counted through: 2026-12-13" in _plain(result.stdout)
        # The summary is the headline; `usage` adds the breakdown.
        assert "Usage by component" not in _plain(result.stdout)
        assert "indexing" not in _plain(result.stdout)

    def test_summary_json_prints_the_cloud_payload(self):
        result, captured = _invoke(["--json"], payload=USAGE_PLAN_RESPONSE)

        assert result.exit_code == 0
        assert captured["requests"] == [_usage_url()]
        data = json.loads(result.stdout)
        assert data["kind"] == "usage_plan"
        assert data["credits_used"] == "12.5"
        assert data["components"] == [
            {"component": "indexing", "credits": "10"},
            {"component": "embeddings", "credits": "2.5"},
        ]
        assert "Usage by component" not in _plain(result.stdout)

    def test_summary_json_is_the_same_payload_as_usage_json(self):
        """`--json` is the Cloud payload either way; only the human output differs."""
        summary, _ = _invoke(["--json"], payload=USAGE_PLAN_RESPONSE)
        detail, _ = _invoke(["usage", "--json"], payload=USAGE_PLAN_RESPONSE)

        assert summary.exit_code == detail.exit_code == 0
        assert json.loads(summary.stdout) == json.loads(detail.stdout)

    def test_workspace_option_resolves_a_slug(self):
        result, captured = _invoke(
            ["--workspace", "acme"],
            payload=USAGE_PLAN_RESPONSE,
            workspaces=[_workspace("acme", TENANT_UUID, "Acme")],
        )

        assert result.exit_code == 0
        assert captured["lookup"] is True
        assert captured["requests"] == [_usage_url()]

    def test_summary_reports_each_cloud_kind(self):
        result, _ = _invoke(
            [],
            payload={
                "kind": "usage_pending",
                "account_kind": "team",
                "plan": "team-usage",
                "period_start": "2026-12-01T00:00:00Z",
                "period_end": "2027-01-01T00:00:00Z",
                "included_credits": 250,
            },
        )

        assert result.exit_code == 0
        assert "Included credits: 250" in _plain(result.stdout)
        assert "has not been counted yet" in _plain(result.stdout)
        assert "Credits used" not in _plain(result.stdout)

    def test_no_default_workspace_stops_before_any_request(self):
        result, captured = _invoke([], payload=USAGE_PLAN_RESPONSE, default_workspace=None)

        assert result.exit_code == 1
        assert "No workspace selected" in _plain(result.stdout)
        assert "url" not in captured
        assert "lookup" not in captured

    @pytest.mark.parametrize("options", [["--json"], ["--workspace", "acme"]])
    def test_options_before_a_subcommand_stop_with_the_working_form(self, options):
        """Click parses group options first; ignoring them would read the wrong workspace."""
        result, captured = _invoke([*options, "usage"], payload=USAGE_PLAN_RESPONSE)

        assert result.exit_code == 2
        assert "after the subcommand" in _plain(result.stdout)
        assert "url" not in captured


class TestBillingCommandHelp:
    """The group and its subcommand are reachable from `bm cloud`, even in colour."""

    # CI renders help with colour forced on and a wide terminal, so these tests
    # assert against the stripped text of what that render actually prints.
    HELP_ENV = {"FORCE_COLOR": "1", "COLUMNS": "240"}

    def test_billing_group_help_lists_the_summary_options(self):
        result = CliRunner().invoke(app, ["cloud", "billing", "--help"], env=self.HELP_ENV)
        text = _plain(result.stdout)

        assert result.exit_code == 0
        assert "Show workspace billing and usage" in text
        assert "usage" in text
        assert "--workspace" in text
        assert "--json" in text

    def test_usage_help_lists_the_options(self):
        result = CliRunner().invoke(app, ["cloud", "billing", "usage", "--help"], env=self.HELP_ENV)
        text = _plain(result.stdout)

        assert result.exit_code == 0
        assert "--workspace" in text
        assert "--json" in text
