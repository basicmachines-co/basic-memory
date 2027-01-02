"""Directory moves accept each note's move and move regular files' stored bytes."""

import os
from hashlib import sha256
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.models import Entity, NoteContent, Project


async def test_directory_move_carries_accepted_note_content_and_regular_file_bytes(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """The note's accepted content follows it, so nothing can write it back at the old path."""
    _, session_maker = engine_factory
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    created = await client.post(
        f"{base}/write",
        json={"note": {"title": "Plan", "directory": "drafts", "content": "- [a] stays put"}},
    )
    assert created.json()["kind"] == "created", created.text
    home = Path(test_project.path)
    image_bytes = b"\x89PNG\r\n\x1a\nnot really a png"
    (home / "drafts/diagram.png").write_bytes(image_bytes)
    async with db.scoped_session(session_maker) as session:
        session.add(
            Entity(
                project_id=test_project.id,
                title="diagram.png",
                note_type="file",
                content_type="image/png",
                file_path="drafts/diagram.png",
                checksum=sha256(image_bytes).hexdigest(),
            )
        )

    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": "drafts", "destination_directory": "archive/drafts"},
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["failed_moves"] == 0, result["errors"]
    assert sorted(result["moved_files"]) == ["archive/drafts/Plan.md", "archive/drafts/diagram.png"]

    async with db.scoped_session(session_maker) as session:
        note_content = await session.scalar(
            select(NoteContent)
            .join(Entity, Entity.id == NoteContent.entity_id)
            .where(Entity.title == "Plan")
        )
    assert note_content is not None
    # The accepted move recorded a new revision at the new path; before, only the
    # entity moved and note_content kept the old path and revision.
    assert (note_content.file_path, note_content.db_version) == ("archive/drafts/Plan.md", 2)
    assert (home / "archive/drafts/Plan.md").read_text().endswith("- [a] stays put")
    assert not (home / "drafts/Plan.md").exists()
    assert (home / "archive/drafts/diagram.png").read_bytes() == image_bytes
    assert not (home / "drafts/diagram.png").exists()


async def test_directory_move_reports_a_refused_note_and_moves_the_rest(
    client: AsyncClient,
    test_project: Project,
) -> None:
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    for title, directory in (("Clash", "drafts"), ("Fine", "drafts"), ("Clash", "archive")):
        created = await client.post(
            f"{base}/write",
            json={"note": {"title": title, "directory": directory, "content": title}},
        )
        assert created.json()["kind"] == "created", created.text

    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": "drafts", "destination_directory": "archive"},
    )

    result = response.json()
    assert result["moved_files"] == ["archive/Fine.md"]
    assert [error["path"] for error in result["errors"]] == ["drafts/Clash.md"]
    assert (result["successful_moves"], result["failed_moves"]) == (1, 1)


async def test_directory_move_reports_where_each_note_landed(
    client: AsyncClient,
    test_project: Project,
) -> None:
    """A note can adopt an existing folder's casing, and the result names its real path."""
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    for title, directory in (("Plan", "drafts"), ("Existing", "Archive")):
        created = await client.post(
            f"{base}/write",
            json={"note": {"title": title, "directory": directory, "content": title}},
        )
        assert created.json()["kind"] == "created", created.text

    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": "drafts", "destination_directory": "archive"},
    )

    result = response.json()
    assert result["moved_files"] == ["Archive/Plan.md"], result
    assert (Path(test_project.path) / "Archive/Plan.md").exists()


async def test_directory_move_keeps_paths_below_a_case_variant_source(
    client: AsyncClient,
    test_project: Project,
    db_backend: str,
) -> None:
    """SQLite matches the source folder in any casing; the path below it must survive."""
    if db_backend != "sqlite":
        pytest.skip("Postgres LIKE is case-sensitive, so a case-variant source matches nothing")
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    created = await client.post(
        f"{base}/write",
        json={"note": {"title": "Plan", "directory": "Drafts/sub", "content": "Plan"}},
    )
    assert created.json()["kind"] == "created", created.text

    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": "drafts", "destination_directory": "archive"},
    )

    result = response.json()
    assert result["failed_moves"] == 0, result["errors"]
    assert result["moved_files"] == ["archive/sub/Plan.md"]


