"""Local filesystem execution for deterministic Wiki projections."""

from datetime import UTC, datetime
from hashlib import sha256
import sys

import pytest

from basic_memory import db
from basic_memory.index.local_wiki_projection import (
    LocalWikiState,
    LocalWikiWriteConflict,
    apply_local_wiki_projection,
    inspect_local_wiki_projection,
)
from basic_memory.index.local_project import LocalProjectIndexScan
import basic_memory.index.local_wiki_projection as local_wiki_projection
from basic_memory.models import AcceptedProjectNoteChange, Project

# A folder name the Wiki refuses yet every platform can store. The Wiki rejects any
# path with boundary whitespace, and this spelling puts the space at the *front*:
# Win32 keeps leading spaces in a name and trims trailing ones, so the historical
# `Claude Ideas ` folder cannot be created here without the name silently becoming
# `Claude Ideas` and the skip never being exercised. The seeding helper below fails
# loudly if a filesystem ever renames this name too.
UNPORTABLE_FOLDER = " Claude Ideas"


def _seed_unportable_folder(root):
    """Create the unportable folder, proving the filesystem kept its name."""
    folder = root / UNPORTABLE_FOLDER
    folder.mkdir()
    assert folder.name in {path.name for path in root.iterdir()}
    return folder


@pytest.mark.asyncio
async def test_local_wiki_rebuild_is_idempotent(config_home, session_maker, test_project):
    guide = config_home / "guides" / "getting-started.md"
    guide.parent.mkdir()
    guide.write_text(
        "---\ntitle: Getting Started\npermalink: guides/getting-started\n---\n\n# Start\n",
        encoding="utf-8",
    )
    (config_home / "attachment.txt").write_text("not a note\n", encoding="utf-8")

    first = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert first.state is LocalWikiState.uninitialized
    assert [write.path for write in first.plan.writes] == [
        "guides/index.md",
        "guides/log.md",
        "index.md",
        "log.md",
    ]
    await apply_local_wiki_projection(first, session_maker=session_maker)
    initial_checksums = {
        path: sha256((config_home / path).read_bytes()).hexdigest()
        for path in ("guides/index.md", "guides/log.md", "index.md", "log.md")
    }

    second = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert second.state is LocalWikiState.current
    assert second.plan.writes == ()
    assert second.plan.result.unchanged == 4
    assert {
        path: sha256((config_home / path).read_bytes()).hexdigest() for path in initial_checksums
    } == initial_checksums
    assert "[[guides/index|Guides]]" in (config_home / "index.md").read_text()
    assert (
        "[[guides/getting-started|Getting Started]]"
        in (config_home / "guides" / "index.md").read_text()
    )


@pytest.mark.asyncio
async def test_local_wiki_includes_long_markdown_suffix(config_home, session_maker, test_project):
    note = config_home / "reference.markdown"
    note.write_text("---\ntitle: Reference\n---\n\n# Reference\n", encoding="utf-8")

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    root_index = next(write for write in inspection.plan.writes if write.path == "index.md")
    assert "[[test-project/reference|Reference]]" in root_index.content.decode("utf-8")


@pytest.mark.asyncio
async def test_local_wiki_uses_configured_canonical_fallback_permalink(
    config_home,
    session_maker,
    test_project,
):
    note = config_home / "reference.md"
    note.write_text("---\ntitle: Reference\n---\n\n# Reference\n", encoding="utf-8")

    inspection = await inspect_local_wiki_projection(
        test_project,
        session_maker=session_maker,
        include_project_permalinks=True,
    )

    root_index = next(write for write in inspection.plan.writes if write.path == "index.md")
    assert f"[[{test_project.permalink}/reference|Reference]]" in root_index.content.decode("utf-8")


@pytest.mark.asyncio
async def test_local_wiki_rejects_ignored_reserved_destination(
    config_home,
    session_maker,
    test_project,
):
    (config_home / ".gitignore").write_text("index.md\n", encoding="utf-8")
    (config_home / "note.md").write_text("# Note\n", encoding="utf-8")

    with pytest.raises(ValueError, match="reserved paths are ignored.*index.md"):
        await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert not (config_home / "index.md").exists()


