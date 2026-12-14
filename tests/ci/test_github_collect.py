"""`bm ci collect` outside GitHub Actions: contexts built from recorded API responses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from basic_memory.ci.project_updates import (
    GitHubApi,
    ProjectUpdateConfig,
    ProjectUpdateContext,
    collect_project_update_context,
    fetch_pull_request_context,
    fetch_workflow_run_context,
)

from tests.ci.conftest import (
    FIXTURES,
    GITHUB_FIXTURES,
    RECORDED_PR,
    RECORDED_REPO,
    RECORDED_RUN,
    RecordedServer,
)


def _api(server: RecordedServer) -> GitHubApi:
    return GitHubApi(token="test-token", base_url=f"{server.url}/")


def test_pull_request_context_from_the_api_matches_the_recorded_context(
    recorded_github: RecordedServer,
) -> None:
    context = fetch_pull_request_context(
        repo=RECORDED_REPO, pr_number=RECORDED_PR, api=_api(recorded_github)
    )

    recorded = json.loads((FIXTURES / "contexts" / "pr-2260.json").read_text(encoding="utf-8"))
    assert context == ProjectUpdateContext.model_validate(recorded)
    assert context.eligible is True
    assert context.idempotency_key == f"github:{RECORDED_REPO}:pull_request_merged:2260"
    assert context.changed_files_count == len(context.changed_files) == 6
    assert [detail.number for detail in context.linked_issue_details] == [2259, 2258, 2256]


def test_github_api_sends_the_token_to_the_overridden_base_url(
    recorded_github: RecordedServer,
) -> None:
    fetch_pull_request_context(repo=RECORDED_REPO, pr_number=RECORDED_PR, api=_api(recorded_github))

    assert recorded_github.requests
    for request in recorded_github.requests:
        assert request.headers["authorization"] == "Bearer test-token"
        assert request.path.startswith(f"/repos/{RECORDED_REPO}/")


def test_an_unmerged_pull_request_is_not_eligible(recorded_github: RecordedServer) -> None:
    pull = json.loads(recorded_github.routes[f"GET /repos/{RECORDED_REPO}/pulls/{RECORDED_PR}"])
    pull["merged"] = False
    recorded_github.routes[f"GET /repos/{RECORDED_REPO}/pulls/{RECORDED_PR}"] = json.dumps(
        pull
    ).encode()

    context = fetch_pull_request_context(
        repo=RECORDED_REPO, pr_number=RECORDED_PR, api=_api(recorded_github)
    )

    assert context.eligible is False
    assert context.skip_reason == "pull request was closed without merging"


def test_workflow_run_context_from_the_api(recorded_github: RecordedServer) -> None:
    config = ProjectUpdateConfig(deploy_workflows=["Tests"])

    context = fetch_workflow_run_context(
        repo=RECORDED_REPO, run_id=RECORDED_RUN, config=config, api=_api(recorded_github)
    )

    assert context.eligible is True
    assert context.source_event == "production_deploy_succeeded"
    assert context.repo == RECORDED_REPO
    assert context.workflow_run_id == str(RECORDED_RUN)
    assert context.sha == "ad3694e01e547f50ec50cec477b377933471f281"
    assert context.idempotency_key == (
        f"github:{RECORDED_REPO}:production_deploy_succeeded:production:{RECORDED_RUN}"
    )


def test_a_workflow_that_is_not_a_configured_deploy_is_skipped(
    recorded_github: RecordedServer,
) -> None:
    context = fetch_workflow_run_context(
        repo=RECORDED_REPO,
        run_id=RECORDED_RUN,
        config=ProjectUpdateConfig(),
        api=_api(recorded_github),
    )

    assert context.eligible is False
    assert context.skip_reason == "workflow 'Tests' is not configured for project updates"


def test_api_errors_name_the_path_and_status(recorded_github: RecordedServer) -> None:
    with pytest.raises(ValueError, match=r"\(404\) for /repos/.+/pulls/1"):
        fetch_pull_request_context(repo=RECORDED_REPO, pr_number=1, api=_api(recorded_github))


def test_an_unreachable_api_fails_with_the_reason() -> None:
    api = GitHubApi(token="test-token", base_url="http://127.0.0.1:9")

    with pytest.raises(ValueError, match="GitHub API request failed for /repos/"):
        fetch_pull_request_context(repo=RECORDED_REPO, pr_number=RECORDED_PR, api=api)


def test_a_list_where_an_object_belongs_is_rejected(recorded_server: RecordedServer) -> None:
    recorded_server.routes[f"GET /repos/{RECORDED_REPO}/pulls/{RECORDED_PR}"] = b"[]"

    with pytest.raises(ValueError, match="must be a JSON object"):
        fetch_pull_request_context(
            repo=RECORDED_REPO, pr_number=RECORDED_PR, api=_api(recorded_server)
        )


def test_list_endpoints_page_until_a_short_page(recorded_github: RecordedServer) -> None:
    files = f"/repos/{RECORDED_REPO}/pulls/{RECORDED_PR}/files"
    full_page = [{"filename": f"src/file_{index}.py"} for index in range(100)]
    recorded_github.routes[f"GET {files}?per_page=100&page=1"] = json.dumps(full_page).encode()
    recorded_github.routes[f"GET {files}?per_page=100&page=2"] = b'[{"filename": "last.py"}]'

    context = fetch_pull_request_context(
        repo=RECORDED_REPO, pr_number=RECORDED_PR, api=_api(recorded_github)
    )

    assert len(context.changed_files) == 101
    assert context.changed_files[-1].filename == "last.py"


def test_an_object_where_a_list_belongs_is_rejected(recorded_github: RecordedServer) -> None:
    files = f"/repos/{RECORDED_REPO}/pulls/{RECORDED_PR}/files?per_page=100&page=1"
    recorded_github.routes[f"GET {files}"] = b"{}"

    with pytest.raises(ValueError, match="must be a JSON array"):
        fetch_pull_request_context(
            repo=RECORDED_REPO, pr_number=RECORDED_PR, api=_api(recorded_github)
        )


def test_a_scalar_response_is_rejected(recorded_server: RecordedServer) -> None:
    recorded_server.routes[f"GET /repos/{RECORDED_REPO}/pulls/{RECORDED_PR}"] = b"42"

    with pytest.raises(ValueError, match="must be a JSON object or array"):
        fetch_pull_request_context(
            repo=RECORDED_REPO, pr_number=RECORDED_PR, api=_api(recorded_server)
        )


def _event(tmp_path: Path, payload: dict[str, object]) -> Path:
    path = tmp_path / "event.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_an_actions_event_is_enriched_through_the_api(
    recorded_github: RecordedServer, tmp_path: Path
) -> None:
    """The Actions path reads the event payload, then the same API for files and commits."""
    pull = json.loads((GITHUB_FIXTURES / "pull.json").read_text(encoding="utf-8"))
    event = {"action": "closed", "pull_request": pull, "repository": pull["base"]["repo"]}

    context = collect_project_update_context(
        event_name="pull_request",
        event_path=_event(tmp_path, event),
        config=ProjectUpdateConfig(),
        api=_api(recorded_github),
    )

    recorded = json.loads((FIXTURES / "contexts" / "pr-2260.json").read_text(encoding="utf-8"))
    assert context == ProjectUpdateContext.model_validate(recorded)


def test_an_actions_event_that_is_not_a_close_is_skipped(tmp_path: Path) -> None:
    pull = json.loads((GITHUB_FIXTURES / "pull.json").read_text(encoding="utf-8"))

    context = collect_project_update_context(
        event_name="pull_request",
        event_path=_event(tmp_path, {"action": "synchronize", "pull_request": pull}),
        config=ProjectUpdateConfig(),
    )

    assert context.eligible is False
    assert context.skip_reason == "pull request action was not closed"


def test_an_actions_workflow_run_event(tmp_path: Path) -> None:
    run = json.loads((GITHUB_FIXTURES / "workflow-run.json").read_text(encoding="utf-8"))

    context = collect_project_update_context(
        event_name="workflow_run",
        event_path=_event(tmp_path, {"workflow_run": run, "repository": run["repository"]}),
        config=ProjectUpdateConfig(deploy_workflows=["Tests"]),
    )

    assert context.eligible is True
    assert context.repo == RECORDED_REPO