async def test_notes_and_regular_files_land_in_the_same_existing_folder(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    """One casing for the whole move, so a case-variant destination never splits it."""
    _, session_maker = engine_factory
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    for title, directory in (("Plan", "drafts"), ("Existing", "Archive")):
        created = await client.post(
            f"{base}/write",
            json={"note": {"title": title, "directory": directory, "content": title}},
        )
        assert created.json()["kind"] == "created", created.text
    home = Path(test_project.path)
    image_bytes = b"\x89PNG\r\n\x1a\ndiagram"
    (home / "drafts/diagram.png").write_bytes(image_bytes)
    async with db.scoped_session(session_maker) as session:
        session.add(
            Entity(
                project_id=test_project.id,
                title="diagram.png",
                note_type="file",
                content_type="image/png",
                file_path="drafts/diagram.png",
                checksum=sha256(image_bytes).hexdigest(),
            )
        )

    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": "drafts", "destination_directory": "archive"},
    )

    result = response.json()
    assert result["failed_moves"] == 0, result["errors"]
    assert sorted(result["moved_files"]) == ["Archive/Plan.md", "Archive/diagram.png"]
    assert (home / "Archive/diagram.png").read_bytes() == image_bytes


@pytest.mark.parametrize("source,sibling", [("team_a", "teamXa")])
async def test_directory_move_treats_sql_wildcards_as_literal_path_characters(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    source: str,
    sibling: str,
) -> None:
    """A folder name cannot select and move accepted notes from a sibling folder."""
    _, session_maker = engine_factory
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    for title, directory in (("Inside", f"{source}/sub"), ("Untouched", sibling)):
        created = await client.post(
            f"{base}/write",
            json={"note": {"title": title, "directory": directory, "content": title}},
        )
        assert created.json()["kind"] == "created", created.text
    home = Path(test_project.path)
    sibling_bytes = (home / sibling / "Untouched.md").read_bytes()

    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": source, "destination_directory": "archive"},
    )

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["moved_files"] == ["archive/sub/Inside.md"], result
    assert result["failed_moves"] == 0, result
    assert (home / sibling / "Untouched.md").read_bytes() == sibling_bytes
    assert not (home / source / "sub/Inside.md").exists()
    assert (home / "archive/sub/Inside.md").read_text().endswith("Inside")
    async with db.scoped_session(session_maker) as session:
        sibling_note = await session.scalar(
            select(NoteContent)
            .join(Entity, Entity.id == NoteContent.entity_id)
            .where(Entity.title == "Untouched")
        )
        assert sibling_note is not None
        assert (sibling_note.file_path, sibling_note.db_version) == (f"{sibling}/Untouched.md", 1)


async def test_directory_move_reports_files_the_index_does_not_know(
    client: AsyncClient,
    test_project: Project,
) -> None:
    """An unindexed file stays behind, so the move must not be reported as complete."""
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    created = await client.post(
        f"{base}/write",
        json={"note": {"title": "Plan", "directory": "drafts", "content": "Plan"}},
    )
    assert created.json()["kind"] == "created", created.text
    home = Path(test_project.path)
    (home / "drafts/sub").mkdir()
    for file_path in ("drafts/new.md", "drafts/sub/notes.txt", "drafts/.DS_Store", "other.md"):
        (home / file_path).write_text("unindexed")

    # The destination is inside the source: a moved note must not look left behind.
    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": "drafts", "destination_directory": "drafts/2025"},
    )

    result = response.json()
    assert result["moved_files"] == ["drafts/2025/Plan.md"], result
    assert [error["path"] for error in result["errors"]] == [
        "drafts/new.md",
        "drafts/sub/notes.txt",
    ]
    assert all("not indexed yet" in error["error"] for error in result["errors"])
    counts = (result["total_files"], result["successful_moves"], result["failed_moves"])
    assert counts == (3, 1, 2)
    assert (home / "drafts/new.md").read_text() == "unindexed"


