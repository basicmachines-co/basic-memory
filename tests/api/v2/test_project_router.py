"""Tests for V2 project management API routes (ID-based endpoints)."""

import tempfile
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from basic_memory import db
from basic_memory.config import ProjectEntry
from basic_memory.models import Project
from basic_memory.schemas.project_info import ProjectItem, ProjectStatusResponse
from basic_memory.schemas.v2 import ProjectResolveResponse
from typing import Any


def _project_item(project: ProjectItem | None) -> ProjectItem:
    assert project is not None
    return project


async def _find_projects(project_repository, session_maker):
    async with db.scoped_session(session_maker) as session:
        return await project_repository.find_all(session)


async def _delete_project(project_repository, session_maker, project_id: int) -> bool:
    async with db.scoped_session(session_maker) as session:
        return await project_repository.delete(session, project_id)


async def _get_project_by_name(project_repository, session_maker, name: str):
    async with db.scoped_session(session_maker) as session:
        return await project_repository.get_by_name(session, name)


async def _get_default_project(project_repository, session_maker):
    async with db.scoped_session(session_maker) as session:
        return await project_repository.get_default_project(session)


async def _update_project(project_repository, session_maker, project_id: int, data: dict[str, Any]):
    async with db.scoped_session(session_maker) as session:
        return await project_repository.update(session, project_id, data)


@pytest.mark.asyncio
async def test_list_projects(client: AsyncClient, test_project: Project, v2_projects_url):
    """Test listing projects returns default_project from the database."""
    response = await client.get(f"{v2_projects_url}/")

    assert response.status_code == 200
    data = response.json()

    # default_project comes from the local preference, not a database flag
    assert data["default_project"] == test_project.name

    project_names = [p["name"] for p in data["projects"]]
    assert test_project.name in project_names


@pytest.mark.asyncio
async def test_list_projects_derives_is_default_from_the_local_preference(
    client: AsyncClient,
    test_project: Project,
    project_service,
    config_manager,
    v2_projects_url,
):
    """The preference decides which project reports is_default — never a row flag.

    `test_project` carries a legacy ``is_default`` flag from the seed data, so a
    response that reported that flag would be wrong the moment no preference is
    configured.
    """
    await project_service.add_project("second-project", "/tmp/second-project")

    config = config_manager.load_config()
    config.default_project = None
    config_manager.save_config(config)

    data = (await client.get(f"{v2_projects_url}/")).json()

    assert data["default_project"] is None
    assert [p["name"] for p in data["projects"] if p["is_default"]] == []

    config = config_manager.load_config()
    config.default_project = "second-project"
    config_manager.save_config(config)

    data = (await client.get(f"{v2_projects_url}/")).json()

    assert data["default_project"] == "second-project"
    assert [p["name"] for p in data["projects"] if p["is_default"]] == ["second-project"]


@pytest.mark.asyncio
async def test_get_project_by_id(client: AsyncClient, test_project: Project, v2_projects_url):
    """Test getting a project by its external_id UUID."""
    response = await client.get(f"{v2_projects_url}/{test_project.external_id}")

    assert response.status_code == 200
    project = ProjectItem.model_validate(response.json())
    assert project.external_id == test_project.external_id
    assert project.name == test_project.name
    assert project.path == test_project.path
    # The local preference names it, not the legacy row flag.
    assert project.is_default is True


@pytest.mark.asyncio
async def test_get_project_by_id_not_found(client: AsyncClient, v2_projects_url):
    """Test getting a non-existent project by external_id returns 404."""
    fake_uuid = "00000000-0000-0000-0000-000000000000"
    response = await client.get(f"{v2_projects_url}/{fake_uuid}")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_project_reads_follow_a_preference_changed_under_one_lifespan(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    project_service,
    config_manager,
):
    """Detail and resolve track config.json while the app stays up.

    One app and one config override serve every request here; only the file
    changes, which is what `bm project default` does against a live server.
    """
    await project_service.add_project("second-project", "/tmp/second-project")

    config = config_manager.load_config()
    config.default_project = "second-project"
    config_manager.save_config(config)

    detail = (await client.get(f"{v2_projects_url}/{test_project.external_id}")).json()
    resolved = (
        await client.request(
            "QUERY", f"{v2_projects_url}/resolve", json={"identifier": test_project.name}
        )
    ).json()

    assert detail["is_default"] is False
    assert resolved["is_default"] is False

    config = config_manager.load_config()
    config.default_project = test_project.name
    config_manager.save_config(config)

    detail = (await client.get(f"{v2_projects_url}/{test_project.external_id}")).json()
    resolved = (
        await client.request(
            "QUERY", f"{v2_projects_url}/resolve", json={"identifier": test_project.name}
        )
    ).json()

    assert detail["is_default"] is True
    assert resolved["is_default"] is True