@pytest.mark.asyncio
async def test_local_wiki_rejects_incomplete_filesystem_scan(
    config_home,
    session_maker,
    test_project,
    monkeypatch,
):
    (config_home / "note.md").write_text("# Note\n", encoding="utf-8")
    monkeypatch.setattr(
        local_wiki_projection,
        "scan_local_project_index_files",
        lambda *_args, **_kwargs: LocalProjectIndexScan(
            file_paths=("note.md",),
            unreadable_directories=("private",),
        ),
    )

    with pytest.raises(OSError, match="scan is incomplete.*private"):
        await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert not (config_home / "index.md").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Symlink setup requires extra privileges")
@pytest.mark.asyncio
async def test_local_wiki_rejects_source_tree_replaced_by_symlink(
    config_home,
    session_maker,
    test_project,
    tmp_path,
):
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = config_home / "linked"
    linked.mkdir()
    source_note = linked / "note.md"
    source_note.write_text("# Note\n", encoding="utf-8")

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    # A symlink changes the source-tree identity even when the note bytes are
    # unchanged, so the all-input preflight rejects the stale inspection.
    source_note.rename(outside / "note.md")
    linked.rmdir()
    linked.symlink_to(outside, target_is_directory=True)

    with pytest.raises(LocalWikiWriteConflict, match="inputs changed after planning"):
        await apply_local_wiki_projection(inspection, session_maker=session_maker)

    assert [path.name for path in outside.iterdir()] == ["note.md"]


@pytest.mark.skipif(sys.platform == "win32", reason="Symlink setup requires extra privileges")
def test_local_wiki_destination_guard_rejects_symlinked_parent(tmp_path):
    project_root = tmp_path / "project"
    project_root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (project_root / "linked").symlink_to(outside, target_is_directory=True)

    with pytest.raises(LocalWikiWriteConflict, match="crosses a symlink.*linked/index.md"):
        local_wiki_projection._require_safe_projection_destination(
            project_root=project_root,
            target=project_root / "linked" / "index.md",
            relative_path="linked/index.md",
        )


@pytest.mark.asyncio
async def test_local_wiki_reports_outdated_after_source_metadata_changes(
    config_home,
    session_maker,
    test_project,
):
    note = config_home / "note.md"
    note.write_text("---\ntitle: First\n---\n\n# Note\n", encoding="utf-8")
    initial = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    await apply_local_wiki_projection(initial, session_maker=session_maker)
    note.write_text("---\ntitle: Second\n---\n\n# Note\n", encoding="utf-8")

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert inspection.state is LocalWikiState.outdated
    assert [write.path for write in inspection.plan.writes] == ["index.md"]


@pytest.mark.asyncio
async def test_local_wiki_waits_for_pending_accepted_change(
    config_home,
    session_maker,
    test_project,
):
    note = config_home / "note.md"
    note.write_text("# Note\n", encoding="utf-8")
    async with db.scoped_session(session_maker) as session:
        project = await session.get(Project, test_project.id)
        assert project is not None
        project.partition_position = 1
        session.add(
            AcceptedProjectNoteChange(
                project_id=test_project.id,
                project_external_id=test_project.external_id,
                partition_position=1,
                entity_id=1,
                note_external_id="note-1",
                permalink="note",
                title="Note",
                operation="created",
                file_path="note.md",
                accepted_at=datetime.now(UTC),
                source="write_note",
            )
        )

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert inspection.state is LocalWikiState.partial
    assert inspection.plan.result.pending_materialization == (1,)
    with pytest.raises(LocalWikiWriteConflict, match="materialized changes: 1"):
        await apply_local_wiki_projection(inspection, session_maker=session_maker)


@pytest.mark.asyncio
async def test_local_wiki_leaves_a_user_owned_reserved_document_alone(
    config_home,
    session_maker,
    test_project,
):
    existing = config_home / "index.md"
    existing.write_text("# My hand-written index\n", encoding="utf-8")

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    # The person's index is left alone and reported; every other page still builds.
    assert inspection.state is LocalWikiState.uninitialized
    assert [write.path for write in inspection.plan.writes] == ["log.md"]
    assert [document.path for document in inspection.plan.result.user_documents] == ["index.md"]
    assert inspection.plan.result.conflicts == ()
    await apply_local_wiki_projection(inspection, session_maker=session_maker)
    assert existing.read_text(encoding="utf-8") == "# My hand-written index\n"

    rebuilt = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    assert rebuilt.state is LocalWikiState.current
    assert rebuilt.plan.writes == ()


