"""A local note write refuses an unwritable destination before it accepts anything.

The local runtime materializes the Markdown file after the accept commits. Before
the pre-accept probe, a destination the process could not write (a read-only
directory) produced a phantom note: 2xx, the text served by reads and search, and
no file (#2221). These tests pin the new refusal and the state it leaves behind.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, AsyncSession

import basic_memory.deps.services as services_module
import basic_memory.services.note_target_writability as note_target_writability
from basic_memory.repository.entity_repository import EntityRepository

# Root reads every directory as writable, so the real filesystem cases cannot fail
# for it. The dev box runs as an unprivileged user.
requires_unprivileged_user = pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0,
    reason="root can write a directory whatever its mode",
)

REFUSAL_TEXT = "is not writable by this process"


@pytest.fixture
def refusing_probe(monkeypatch: pytest.MonkeyPatch) -> str:
    """Make the probe refuse every target, so the test is deterministic."""

    def probe(base_path: Path, file_path: str) -> str:
        return (
            f"Cannot write '{base_path / file_path}': '{base_path}' {REFUSAL_TEXT} by this process"
        )

    monkeypatch.setattr(note_target_writability, "note_target_unwritable_reason", probe)
    return REFUSAL_TEXT


async def create_note(
    client: AsyncClient, v2_project_url: str, *, directory: str = "notes"
) -> dict[str, Any]:
    created = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Locked", "directory": directory, "content": "# Locked\n\nFirst"},
        params={"fast": False},
    )
    assert created.status_code == 202, created.text
    return created.json()


@pytest.mark.asyncio
async def test_create_into_an_unwritable_directory_stores_nothing(
    client: AsyncClient,
    v2_project_url: str,
    project_config,
    entity_repository: EntityRepository,
    session_maker: async_sessionmaker[AsyncSession],
    refusing_probe: str,
) -> None:
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Locked", "directory": "locked", "content": "# Locked\n\nBody"},
        params={"fast": False},
    )

    assert response.status_code == 403, response.text
    assert refusing_probe in response.json()["detail"]
    # No phantom note: nothing on disk and no accepted row to serve from a read.
    assert not (project_config.home / "locked" / "Locked.md").exists()
    async with session_maker() as session:
        assert await entity_repository.get_by_file_path(session, "locked/Locked.md") is None


@pytest.mark.asyncio
async def test_update_edit_and_move_refuse_an_unwritable_target(
    client: AsyncClient,
    v2_project_url: str,
    project_config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    note = await create_note(client, v2_project_url)
    source = project_config.home / note["file_path"]
    assert source.exists()
    original = source.read_text(encoding="utf-8")

    def refuse(base_path: Path, file_path: str) -> str:
        return f"Cannot write '{file_path}': '{base_path}' {REFUSAL_TEXT} by this process"

    monkeypatch.setattr(note_target_writability, "note_target_unwritable_reason", refuse)

    # A replace that renames into an unwritable directory.
    replaced = await client.put(
        f"{v2_project_url}/knowledge/entities/{note['external_id']}",
        json={"title": "Locked", "directory": "moved", "content": "# Locked\n\nReplaced"},
        params={"fast": False},
    )
    assert replaced.status_code == 403, replaced.text
    assert REFUSAL_TEXT in replaced.json()["detail"]
    assert not (project_config.home / "moved" / "Locked.md").exists()

    # An append edit.
    edited = await client.patch(
        f"{v2_project_url}/knowledge/entities/{note['external_id']}",
        json={"operation": "append", "content": "Appended"},
        params={"fast": False},
    )
    assert edited.status_code == 403, edited.text
    assert "Nothing was changed" not in edited.json()["detail"]

    # A move into an unwritable destination.
    moved = await client.put(
        f"{v2_project_url}/knowledge/entities/{note['external_id']}/move",
        json={"destination_path": "moved/Locked.md"},
        params={"fast": False},
    )
    assert moved.status_code == 403, moved.text
    assert not (project_config.home / "moved" / "Locked.md").exists()

    # Every refusal left the accepted note and its file exactly as they were.
    current = await client.get(f"{v2_project_url}/knowledge/entities/{note['external_id']}")
    assert current.status_code == 200, current.text
    assert current.json()["file_path"] == note["file_path"]
    assert source.exists()
    assert source.read_text(encoding="utf-8") == original


@pytest.mark.asyncio
async def test_create_into_a_new_nested_directory_still_succeeds(
    client: AsyncClient, v2_project_url: str, project_config
) -> None:
    """The probe judges the nearest existing ancestor: a new nested path is writable."""
    note = await create_note(client, v2_project_url, directory="deep/new/notes")

    assert note["file_path"] == "deep/new/notes/Locked.md"
    current = await client.get(f"{v2_project_url}/knowledge/entities/{note['external_id']}")
    assert current.status_code == 200, current.text
    assert current.json()["file_path"] == "deep/new/notes/Locked.md"


@pytest.mark.asyncio
async def test_cloud_runtime_never_probes_the_filesystem(
    client: AsyncClient, v2_project_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the local source-of-truth flag off, nothing stats the project's disk."""

    def probe_must_not_run(base_path: Path, file_path: str) -> str:
        raise AssertionError("a DB-first runtime must not probe the filesystem")

    monkeypatch.setattr(
        note_target_writability, "note_target_unwritable_reason", probe_must_not_run
    )

    # The local API builds its dependencies with the guard on; a cloud runtime
    # builds the same dataclass with it off. Patch the construction rather than the
    # built service, so the request resolves exactly as a cloud one would.
    local_dependencies = services_module.AcceptedNoteMutationDependencies

    def db_first_dependencies(*args: Any, **kwargs: Any) -> Any:
        kwargs["verify_storage_absent_on_create"] = False
        return local_dependencies(*args, **kwargs)

    monkeypatch.setattr(services_module, "AcceptedNoteMutationDependencies", db_first_dependencies)

    created = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": "Cloud", "directory": "locked", "content": "# Cloud"},
        params={"fast": False},
    )

    assert created.status_code == 202, created.text


@requires_unprivileged_user
@pytest.mark.asyncio
async def test_real_read_only_directory_refuses_the_write(
    client: AsyncClient, v2_project_url: str, project_config
) -> None:
    locked = project_config.home / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    try:
        response = await client.post(
            f"{v2_project_url}/knowledge/entities",
            json={"title": "Locked", "directory": "locked", "content": "# Locked"},
            params={"fast": False},
        )
    finally:
        locked.chmod(0o755)

    assert response.status_code == 403, response.text
    assert str(locked) in response.json()["detail"]
    assert list(locked.iterdir()) == []