@pytest.mark.asyncio
async def test_project_reads_ignore_the_database_default_flag(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    config_manager,
    project_repository,
    session_maker,
):
    """A legacy row flag never makes a project the default in a read."""
    config = config_manager.load_config()
    config.default_project = None
    config_manager.save_config(config)
    await _update_project(project_repository, session_maker, test_project.id, {"is_default": True})

    flagged = await _get_project_by_name(project_repository, session_maker, test_project.name)
    assert flagged is not None and flagged.is_default is True

    detail = (await client.get(f"{v2_projects_url}/{test_project.external_id}")).json()
    resolved = (
        await client.request(
            "QUERY", f"{v2_projects_url}/resolve", json={"identifier": test_project.name}
        )
    ).json()

    assert detail["is_default"] is False
    assert resolved["is_default"] is False


@pytest.mark.asyncio
async def test_add_project_response_reports_no_default_change(
    client: AsyncClient,
    v2_projects_url,
    app_config,
    config_manager,
    config_home,
    project_repository,
    session_maker,
):
    """Adding a project neither promotes it nor repoints a config default (#974/#985)."""
    main_home = config_home / "basic-memory"
    main_home.mkdir(parents=True, exist_ok=True)
    qa_path = config_home / "qa-notes"
    qa_path.mkdir(parents=True, exist_ok=True)

    fresh_config = app_config.model_copy(
        update={
            "projects": {"main": ProjectEntry(path=str(main_home))},
            "default_project": "main",
        }
    )
    config_manager.save_config(fresh_config)

    for project in await _find_projects(project_repository, session_maker):
        await _delete_project(project_repository, session_maker, project.id)

    response = await client.post(
        f"{v2_projects_url}/",
        json={"name": "qa", "path": str(qa_path), "set_default": False},
    )

    assert response.status_code == 201
    status_response = ProjectStatusResponse.model_validate(response.json())
    assert status_response.status == "success"
    assert status_response.default is False
    new_project = _project_item(status_response.new_project)
    assert new_project.name == "qa"
    assert new_project.is_default is False
    assert config_manager.load_config().default_project == "main"


@pytest.mark.asyncio
async def test_update_project_path_by_id(
    client: AsyncClient, test_project: Project, v2_projects_url
):
    """Test updating a project's path by external_id."""
    with tempfile.TemporaryDirectory() as tmpdir:
        new_path = str(Path(tmpdir) / "new-project-location")
        Path(new_path).mkdir(parents=True, exist_ok=True)

        update_data = {"path": new_path}
        response = await client.patch(
            f"{v2_projects_url}/{test_project.external_id}",
            json=update_data,
        )

        assert response.status_code == 200
        status_response = ProjectStatusResponse.model_validate(response.json())
        assert status_response.status == "success"
        new_project = _project_item(status_response.new_project)
        old_project = _project_item(status_response.old_project)
        assert new_project.external_id == test_project.external_id
        # Normalize paths for cross-platform comparison (Windows uses backslashes, API returns forward slashes)
        assert Path(new_project.path) == Path(new_path)
        assert old_project.external_id == test_project.external_id