@pytest.mark.asyncio
async def test_local_wiki_is_current_when_both_root_pages_are_the_users(
    config_home,
    session_maker,
    test_project,
):
    (config_home / "index.md").write_text("# My index\n", encoding="utf-8")
    (config_home / "log.md").write_text("# My log\n", encoding="utf-8")

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    # Nothing is left for the Wiki to write, so validation must be able to pass.
    assert inspection.plan.writes == ()
    assert inspection.state is LocalWikiState.current


@pytest.mark.asyncio
async def test_local_wiki_checks_every_reserved_path_before_writing(
    config_home,
    session_maker,
    test_project,
):
    note = config_home / "note.md"
    note.write_text("# Note\n", encoding="utf-8")
    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    (config_home / "log.md").write_text("concurrent edit\n", encoding="utf-8")

    with pytest.raises(LocalWikiWriteConflict, match="projection inputs changed"):
        await apply_local_wiki_projection(inspection, session_maker=session_maker)

    # The preflight sees the later log.md conflict before creating index.md.
    assert not (config_home / "index.md").exists()
    assert (config_home / "log.md").read_text(encoding="utf-8") == "concurrent edit\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent_change", ["changed", "missing"])
async def test_local_wiki_refuses_changed_existing_reserved_document(
    config_home,
    session_maker,
    test_project,
    concurrent_change,
):
    note = config_home / "note.md"
    note.write_text("---\ntitle: First\n---\n\n# Note\n", encoding="utf-8")
    initial = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    await apply_local_wiki_projection(initial, session_maker=session_maker)
    note.write_text("---\ntitle: Second\n---\n\n# Note\n", encoding="utf-8")
    update = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    index_path = config_home / "index.md"
    if concurrent_change == "changed":
        index_path.write_text("concurrent edit\n", encoding="utf-8")
    else:
        index_path.unlink()

    with pytest.raises(LocalWikiWriteConflict, match="projection inputs changed"):
        await apply_local_wiki_projection(update, session_maker=session_maker)


@pytest.mark.asyncio
async def test_local_wiki_preflights_unchanged_reserved_documents(
    config_home,
    session_maker,
    test_project,
):
    note = config_home / "note.md"
    note.write_text("---\ntitle: First\n---\n\n# Note\n", encoding="utf-8")
    initial = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    await apply_local_wiki_projection(initial, session_maker=session_maker)
    original_index = (config_home / "index.md").read_bytes()

    note.write_text("---\ntitle: Second\n---\n\n# Note\n", encoding="utf-8")
    update = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    assert [write.path for write in update.plan.writes] == ["index.md"]
    (config_home / "log.md").write_text("concurrent edit\n", encoding="utf-8")

    with pytest.raises(LocalWikiWriteConflict, match="projection inputs changed"):
        await apply_local_wiki_projection(update, session_maker=session_maker)

    assert (config_home / "index.md").read_bytes() == original_index


@pytest.mark.asyncio
async def test_local_wiki_refuses_source_note_changed_after_planning(
    config_home,
    session_maker,
    test_project,
):
    note = config_home / "note.md"
    note.write_text("# First\n", encoding="utf-8")
    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    note.write_text("# Second\n", encoding="utf-8")

    with pytest.raises(LocalWikiWriteConflict, match="projection inputs changed"):
        await apply_local_wiki_projection(inspection, session_maker=session_maker)

    assert not (config_home / "index.md").exists()


@pytest.mark.asyncio
async def test_local_wiki_refuses_ignore_rules_changed_after_planning(
    config_home,
    session_maker,
    test_project,
):
    (config_home / "note.md").write_text("# Note\n", encoding="utf-8")
    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    (config_home / ".gitignore").write_text("index.md\n", encoding="utf-8")

    with pytest.raises(LocalWikiWriteConflict, match="projection inputs changed"):
        await apply_local_wiki_projection(inspection, session_maker=session_maker)

    assert not (config_home / "index.md").exists()


@pytest.mark.asyncio
async def test_local_wiki_refuses_journal_advanced_after_planning(
    config_home,
    session_maker,
    test_project,
):
    note = config_home / "note.md"
    note.write_text("# Note\n", encoding="utf-8")
    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    async with db.scoped_session(session_maker) as session:
        project = await session.get(Project, test_project.id)
        assert project is not None
        project.partition_position = 1
        session.add(
            AcceptedProjectNoteChange(
                project_id=test_project.id,
                project_external_id=test_project.external_id,
                partition_position=1,
                entity_id=1,
                note_external_id="note-1",
                permalink="note",
                title="Note",
                operation="updated",
                file_path="note.md",
                accepted_at=datetime.now(UTC),
                source="write_note",
            )
        )

    with pytest.raises(LocalWikiWriteConflict, match="projection inputs changed"):
        await apply_local_wiki_projection(inspection, session_maker=session_maker)

    assert not (config_home / "index.md").exists()


