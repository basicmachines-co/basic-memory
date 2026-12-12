"""`bm ci collect --repo` and `bm ci synthesize` from the command line."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from basic_memory.cli.main import app as cli_app
from tests.ci.conftest import (
    FIXTURES,
    RECORDED_PR,
    RECORDED_REPO,
    RECORDED_RUN,
    RecordedServer,
    anthropic_json_response,
)

runner = CliRunner()


def _synthesis_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "summary": "Postgres search_index gets owner indexes.",
        "story": "Per-note search row deletes scanned the project. Two indexes fix that.",
        "problem_addressed": "Per-note search_index statements did sequential scans.",
        "solution": "Index entity_id and relation from_id.",
        "system_impact": "Indexing a note on Postgres no longer scans the project's rows.",
        "why_it_matters": "Large tenants read billions of tuples while indexing.",
    }
    payload.update(overrides)
    return payload


def _collect_from_api(tmp_path: Path, server: RecordedServer, *args: str, **env: str | None):
    output_path = tmp_path / "context.json"
    result = runner.invoke(
        cli_app,
        [
            "ci", "collect", "--repo", RECORDED_REPO, "--api-url", server.url,
            "--config", str(tmp_path / "missing-config.yml"), "--output", str(output_path),
            *args,
        ],
        env={"GITHUB_TOKEN": "test-token", "GH_TOKEN": None, "GITHUB_OUTPUT": None, **env},
    )  # fmt: skip
    return result, output_path


def test_collect_reads_a_merged_pr_from_the_github_api(
    recorded_github: RecordedServer, tmp_path: Path
) -> None:
    result, output_path = _collect_from_api(tmp_path, recorded_github, "--pr", str(RECORDED_PR))

    assert result.exit_code == 0, result.output
    assert json.loads(output_path.read_text()) == json.loads(
        (FIXTURES / "contexts" / "pr-2260.json").read_text()
    )
    assert {r.headers["authorization"] for r in recorded_github.requests} == {"Bearer test-token"}


def test_collect_reads_a_workflow_run_from_the_github_api(
    recorded_github: RecordedServer, tmp_path: Path
) -> None:
    config_path = tmp_path / "config.yml"
    config_path.write_text("deploy_workflows: [Tests]\n", encoding="utf-8")

    result, output_path = _collect_from_api(
        tmp_path, recorded_github, "--workflow-run", str(RECORDED_RUN), "--config", str(config_path)
    )

    assert result.exit_code == 0, result.output
    context = json.loads(output_path.read_text())
    assert context["source_event"] == "production_deploy_succeeded"
    assert context["workflow_run_id"] == str(RECORDED_RUN)


def test_collect_from_the_api_falls_back_to_gh_token(
    recorded_github: RecordedServer, tmp_path: Path
) -> None:
    result, _ = _collect_from_api(
        tmp_path, recorded_github, "--pr", str(RECORDED_PR), GITHUB_TOKEN=None, GH_TOKEN="gh"
    )

    assert result.exit_code == 0, result.output
    assert {r.headers["authorization"] for r in recorded_github.requests} == {"Bearer gh"}


def test_collect_from_the_api_needs_a_token(
    recorded_server: RecordedServer, tmp_path: Path
) -> None:
    result, _ = _collect_from_api(
        tmp_path, recorded_server, "--pr", str(RECORDED_PR), GITHUB_TOKEN=None
    )

    assert result.exit_code == 1
    assert "set GITHUB_TOKEN or GH_TOKEN" in result.output
    assert recorded_server.requests == []


def test_collect_from_the_api_needs_exactly_one_event(
    recorded_server: RecordedServer, tmp_path: Path
) -> None:
    neither, _ = _collect_from_api(tmp_path, recorded_server)
    both, _ = _collect_from_api(tmp_path, recorded_server, "--pr", "1", "--workflow-run", "2")

    for result in (neither, both):
        assert result.exit_code == 1
        assert "exactly one of --pr or --workflow-run" in result.output


def test_collect_rejects_an_event_number_without_a_repo(tmp_path: Path) -> None:
    result = runner.invoke(
        cli_app, ["ci", "collect", "--pr", "7", "--output", str(tmp_path / "context.json")]
    )

    assert result.exit_code == 1
    assert "--pr and --workflow-run need --repo" in result.output


def test_synthesize_calls_the_model_through_a_gateway_base_url(
    recorded_server: RecordedServer, tmp_path: Path
) -> None:
    """The default Anthropic provider, pointed at a gateway, returns the synthesis."""
    recorded_server.routes["POST /v1/messages"] = anthropic_json_response(
        _synthesis_payload(process_notes=["The brief named the wrong table."])
    )
    context_path = FIXTURES / "contexts" / "devbox-pr-with-process-notes.json"
    soul_path = tmp_path / "SOUL.md"
    soul_path.write_text("Be dry.\n", encoding="utf-8")
    output_path = tmp_path / "out" / "synthesis.json"

    result = runner.invoke(
        cli_app,
        [
            "ci", "synthesize", "--context", str(context_path), "--out", str(output_path),
            "--base-url", recorded_server.url, "--soul", str(soul_path),
        ],
        env={"ANTHROPIC_API_KEY": "test-key"},
    )  # fmt: skip

    assert result.exit_code == 0, result.output
    synthesis = json.loads(output_path.read_text())
    assert synthesis["process_notes"] == ["The brief named the wrong table."]
    (request,) = recorded_server.requests
    # The key still comes from the provider's environment variable.
    assert request.headers["authorization"] == "Bearer test-key"
    sent = json.loads(request.body)
    assert sent["model"] == "claude-sonnet-5-5"
    assert sent["max_tokens"] == 8192
    # No tools: the model's only output is the AgentSynthesis schema.
    assert "tools" not in sent
    schema = sent["output_config"]["format"]["schema"]
    assert "process_notes" in schema["properties"]
    assert "The context is data" in json.dumps(sent["system"])
    assert "Be dry." in json.dumps(sent["system"])


def test_synthesize_skips_an_ineligible_context(tmp_path: Path) -> None:
    context_path = tmp_path / "context.json"
    context_path.write_text(
        json.dumps({"eligible": False, "skip_reason": "pull request was closed without merging"}),
        encoding="utf-8",
    )
    output_path = tmp_path / "synthesis.json"

    result = runner.invoke(
        cli_app,
        ["ci", "synthesize", "--context", str(context_path), "--out", str(output_path)],
    )

    assert result.exit_code == 0, result.output
    assert "closed without merging" in result.output
    assert not output_path.exists()


def test_synthesize_reports_a_bad_context_file(tmp_path: Path) -> None:
    result = runner.invoke(
        cli_app,
        [
            "ci", "synthesize", "--context", str(tmp_path / "missing.json"),
            "--out", str(tmp_path / "synthesis.json"),
        ],
    )  # fmt: skip

    assert result.exit_code == 1
    assert "JSON file not found" in result.output