@pytest.mark.asyncio
async def test_update_project_invalid_path(
    client: AsyncClient, test_project: Project, v2_projects_url
):
    """Test updating with a relative path returns 400."""
    update_data = {"path": "relative/path"}
    response = await client.patch(
        f"{v2_projects_url}/{test_project.external_id}",
        json=update_data,
    )

    assert response.status_code == 400
    assert "absolute" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_update_project_not_found(client: AsyncClient, v2_projects_url, tmp_path):
    """Test updating a non-existent project returns 404."""
    fake_uuid = "00000000-0000-0000-0000-000000000000"
    # Use tmp_path for cross-platform absolute path compatibility
    new_path = str(tmp_path / "new-path")
    update_data = {"path": new_path}
    response = await client.patch(
        f"{v2_projects_url}/{fake_uuid}",
        json=update_data,
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_set_default_project_by_id(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    project_repository,
    project_service,
    session_maker,
):
    """Test setting a project as default by external_id."""
    # Create a second project to test setting default
    await project_service.add_project("second-project", "/tmp/second-project")

    # Get the created project from the repository to get its external_id
    created_project = await _get_project_by_name(
        project_repository, session_maker, "second-project"
    )
    assert created_project is not None

    # Set the second project as default
    response = await client.put(f"{v2_projects_url}/{created_project.external_id}/default")

    assert response.status_code == 200
    status_response = ProjectStatusResponse.model_validate(response.json())
    assert status_response.status == "success"
    assert status_response.default is True
    new_project = _project_item(status_response.new_project)
    old_project = _project_item(status_response.old_project)
    assert new_project.external_id == created_project.external_id
    assert new_project.is_default is True
    assert old_project.external_id == test_project.external_id
    assert old_project.is_default is False


@pytest.mark.asyncio
async def test_set_default_project_when_none_is_set(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    project_repository,
    session_maker,
    config_manager,
):
    """Regression for #975: setting a default must succeed when none is set.

    This is the bootstrap/recovery case: `bm project default <name>` is exactly
    the command reached for when no default exists, so the endpoint must not 404.
    """
    # Clear both the local preference and the legacy row flag so nothing is default.
    config = config_manager.load_config()
    config.default_project = None
    config_manager.save_config(config)
    await _update_project(project_repository, session_maker, test_project.id, {"is_default": None})
    assert await _get_default_project(project_repository, session_maker) is None

    response = await client.put(f"{v2_projects_url}/{test_project.external_id}/default")

    assert response.status_code == 200
    status_response = ProjectStatusResponse.model_validate(response.json())
    assert status_response.status == "success"
    assert status_response.default is True
    # No previous preference existed, so old_project must be None.
    assert status_response.old_project is None
    new_project = _project_item(status_response.new_project)
    assert new_project.external_id == test_project.external_id
    assert new_project.is_default is True

    # The preference is the default: it is what a follow-up read-back reports,
    # and no shared database flag was written alongside it.
    assert config_manager.load_config().default_project == test_project.name
    assert await _get_default_project(project_repository, session_maker) is None


@pytest.mark.asyncio
async def test_set_default_project_not_found(client: AsyncClient, v2_projects_url):
    """Test setting a non-existent project as default returns 404."""
    fake_uuid = "00000000-0000-0000-0000-000000000000"
    response = await client.put(f"{v2_projects_url}/{fake_uuid}/default")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_delete_project_by_id(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    project_repository,
    project_service,
    session_maker,
):
    """Test deleting a project by external_id."""
    # Create a second project since we can't delete the default
    await project_service.add_project("to-delete", "/tmp/to-delete")

    # Get the created project from the repository to get its external_id
    created_project = await _get_project_by_name(project_repository, session_maker, "to-delete")
    assert created_project is not None

    # Delete it
    response = await client.delete(f"{v2_projects_url}/{created_project.external_id}")

    assert response.status_code == 200
    status_response = ProjectStatusResponse.model_validate(response.json())
    assert status_response.status == "success"
    old_project = _project_item(status_response.old_project)
    assert old_project.external_id == created_project.external_id
    assert status_response.new_project is None
    # Files were kept, and the response says so instead of leaving the status unset.
    assert status_response.file_delete_status == "skipped"

    # Verify it's deleted - trying to get it should return 404
    response = await client.get(f"{v2_projects_url}/{created_project.external_id}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_delete_project_response_reports_the_local_preference(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    project_service,
    config_manager,
    project_repository,
    session_maker,
):
    """DELETE reports the configured default at removal time, not the row flag."""
    await project_service.add_project("to-delete", "/tmp/to-delete")
    created_project = await _get_project_by_name(project_repository, session_maker, "to-delete")
    assert created_project is not None
    await _update_project(
        project_repository, session_maker, created_project.id, {"is_default": True}
    )

    flagged = await _get_project_by_name(project_repository, session_maker, "to-delete")
    assert flagged is not None and flagged.is_default is True

    config = config_manager.load_config()
    config.default_project = None
    config_manager.save_config(config)

    response = await client.delete(f"{v2_projects_url}/{created_project.external_id}")

    assert response.status_code == 200
    status_response = ProjectStatusResponse.model_validate(response.json())
    assert status_response.default is False
    assert _project_item(status_response.old_project).is_default is False


@pytest.mark.asyncio
async def test_delete_project_with_delete_notes_param(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    project_repository,
    project_service,
    session_maker,
):
    """Test deleting a project with delete_notes parameter."""
    # Create a project in a temp directory
    with tempfile.TemporaryDirectory() as tmpdir:
        project_path = Path(tmpdir) / "test-delete-notes"
        project_path.mkdir(parents=True, exist_ok=True)

        # Create a test file in the project
        test_file = project_path / "test.md"
        test_file.write_text("Test content")

        await project_service.add_project("delete-with-notes", str(project_path))

        # Get the created project from the repository to get its external_id
        created_project = await _get_project_by_name(
            project_repository, session_maker, "delete-with-notes"
        )
        assert created_project is not None

        # Delete with delete_notes=true
        response = await client.delete(
            f"{v2_projects_url}/{created_project.external_id}?delete_notes=true"
        )

        assert response.status_code == 200
        status_response = ProjectStatusResponse.model_validate(response.json())
        assert status_response.file_delete_status == "complete"

        # Verify directory was deleted
        assert not project_path.exists()


@pytest.mark.asyncio
async def test_delete_default_project_succeeds(
    client: AsyncClient, test_project: Project, v2_projects_url, config_manager
):
    """Deleting the default project is allowed and leaves no default behind."""
    assert config_manager.config.default_project == test_project.name

    response = await client.delete(f"{v2_projects_url}/{test_project.external_id}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    assert body["old_project"]["name"] == test_project.name
    assert body["new_project"] is None
    # The preference named it before the removal; no replacement is appointed.
    assert body["default"] is False
    assert body["old_project"]["is_default"] is True
    assert config_manager.load_config().default_project is None
    list_response = await client.get(f"{v2_projects_url}/")
    assert list_response.json()["default_project"] is None


@pytest.mark.asyncio
async def test_delete_the_last_project_succeeds(
    client: AsyncClient, test_project: Project, v2_projects_url, config_manager
):
    """Removing the only project is allowed: nothing is appointed in its place."""
    response = await client.delete(f"{v2_projects_url}/{test_project.external_id}")

    assert response.status_code == 200
    projects_response = await client.get(f"{v2_projects_url}/")
    body = projects_response.json()
    assert [p["name"] for p in body["projects"]] == []
    assert body["default_project"] is None
    assert config_manager.load_config().default_project is None


@pytest.mark.asyncio
async def test_delete_project_not_found(client: AsyncClient, v2_projects_url):
    """Test deleting a non-existent project returns 404."""
    fake_uuid = "00000000-0000-0000-0000-000000000000"
    response = await client.delete(f"{v2_projects_url}/{fake_uuid}")

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_v2_project_endpoints_use_id_not_name(
    client: AsyncClient, test_project: Project, v2_projects_url
):
    """Verify v2 project endpoints require project external_id UUID, not name."""
    # Try using project name instead of external_id - should fail
    response = await client.get(f"{v2_projects_url}/{test_project.name}")

    # Should get 404 because name is not a valid project external_id
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_project_index_uses_event_indexer_not_sync_service(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
):
    """Foreground project index should return project-index fanout counts."""
    note_path = Path(test_project.path) / "incoming" / "project-index.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Project Index\n\nIndexed by project fanout.\n", encoding="utf-8")

    response = await client.post(
        f"{v2_projects_url}/{test_project.external_id}/index",
        params={"run_in_background": False},
    )

    assert response.status_code == 200
    data = response.json()
    assert data["total_files"] == 1
    assert data["enqueued_files"] == 1
    assert data["enqueued_batches"] == 1
    assert data["deleted_files"] == 0
    assert "new" not in data


@pytest.mark.asyncio
async def test_project_index_foreground_response_payload_snapshot(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
):
    """The typed response union must keep the foreground payload byte-identical."""
    note_path = Path(test_project.path) / "incoming" / "index-snapshot.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_path.write_text("# Index Snapshot\n\nOne indexable file.\n", encoding="utf-8")

    response = await client.post(
        f"{v2_projects_url}/{test_project.external_id}/index",
        params={"run_in_background": False},
    )

    assert response.status_code == 200
    assert response.content == (
        b'{"total_files":1,"enqueued_files":1,"enqueued_batches":1,"deleted_files":0}'
    )


@pytest.mark.asyncio
async def test_project_index_background_response_payload_snapshot(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
):
    """The typed response union must keep the background payload byte-identical."""
    response = await client.post(f"{v2_projects_url}/{test_project.external_id}/index")

    assert response.status_code == 200
    expected_message = f"Filesystem indexing initiated for project '{test_project.name}'"
    assert response.content == (
        f'{{"status":"index_started","message":"{expected_message}"}}'.encode()
    )


@pytest.mark.asyncio
async def test_project_status_uses_event_index_report_not_sync_service(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
):
    """Project status should observe current project-index files without SyncService."""
    note_path = Path(test_project.path) / "incoming" / "project-status.md"
    note_path.parent.mkdir(parents=True, exist_ok=True)
    note_content = "# Project Status\n\nVisible in status report.\n"
    note_path.write_text(note_content, encoding="utf-8")

    response = await client.get(f"{v2_projects_url}/{test_project.external_id}/status")

    assert response.status_code == 200
    data = response.json()
    assert data["total_files"] == 1
    assert data["observed_files"] == [
        {
            "path": "incoming/project-status.md",
            "checksum": data["observed_files"][0]["checksum"],
            "size": note_path.stat().st_size,
        }
    ]
    assert "new" not in data


@pytest.mark.asyncio
async def test_project_id_stability_after_rename(
    client: AsyncClient, test_project: Project, v2_projects_url, project_repository
):
    """Test that project external_id remains stable even after renaming."""
    original_external_id = test_project.external_id
    original_name = test_project.name

    # Get project by external_id
    response = await client.get(f"{v2_projects_url}/{original_external_id}")
    assert response.status_code == 200
    project_before = ProjectItem.model_validate(response.json())
    assert project_before.external_id == original_external_id
    assert project_before.name == original_name

    # Even if we renamed the project (not testing rename here, just the concept),
    # the external_id would stay the same. This test demonstrates the stability.
    # Re-fetch by same external_id
    response = await client.get(f"{v2_projects_url}/{original_external_id}")
    assert response.status_code == 200
    project_after = ProjectItem.model_validate(response.json())
    assert project_after.external_id == original_external_id


@pytest.mark.asyncio
async def test_project_status_still_answers_older_clients_that_post(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
):
    """Clients from before the GET route POST here; the alias answers the same."""
    url = f"{v2_projects_url}/{test_project.external_id}/status"

    posted = await client.post(url)
    fetched = await client.get(url)

    assert posted.status_code == 200
    assert posted.json() == fetched.json()


@pytest.mark.asyncio
async def test_update_project_active_status(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    project_repository,
    project_service,
    session_maker,
):
    """Test updating a project's active status by external_id."""
    # Create a non-default project
    await project_service.add_project("test-active", "/tmp/test-active")

    # Get the created project from the repository to get its external_id
    created_project = await _get_project_by_name(project_repository, session_maker, "test-active")
    assert created_project is not None

    # Update active status
    update_data = {"is_active": False}
    response = await client.patch(
        f"{v2_projects_url}/{created_project.external_id}",
        json=update_data,
    )

    assert response.status_code == 200
    status_response = ProjectStatusResponse.model_validate(response.json())
    assert status_response.status == "success"


@pytest.mark.asyncio
async def test_update_project_response_reports_the_local_preference(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
    config_manager,
    project_repository,
    session_maker,
):
    """PATCH reports the configured default, never the shared row flag."""
    await _update_project(project_repository, session_maker, test_project.id, {"is_default": True})
    config = config_manager.load_config()
    config.default_project = None
    config_manager.save_config(config)

    response = await client.patch(
        f"{v2_projects_url}/{test_project.external_id}", json={"is_active": True}
    )

    assert response.status_code == 200
    status_response = ProjectStatusResponse.model_validate(response.json())
    assert status_response.default is False
    assert _project_item(status_response.old_project).is_default is False
    assert _project_item(status_response.new_project).is_default is False

    config = config_manager.load_config()
    config.default_project = test_project.name
    config_manager.save_config(config)

    response = await client.patch(
        f"{v2_projects_url}/{test_project.external_id}", json={"is_active": True}
    )

    assert response.status_code == 200
    status_response = ProjectStatusResponse.model_validate(response.json())
    assert status_response.default is True
    assert _project_item(status_response.old_project).is_default is True
    assert _project_item(status_response.new_project).is_default is True


@pytest.mark.asyncio
async def test_resolve_project_by_name(client: AsyncClient, test_project: Project, v2_projects_url):
    """Test resolving a project by name returns correct project external_id."""
    resolve_data = {"identifier": test_project.name}
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=resolve_data)

    assert response.status_code == 200
    resolved = ProjectResolveResponse.model_validate(response.json())
    assert resolved.external_id == test_project.external_id
    assert resolved.name == test_project.name
    assert resolved.path == test_project.path
    # The local preference names it, not the legacy row flag.
    assert resolved.is_default is True
    # Resolution method could be "name" or "permalink" depending on whether name == permalink
    assert resolved.resolution_method in ["name", "permalink"]