@pytest.mark.asyncio
async def test_local_wiki_rejects_noncanonical_reserved_filename(
    config_home,
    session_maker,
    test_project,
):
    (config_home / "Index.md").write_text(
        """---
generated:
  by: Basic Memory Wiki Projector
bm:
  profile: wiki/1
---
# Index
""",
        encoding="utf-8",
    )

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    # A stamped page with non-canonical casing is never rewritten: it is skipped.
    assert [document.path for document in inspection.plan.result.user_documents] == ["index.md"]
    assert "index.md" not in {write.path for write in inspection.plan.writes}


@pytest.mark.asyncio
async def test_local_wiki_treats_malformed_reserved_frontmatter_as_unowned(
    config_home,
    session_maker,
    test_project,
):
    (config_home / "index.md").write_text("---\ngenerated: [\n---\n", encoding="utf-8")

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert [document.path for document in inspection.plan.result.user_documents] == ["index.md"]
    assert "index.md" not in {write.path for write in inspection.plan.writes}


@pytest.mark.asyncio
async def test_local_wiki_requires_existing_project_directory(
    config_home,
    session_maker,
    test_project,
):
    async with db.scoped_session(session_maker) as session:
        project = await session.get(Project, test_project.id)
        assert project is not None
        project.path = str(config_home / "missing")

    with pytest.raises(ValueError, match="Local project directory does not exist"):
        await inspect_local_wiki_projection(test_project, session_maker=session_maker)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename",
    [
        "Session [Image 1].md",
        pytest.param(
            "Topic: Details.md",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="Windows cannot store colons in source filenames"
            ),
        ),
    ],
)
async def test_local_wiki_projects_existing_filename_without_rewriting_source(
    config_home,
    session_maker,
    test_project,
    filename,
):
    note = config_home / "notes" / filename
    note.parent.mkdir()
    content = b"---\ntitle: Accepted Title\npermalink: stable-address\n---\n\n# Body\n"
    note.write_bytes(content)

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    await apply_local_wiki_projection(inspection, session_maker=session_maker)

    assert note.read_bytes() == content
    assert "[[stable-address|Accepted Title]]" in (note.parent / "index.md").read_text()
    assert "[[notes/index|Notes]]" in (config_home / "index.md").read_text()
    replay = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    assert replay.state is LocalWikiState.current
    assert replay.plan.writes == ()


@pytest.mark.asyncio
async def test_local_wiki_skips_unportable_paths_instead_of_failing(
    config_home,
    session_maker,
    test_project,
):
    # A folder name with boundary whitespace cannot be written on Windows, so neither
    # the note in it nor the old move that mentions it may stop the rest of the
    # project from projecting. The space leads the name so every platform can store it;
    # the moved note's recorded `previous_file_path` keeps the historical trailing
    # space, which is the spelling indexed state from before the rule really holds.
    unportable = _seed_unportable_folder(config_home)
    (unportable / "wishlist.md").write_text("# Wishlist\n", encoding="utf-8")
    kept = config_home / "archive" / "claude-ideas"
    kept.mkdir(parents=True)
    (kept / "priorities.md").write_text("# Priorities\n", encoding="utf-8")
    async with db.scoped_session(session_maker) as session:
        project = await session.get(Project, test_project.id)
        assert project is not None
        project.partition_position = 1
        session.add(
            AcceptedProjectNoteChange(
                project_id=test_project.id,
                project_external_id=test_project.external_id,
                partition_position=1,
                entity_id=1,
                note_external_id="note-1",
                permalink="archive/claude-ideas/priorities",
                title="Priorities",
                operation="moved",
                file_path="archive/claude-ideas/priorities.md",
                previous_file_path="archive/Claude Ideas /priorities.md",
                accepted_at=datetime.now(UTC),
                materialized_at=datetime.now(UTC),
                source="move_note",
            )
        )

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    written = {write.path for write in inspection.plan.writes}
    assert "archive/claude-ideas/index.md" in written
    assert not any(path.startswith(UNPORTABLE_FOLDER) for path in written)
    assert inspection.plan.result.source_watermark == 1
    unportable_note = f"{UNPORTABLE_FOLDER}/wishlist.md"
    assert inspection.plan.result.warnings == (
        f"Wiki skipped {unportable_note}: "
        f"Wiki path must not contain boundary whitespace: {unportable_note}",
        "Wiki skipped archive/claude-ideas/priorities.md: "
        "Wiki path must not contain boundary whitespace: archive/Claude Ideas ",
    )
    await apply_local_wiki_projection(inspection, session_maker=session_maker)
    assert (config_home / "archive" / "claude-ideas" / "index.md").exists()