async def test_directory_move_reports_a_folder_with_only_unindexed_files(
    client: AsyncClient,
    test_project: Project,
) -> None:
    home = Path(test_project.path)
    (home / "drafts").mkdir()
    (home / "drafts/new.md").write_text("unindexed")

    response = await client.post(
        f"/v2/projects/{test_project.external_id}/knowledge/move-directory",
        json={"source_directory": "drafts", "destination_directory": "archive"},
    )

    result = response.json()
    assert (result["total_files"], result["failed_moves"]) == (1, 1), result
    assert not (home / "archive").exists()


async def test_directory_move_does_not_scan_outside_the_project(
    client: AsyncClient,
    test_project: Project,
) -> None:
    outside = Path(test_project.path).parent / "outside"
    outside.mkdir()
    (outside / "secret.md").write_text("not in the project")
    (Path(test_project.path) / "link").symlink_to(outside, target_is_directory=True)

    for source in ("../outside", "link"):
        response = await client.post(
            f"/v2/projects/{test_project.external_id}/knowledge/move-directory",
            json={"source_directory": source, "destination_directory": "archive"},
        )
        assert "secret.md" not in response.text


async def test_directory_move_scans_the_source_as_the_index_spells_it(
    client: AsyncClient,
    test_project: Project,
) -> None:
    """The caller's casing can name no folder at all, or a second one, or the same one."""
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    created = await client.post(
        f"{base}/write",
        json={"note": {"title": "Plan", "directory": "Drafts", "content": "Plan"}},
    )
    assert created.json()["kind"] == "created", created.text
    home = Path(test_project.path)
    (home / "Drafts/new.md").write_text("unindexed")

    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": "drafts", "destination_directory": "archive"},
    )

    result = response.json()
    # Postgres matches the source only in its own casing, so there nothing moves.
    if result["moved_files"]:
        assert [error["path"] for error in result["errors"]] == ["Drafts/new.md"], result


async def test_directory_move_reports_a_file_that_differs_only_in_case(
    client: AsyncClient,
    test_project: Project,
) -> None:
    base = f"/v2/projects/{test_project.external_id}/knowledge"
    created = await client.post(
        f"{base}/write",
        json={"note": {"title": "Plan", "directory": "drafts", "content": "Plan"}},
    )
    assert created.json()["kind"] == "created", created.text
    home = Path(test_project.path)
    if (home / "drafts/plan.md").exists():
        # One file with a stale casing in the index: it moves, so nothing is left behind.
        (home / "drafts/Plan.md").rename(home / "drafts/plan.md")
        left_behind = []
    else:
        (home / "drafts/plan.md").write_text("unindexed")
        left_behind = ["drafts/plan.md"]

    response = await client.post(
        f"{base}/move-directory",
        json={"source_directory": "drafts", "destination_directory": "archive"},
    )

    result = response.json()
    assert result["successful_moves"] == 1, result
    assert [error["path"] for error in result["errors"]] == left_behind, result


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="needs a folder the test user can't read"
)
async def test_directory_move_reports_a_folder_it_cannot_read(
    client: AsyncClient,
    test_project: Project,
) -> None:
    locked = Path(test_project.path) / "drafts/locked"
    locked.mkdir(parents=True)
    (locked / "new.md").write_text("unindexed")
    locked.chmod(0)
    try:
        response = await client.post(
            f"/v2/projects/{test_project.external_id}/knowledge/move-directory",
            json={"source_directory": "drafts", "destination_directory": "archive"},
        )
    finally:
        locked.chmod(0o700)

    result = response.json()
    assert (result["total_files"], result["failed_moves"]) == (1, 1), result
    assert result["errors"][0]["path"] == "drafts/locked"
    assert "could not be read" in result["errors"][0]["error"]