@pytest.mark.asyncio
async def test_resolve_project_by_permalink(
    client: AsyncClient, test_project: Project, v2_projects_url
):
    """Test resolving a project by permalink returns correct project external_id."""
    # Assume test_project.name can be converted to permalink
    from basic_memory.utils import generate_permalink

    project_permalink = generate_permalink(test_project.name)
    resolve_data = {"identifier": project_permalink}
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=resolve_data)

    assert response.status_code == 200
    resolved = ProjectResolveResponse.model_validate(response.json())
    assert resolved.external_id == test_project.external_id
    assert resolved.name == test_project.name
    # Resolution method could be "name" or "permalink" depending on implementation
    assert resolved.resolution_method in ["name", "permalink"]


@pytest.mark.asyncio
async def test_resolve_project_by_workspace_qualified_permalink(
    client: AsyncClient, test_project: Project, v2_projects_url
):
    """Resolve the workspace/project form shown by MCP disambiguation errors."""
    resolve_data = {"identifier": f"personal/{test_project.name}"}
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=resolve_data)

    assert response.status_code == 200
    resolved = ProjectResolveResponse.model_validate(response.json())
    assert resolved.external_id == test_project.external_id
    assert resolved.name == test_project.name
    assert resolved.resolution_method == "permalink"


@pytest.mark.asyncio
async def test_resolve_project_by_id(client: AsyncClient, test_project: Project, v2_projects_url):
    """Test resolving a project by external_id string returns correct project external_id."""
    resolve_data = {"identifier": test_project.external_id}
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=resolve_data)

    assert response.status_code == 200
    resolved = ProjectResolveResponse.model_validate(response.json())
    assert resolved.external_id == test_project.external_id
    assert resolved.name == test_project.name
    assert resolved.resolution_method == "external_id"