@pytest.mark.asyncio
async def test_local_wiki_refuses_skipped_note_permalink_changed_after_planning(
    config_home,
    session_maker,
    test_project,
):
    # A skipped note still reserves its permalink. If it changes to `log` between
    # planning and writing, the stale plan could let log.md take that identity.
    # The folder's space leads the name so every platform can store it.
    (config_home / "note.md").write_text("# Note\n", encoding="utf-8")
    unportable = _seed_unportable_folder(config_home)
    hub = unportable / "hub.md"
    hub.write_text("---\ntitle: Hub\npermalink: ideas/hub\n---\n\n# Hub\n", encoding="utf-8")
    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    hub.write_text("---\ntitle: Hub\npermalink: log\n---\n\n# Hub\n", encoding="utf-8")

    with pytest.raises(LocalWikiWriteConflict, match="projection inputs changed"):
        await apply_local_wiki_projection(inspection, session_maker=session_maker)

    assert not (config_home / "log.md").exists()


@pytest.mark.asyncio
async def test_local_wiki_keeps_user_reserved_name_note_identity_when_skipped(
    config_home,
    session_maker,
    test_project,
):
    # A user-written index.md in an unportable folder is still the user's note: its
    # permalink `log` must block the generated root log.md, not be dropped. The
    # folder's space leads the name so every platform can store it.
    (config_home / "note.md").write_text("# Note\n", encoding="utf-8")
    unportable = _seed_unportable_folder(config_home)
    (unportable / "index.md").write_text(
        "---\ntitle: My Index\npermalink: log\n---\n\n# Mine\n", encoding="utf-8"
    )

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert [conflict.path for conflict in inspection.plan.result.identity_collisions] == ["log.md"]
    assert "log.md" not in {write.path for write in inspection.plan.writes}


async def _journal_storage_delete(session_maker, test_project, *, position: int, path: str):
    """Journal a person's file delete the way local indexing records it."""
    async with db.scoped_session(session_maker) as session:
        project = await session.get(Project, test_project.id)
        assert project is not None
        project.partition_position = position
        session.add(
            AcceptedProjectNoteChange(
                project_id=test_project.id,
                project_external_id=test_project.external_id,
                partition_position=position,
                entity_id=position,
                note_external_id=f"page-{position}",
                permalink=path.removesuffix(".md"),
                title="Projects",
                operation="deleted",
                file_path=path,
                accepted_at=datetime.now(UTC),
                materialized_at=datetime.now(UTC),
                source="storage",
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deleted", "leftover"),
    [("index.md", "log.md"), ("log.md", "index.md")],
)
async def test_local_wiki_removes_a_folder_when_one_generated_page_is_deleted(
    config_home,
    session_maker,
    test_project,
    deleted,
    leftover,
):
    """Deleting a page of an emptied folder removes the folder, not rewrites the page (#2345)."""
    (config_home / "overview.md").write_text("# Overview\n", encoding="utf-8")
    folder = config_home / "projects"
    folder.mkdir()
    (folder / "plan.md").write_text("# Plan\n", encoding="utf-8")
    initial = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    await apply_local_wiki_projection(initial, session_maker=session_maker)
    (folder / "plan.md").rename(config_home / "plan.md")
    emptied = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    await apply_local_wiki_projection(emptied, session_maker=session_maker)
    assert "[[projects/index|Projects]]" in (config_home / "index.md").read_text()

    (folder / deleted).unlink()
    await _journal_storage_delete(
        session_maker, test_project, position=1, path=f"projects/{deleted}"
    )
    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)

    assert inspection.state is LocalWikiState.outdated
    assert [delete.path for delete in inspection.plan.deletes] == [f"projects/{leftover}"]
    assert not any(write.path.startswith("projects/") for write in inspection.plan.writes)
    applied = await apply_local_wiki_projection(inspection, session_maker=session_maker)

    assert applied.deleted_paths == (f"projects/{leftover}",)
    assert not folder.exists()
    assert "[[projects/index|Projects]]" not in (config_home / "index.md").read_text()
    replay = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    assert replay.state is LocalWikiState.current
    assert replay.plan.writes == ()
    assert replay.plan.deletes == ()