@pytest.mark.asyncio
async def test_resolve_project_case_insensitive(
    client: AsyncClient, test_project: Project, v2_projects_url
):
    """Test resolving a project by name is case-insensitive."""
    resolve_data = {"identifier": test_project.name.upper()}
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=resolve_data)

    assert response.status_code == 200
    resolved = ProjectResolveResponse.model_validate(response.json())
    assert resolved.external_id == test_project.external_id
    assert resolved.name == test_project.name


@pytest.mark.asyncio
async def test_resolve_project_not_found(client: AsyncClient, v2_projects_url):
    """Test resolving a non-existent project returns 404."""
    resolve_data = {"identifier": "nonexistent-project"}
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=resolve_data)

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


@pytest.mark.asyncio
async def test_resolve_project_not_found_fresh_install_names_setup_command(
    client: AsyncClient, v2_projects_url, project_repository, session_maker
):
    """#974 follow-up: a fresh install fails its first read with a bare not-found.

    config.json bootstraps a "main" default before any reconciliation has created
    database rows (the one-shot CLI never runs the server lifespan), so resolving
    the configured default 404s. With an empty projects table the error must point
    at first-run setup instead of reading like a broken install.
    """
    for project in await _find_projects(project_repository, session_maker):
        await _delete_project(project_repository, session_maker, project.id)

    response = await client.request(
        "QUERY", f"{v2_projects_url}/resolve", json={"identifier": "main"}
    )

    assert response.status_code == 404
    detail = response.json()["detail"]
    assert detail.startswith("Project not found: 'main'")
    assert "basic-memory project add" in detail


@pytest.mark.asyncio
async def test_resolve_project_not_found_with_projects_keeps_plain_message(
    client: AsyncClient, test_project: Project, v2_projects_url
):
    """A miss against a populated projects table stays a plain not-found."""
    response = await client.request(
        "QUERY", f"{v2_projects_url}/resolve", json={"identifier": "nonexistent-project"}
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Project not found: 'nonexistent-project'"


@pytest.mark.asyncio
async def test_resolve_project_empty_identifier(client: AsyncClient, v2_projects_url):
    """Test resolving with empty identifier returns 422."""
    resolve_data = {"identifier": ""}
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=resolve_data)

    assert response.status_code == 422  # Validation error


async def _resolve(
    client: AsyncClient, v2_projects_url: str, body: dict[str, Any]
) -> ProjectResolveResponse:
    """Send one resolve request and return its validated answer."""
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=body)
    assert response.status_code == 200, response.text
    return ProjectResolveResponse.model_validate(response.json())


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["external_id", "permalink", "name"])
async def test_resolve_project_reports_the_typed_kind(
    client: AsyncClient, test_project: Project, v2_projects_url, kind: str
):
    """A typed lookup resolves by exactly the kind named and reports it."""
    from basic_memory.utils import generate_permalink

    value = {
        "external_id": test_project.external_id,
        "permalink": generate_permalink(test_project.name),
        # The name kind stays case-insensitive, like the legacy name step.
        "name": test_project.name.upper(),
    }[kind]

    resolved = await _resolve(client, v2_projects_url, {"kind": kind, "value": value})

    assert resolved.external_id == test_project.external_id
    assert resolved.resolution_method == kind


@pytest.mark.asyncio
async def test_resolve_project_typed_kind_keeps_a_uuid_shaped_name_a_name(
    client: AsyncClient, test_project: Project, project_service, v2_projects_url
):
    """Three lookups of one UUID-shaped value answer three different ways.

    A typed value is the caller's exact identifier: a project *named* the UUID
    string resolves by the name kind, the UUID itself resolves by the external id
    kind, and the legacy body keeps external id first.
    """
    uuid_shaped_name = str(test_project.external_id)
    await project_service.add_project(uuid_shaped_name, "/tmp/uuid-named-project")

    by_name = await _resolve(client, v2_projects_url, {"kind": "name", "value": uuid_shaped_name})
    by_external_id = await _resolve(
        client, v2_projects_url, {"kind": "external_id", "value": uuid_shaped_name}
    )
    legacy = await _resolve(client, v2_projects_url, {"identifier": uuid_shaped_name})

    assert by_name.name == uuid_shaped_name
    assert by_name.external_id != test_project.external_id
    assert by_external_id.external_id == test_project.external_id
    assert by_external_id.resolution_method == "external_id"
    assert legacy.external_id == test_project.external_id
    assert legacy.resolution_method == "external_id"