@pytest.mark.asyncio
async def test_local_wiki_refuses_a_delete_whose_page_changed_after_planning(
    config_home,
    session_maker,
    test_project,
):
    (config_home / "overview.md").write_text("# Overview\n", encoding="utf-8")
    folder = config_home / "projects"
    folder.mkdir()
    (folder / "plan.md").write_text("# Plan\n", encoding="utf-8")
    initial = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    await apply_local_wiki_projection(initial, session_maker=session_maker)
    (folder / "plan.md").rename(config_home / "plan.md")
    (folder / "index.md").unlink()
    await _journal_storage_delete(session_maker, test_project, position=1, path="projects/index.md")
    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    assert [delete.path for delete in inspection.plan.deletes] == ["projects/log.md"]
    original_root = (config_home / "index.md").read_bytes()

    (folder / "log.md").write_text("# Now my own log\n", encoding="utf-8")

    with pytest.raises(LocalWikiWriteConflict, match="projection inputs changed"):
        await apply_local_wiki_projection(inspection, session_maker=session_maker)
    assert (folder / "log.md").read_text(encoding="utf-8") == "# Now my own log\n"
    assert (config_home / "index.md").read_bytes() == original_root


@pytest.mark.asyncio
async def test_local_wiki_never_deletes_a_page_edited_while_indexes_are_written(
    config_home,
    session_maker,
    test_project,
    monkeypatch,
):
    """An edit that lands during the awaited index writes must not be unlinked."""
    (config_home / "overview.md").write_text("# Overview\n", encoding="utf-8")
    folder = config_home / "projects"
    folder.mkdir()
    (folder / "plan.md").write_text("# Plan\n", encoding="utf-8")
    initial = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    await apply_local_wiki_projection(initial, session_maker=session_maker)
    (folder / "plan.md").rename(config_home / "plan.md")
    (folder / "index.md").unlink()
    await _journal_storage_delete(session_maker, test_project, position=1, path="projects/index.md")
    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    assert [delete.path for delete in inspection.plan.deletes] == ["projects/log.md"]
    assert inspection.plan.writes

    write_file = local_wiki_projection.write_file_atomic_bytes

    async def write_while_a_person_edits(target, content):
        folder.mkdir(exist_ok=True)
        (folder / "log.md").write_text("# Typed during the rebuild\n", encoding="utf-8")
        await write_file(target, content)

    monkeypatch.setattr(
        local_wiki_projection, "write_file_atomic_bytes", write_while_a_person_edits
    )

    await apply_local_wiki_projection(inspection, session_maker=session_maker)

    assert (folder / "log.md").read_text(encoding="utf-8") == "# Typed during the rebuild\n"


@pytest.mark.asyncio
async def test_local_wiki_skips_unsafe_link_targets_but_advances_history(
    config_home, session_maker, test_project
):
    unsafe = "---\npermalink: 'bad|link'\n---\n# Unsafe\n"
    (config_home / "bad.md").write_text(unsafe, encoding="utf-8")
    (config_home / "safe.md").write_text("# Safe\n", encoding="utf-8")
    async with db.scoped_session(session_maker) as session:
        project = await session.get(Project, test_project.id)
        assert project is not None
        project.partition_position = 1
        session.add(
            AcceptedProjectNoteChange(
                project_id=project.id,
                project_external_id=project.external_id,
                partition_position=1,
                entity_id=1,
                note_external_id="note-1",
                permalink="old::unsafe",
                title="Old",
                operation="created",
                file_path="old.md",
                accepted_at=datetime.now(UTC),
                materialized_at=datetime.now(UTC),
                source="write_note",
            )
        )

    inspection = await inspect_local_wiki_projection(test_project, session_maker=session_maker)
    assert inspection.plan.result.source_watermark == 1
    assert len(inspection.plan.result.warnings) == 2
    await apply_local_wiki_projection(inspection, session_maker=session_maker)
    index = (config_home / "index.md").read_text(encoding="utf-8")
    assert f"[[{test_project.permalink}/safe|safe]]" in index and "bad|link" not in index
    assert (config_home / "bad.md").read_text(encoding="utf-8") == unsafe