@pytest.mark.asyncio
async def test_resolve_project_typed_kind_has_no_fallback(
    client: AsyncClient, project_service, v2_projects_url
):
    """A typed miss is a miss: no other kind, no permalink normalisation."""
    await project_service.add_project("Typed Name", "/tmp/typed-name")

    by_permalink = await _resolve(
        client, v2_projects_url, {"kind": "permalink", "value": "typed-name"}
    )
    assert by_permalink.name == "Typed Name"
    assert by_permalink.resolution_method == "permalink"

    # "typed-name" is the permalink, not the name, so the name kind misses.
    by_name_miss = await client.request(
        "QUERY",
        f"{v2_projects_url}/resolve",
        json={"kind": "name", "value": "typed-name"},
    )
    assert by_name_miss.status_code == 404

    by_name = await _resolve(client, v2_projects_url, {"kind": "name", "value": "typed name"})
    assert by_name.name == "Typed Name"

    # No generate_permalink on a typed permalink: "Typed Name" is not a permalink.
    by_permalink_miss = await client.request(
        "QUERY",
        f"{v2_projects_url}/resolve",
        json={"kind": "permalink", "value": "Typed Name"},
    )
    assert by_permalink_miss.status_code == 404


@pytest.mark.asyncio
async def test_resolve_project_typed_value_is_never_split(
    client: AsyncClient, project_service, v2_projects_url
):
    """A typed value with a ``/`` is one identifier, not a workspace/project form."""
    await project_service.add_project("team/ledger", "/tmp/team-ledger")

    by_name = await _resolve(client, v2_projects_url, {"kind": "name", "value": "team/ledger"})
    assert by_name.name == "team/ledger"

    by_segment = await client.request(
        "QUERY", f"{v2_projects_url}/resolve", json={"kind": "name", "value": "ledger"}
    )
    assert by_segment.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "decoy", "name_path", "decoy_path", "non_matching_value"),
    [
        ("sales_2026", "salesX2026", "/tmp/sales-2026", "/tmp/salesx2026", "sales 2026"),
        (
            "growth%plan",
            "growthXplan",
            "/tmp/growth-plan-project",
            "/tmp/growthxplan",
            "growth-plan",
        ),
    ],
    ids=["underscore", "percent"],
)
async def test_resolve_project_typed_name_matches_wildcards_literally(
    client: AsyncClient,
    project_service,
    v2_projects_url,
    name: str,
    decoy: str,
    name_path: str,
    decoy_path: str,
    non_matching_value: str,
):
    """A typed name matches literally: LIKE's `%` and `_` are name characters.

    Two projects sit beside each other whose names differ only where the wildcard
    would match, so a wildcard-tolerant lookup answers with one or both of them.
    """
    await project_service.add_project(name, name_path)
    await project_service.add_project(decoy, decoy_path)

    exact = await _resolve(client, v2_projects_url, {"kind": "name", "value": name})
    assert exact.name == name
    assert exact.resolution_method == "name"

    # Case-insensitivity is preserved on the literal path.
    upper = await _resolve(client, v2_projects_url, {"kind": "name", "value": name.upper()})
    assert upper.name == name
    assert upper.external_id == exact.external_id

    decoy_answer = await _resolve(client, v2_projects_url, {"kind": "name", "value": decoy})
    assert decoy_answer.name == decoy
    assert decoy_answer.external_id != exact.external_id

    # The wildcard is not a pattern: it matches neither other name nor itself.
    miss = await client.request(
        "QUERY",
        f"{v2_projects_url}/resolve",
        json={"kind": "name", "value": non_matching_value},
    )
    assert miss.status_code == 404

    # The legacy body keeps its wildcard-tolerant behaviour, on the same project.
    legacy = await _resolve(client, v2_projects_url, {"identifier": name})
    assert legacy.external_id == exact.external_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"identifier": "x", "kind": "name", "value": "x"},
        {"identifier": "x", "kind": "name"},
        {"identifier": "x", "value": "x"},
        {"kind": "name"},
        {"value": "x"},
        {},
        {"identifier": "x", "bogus": 1},
    ],
)
async def test_resolve_project_rejects_mixed_and_partial_bodies(
    client: AsyncClient, v2_projects_url, body: dict[str, Any]
):
    """One closed request shape: mixed, partial and unknown keys are 422."""
    response = await client.request("QUERY", f"{v2_projects_url}/resolve", json=body)

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_resolve_project_typed_miss_keeps_the_404_contract(
    client: AsyncClient, test_project: Project, v2_projects_url
):
    """A typed miss answers with the same not-found detail as the legacy body."""
    response = await client.request(
        "QUERY",
        f"{v2_projects_url}/resolve",
        json={"kind": "name", "value": "nonexistent-project"},
    )

    assert response.status_code == 404
    assert response.json()["detail"] == "Project not found: 'nonexistent-project'"


class _RecordingCounter:
    """Stands in for a logfire metric counter and keeps what it recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, dict[str, str]]] = []

    def add(self, amount: int, attributes: dict[str, str]) -> None:
        self.calls.append((amount, attributes))


@pytest.mark.asyncio
async def test_resolve_project_counts_request_forms_without_identifiers(
    client: AsyncClient, test_project: Project, v2_projects_url, monkeypatch
):
    """The legacy-use counter labels form and kind, never the identifier."""
    from importlib import import_module

    # The routers package rebinds `project_router` to the APIRouter, so the module
    # holding the counter is reached by import_module, not attribute access.
    project_router_module = import_module("basic_memory.api.v2.routers.project_router")

    counter = _RecordingCounter()
    monkeypatch.setattr(project_router_module, "_project_resolve_requests", counter)

    await _resolve(client, v2_projects_url, {"identifier": test_project.name})
    await _resolve(
        client,
        v2_projects_url,
        {"kind": "name", "value": test_project.name.upper()},
    )

    assert counter.calls == [
        (1, {"form": "legacy", "kind": "none"}),
        (1, {"form": "typed", "kind": "name"}),
    ]
    recorded = repr(counter.calls)
    assert test_project.name not in recorded
    assert test_project.external_id not in recorded


@pytest.mark.asyncio
async def test_obsolete_proxy_project_alias_is_gone(
    client: AsyncClient,
    test_project: Project,
):
    """The obsolete /proxy/projects duplicate registration must not answer requests.

    `app.py` used to include the project router a second time under
    `/proxy/projects`, which published a parallel set of project endpoints at
    `/proxy/projects/projects/...`. Only the canonical `/v2/projects` routes remain.
    """
    listed = await client.get("/proxy/projects/projects/")
    created = await client.post(
        "/proxy/projects/projects/",
        json={"name": "proxy-project", "path": str(Path(test_project.path) / "proxy-project")},
    )
    fetched = await client.get(f"/proxy/projects/projects/{test_project.external_id}")

    assert listed.status_code == 404
    assert created.status_code == 404
    assert fetched.status_code == 404


@pytest.mark.asyncio
async def test_obsolete_proxy_project_resolve_is_gone(
    client: AsyncClient,
    test_project: Project,
):
    """The QUERY resolve alias under /proxy/projects is gone too."""
    response = await client.request(
        "QUERY",
        "/proxy/projects/projects/resolve",
        json={"identifier": test_project.name},
    )

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_canonical_project_routes_still_work(
    client: AsyncClient,
    test_project: Project,
    v2_projects_url,
):
    """Removing the alias leaves every canonical project route answering as before."""
    listed = await client.get(f"{v2_projects_url}/")
    fetched = await client.get(f"{v2_projects_url}/{test_project.external_id}")
    resolved = await client.request(
        "QUERY",
        f"{v2_projects_url}/resolve",
        json={"identifier": test_project.name},
    )

    assert listed.status_code == 200
    assert fetched.status_code == 200
    assert ProjectItem.model_validate(fetched.json()).external_id == test_project.external_id
    assert resolved.status_code == 200
    assert (
        ProjectResolveResponse.model_validate(resolved.json()).external_id
        == test_project.external_id
    )


def test_openapi_exposes_only_canonical_project_routes(app: FastAPI):
    """The generated schema must publish the project routes once, under /v2/projects."""
    paths = app.openapi()["paths"]
    project_paths = {
        path
        for path, operations in paths.items()
        if any(
            "project_management-v2" in operation.get("tags", [])
            for operation in operations.values()
        )
    }

    assert project_paths == {
        "/v2/projects/",
        "/v2/projects/config/sync",
        "/v2/projects/{project_id}",
        "/v2/projects/{project_id}/info",
        "/v2/projects/{project_id}/index",
        "/v2/projects/{project_id}/doctor",
        "/v2/projects/{project_id}/status",
        "/v2/projects/{project_id}/changes",
        "/v2/projects/{project_id}/default",
    }
    assert not [path for path in paths if path.startswith("/proxy")]
    # QUERY cannot be described by OpenAPI, so resolve stays out of the schema.
    assert "/v2/projects/resolve" not in paths


@pytest.mark.asyncio
async def test_projects_report_the_checksum_policy(
    client: AsyncClient, test_project: Project, v2_projects_url, app_config
):
    """The project listing and the single-project read both carry the server policy.

    The cross-project mover reads it from the source project before it copies a note,
    so both builders must fill it.
    """
    response = await client.get(f"{v2_projects_url}/")
    assert response.status_code == 200
    listed = {p["name"]: p for p in response.json()["projects"]}
    assert listed[test_project.name]["require_note_checksum"] is False

    response = await client.get(f"{v2_projects_url}/{test_project.external_id}")
    assert response.status_code == 200
    assert response.json()["require_note_checksum"] is False

    app_config.require_note_checksum = True

    response = await client.get(f"{v2_projects_url}/")
    listed = {p["name"]: p for p in response.json()["projects"]}
    assert listed[test_project.name]["require_note_checksum"] is True

    response = await client.get(f"{v2_projects_url}/{test_project.external_id}")
    assert response.json()["require_note_checksum"] is True
