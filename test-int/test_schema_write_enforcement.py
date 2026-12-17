"""End-to-end proof of opt-in schema enforcement at the write boundary (#2203).

The guard's branches live in tests/services/test_schema_write_enforcement.py. This file
proves the promise a schema note makes to a user: turning enforcement on leaves existing
notes alone until the next write, a refused write changes nothing at all, and files
indexed from disk are never gated.
"""

from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.exceptions import ToolError
from httpx import AsyncClient, Response
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.index.local_project import (
    LocalProjectIndexRuntimeFactory,
    run_local_project_index_for_project,
)
from basic_memory.models import Entity, NoteContent, Project

PILOT_NOTE = "notes/Pilot One.md"
TYPED_PILOT_NOTE = "notes/Typed Pilot.md"


# --- Notes under test ---


def schema_markdown(
    *, require_owner: bool, enforce_on_write: bool, require_section: bool = False
) -> str:
    """A Pilot schema note; `require_owner` tightens it, `enforce_on_write` arms it."""
    lines = [
        "---",
        "type: schema",
        "entity: Pilot",
        "version: 1",
        "schema:",
        "  role: string",
        "settings:",
        "  validation: strict",
        "  frontmatter:",
        "    description: string",
        "    status(enum): [stable, draft]",
    ]
    if require_owner:
        lines.append("    owner: string")
    if require_section:
        lines.extend(["  sections:", "    - Decisions"])
    if enforce_on_write:
        lines.append("  enforce_on_write: true")
    lines.extend(["---", "", "# Pilot schema"])
    return "\n".join(lines)


def pilot_note_markdown(
    *,
    owner: str | None = "sam",
    note_type: str | None = "Pilot",
    with_section: bool = False,
) -> str:
    lines = ["---"]
    if note_type is not None:
        lines.append(f"type: {note_type}")
    lines.extend(["description: First pilot", "status: draft"])
    if owner is not None:
        lines.append(f"owner: {owner}")
    lines.extend(["---", ""])
    if with_section:
        lines.extend(["## Decisions", ""])
    lines.extend(["- [role] lead", "", "A pilot note."])
    return "\n".join(lines)


# --- API helpers ---


async def write_note(
    client: AsyncClient,
    project: Project,
    *,
    title: str,
    directory: str,
    content: str,
    overwrite: bool = False,
    replace_frontmatter: bool = False,
) -> Response:
    return await client.post(
        f"/v2/projects/{project.external_id}/knowledge/write",
        json={
            "note": {"title": title, "directory": directory, "content": content},
            "overwrite": overwrite,
            "replace_frontmatter": replace_frontmatter,
        },
    )


async def write_schema(
    client: AsyncClient,
    project: Project,
    *,
    require_owner: bool,
    enforce_on_write: bool,
    require_section: bool = False,
) -> Response:
    return await write_note(
        client,
        project,
        title="Pilot",
        directory="schema",
        content=schema_markdown(
            require_owner=require_owner,
            enforce_on_write=enforce_on_write,
            require_section=require_section,
        ),
        overwrite=True,
    )


async def accepted_state(
    session_maker: async_sessionmaker[AsyncSession],
    project: Project,
    entity_external_id: str,
    *,
    file_path: str = PILOT_NOTE,
) -> tuple[str | None, int, bytes]:
    """The note's accepted checksum and version, and the bytes on disk."""
    async with db.scoped_session(session_maker) as session:
        checksum, db_version = (
            await session.execute(
                select(NoteContent.db_checksum, NoteContent.db_version)
                .join(Entity, Entity.id == NoteContent.entity_id)
                .where(
                    Entity.project_id == project.id,
                    Entity.external_id == entity_external_id,
                )
            )
        ).one()
    return checksum, db_version, Path(project.path, file_path).read_bytes()


async def patch_note(
    client: AsyncClient,
    project: Project,
    external_id: str,
    *,
    operation: str = "set_metadata",
    content: str = "",
    metadata: dict[str, Any] | None = None,
    checksum: str | None = None,
) -> Response:
    """Edit one entity, carrying a revision pin only when the test gives one."""
    return await client.patch(
        f"/v2/projects/{project.external_id}/knowledge/entities/{external_id}",
        json={"operation": operation, "content": content, "metadata": metadata},
        headers={"x-bm-cloud-note-base-checksum": checksum} if checksum is not None else None,
    )


async def index_disk_note(
    test_project: Project,
    session_maker: async_sessionmaker[AsyncSession],
    *,
    file_path: str,
    content: str,
) -> str:
    """Write a note the way an import does, index it, and return its external id."""
    note_file = Path(test_project.path, file_path)
    note_file.parent.mkdir(parents=True, exist_ok=True)
    note_file.write_text(content, encoding="utf-8")

    await run_local_project_index_for_project(
        test_project,
        runtime_factory=LocalProjectIndexRuntimeFactory(batch_size=10),
        force_full=True,
    )

    async with db.scoped_session(session_maker) as session:
        external_id = await session.scalar(
            select(Entity.external_id).where(
                Entity.project_id == test_project.id,
                Entity.file_path == file_path,
            )
        )
    assert external_id is not None, f"{file_path} was not indexed"
    return external_id


async def journal_head(
    session_maker: async_sessionmaker[AsyncSession], project: Project
) -> int | None:
    """The project's journal head, which every accepted write advances."""
    async with db.scoped_session(session_maker) as session:
        return await session.scalar(
            select(Project.partition_position).where(Project.id == project.id)
        )


# --- A schema change leaves existing notes alone ---


@pytest.mark.asyncio
async def test_tightening_a_schema_leaves_notes_untouched_until_the_next_write(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_maker = engine_factory

    # 1) A schema that reports strictly but does not enforce, and a note that satisfies it.
    created_schema = await write_schema(
        client, test_project, require_owner=False, enforce_on_write=False
    )
    assert created_schema.status_code == 200, created_schema.text

    created_note = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(owner=None),
    )
    assert created_note.status_code == 200, created_note.text
    assert created_note.json()["kind"] == "created"
    note = created_note.json()["entity"]
    url = f"/v2/projects/{test_project.external_id}/knowledge/entities/{note['external_id']}"
    before = await accepted_state(session_maker, test_project, note["external_id"])
    original_read = await client.get(url)
    assert original_read.status_code == 200
    original_text = original_read.json()["content"]
    search_before = await client.request(
        "QUERY",
        f"/v2/projects/{test_project.external_id}/search/",
        json={"text": "pilot"},
    )
    assert search_before.status_code == 200, search_before.text
    hits_before = search_before.json()["results"]
    assert any(hit.get("file_path") == PILOT_NOTE for hit in hits_before), hits_before

    # 2) Tighten the schema: the note keeps its revision, bytes and search hit.
    tightened = await write_schema(client, test_project, require_owner=True, enforce_on_write=False)
    assert tightened.status_code == 200, tightened.text

    after_tightening = await accepted_state(session_maker, test_project, note["external_id"])
    assert after_tightening == before
    assert (await client.get(url)).json()["content"] == original_text
    search_after = await client.request(
        "QUERY",
        f"/v2/projects/{test_project.external_id}/search/",
        json={"text": "pilot"},
    )
    assert search_after.status_code == 200, search_after.text
    hits_after = search_after.json()["results"]
    assert any(hit.get("file_path") == PILOT_NOTE for hit in hits_after), hits_after

    report = await client.post(
        f"/v2/projects/{test_project.external_id}/schema/validate",
        params={"identifier": note["permalink"]},
    )
    assert report.status_code == 200, report.text
    assert report.json()["results"][0]["passed"] is False
    assert any("owner" in error for error in report.json()["results"][0]["errors"])

    # 3) `strict` alone never rejects: an unrelated edit still succeeds.
    unrelated = await client.patch(url, json={"operation": "append", "content": "More prose."})
    assert unrelated.status_code == 202, unrelated.text
    before_enforcement = await accepted_state(session_maker, test_project, note["external_id"])
    assert before_enforcement[:2] != before[:2]

    # 4) Enforcement on: the same unrelated edit is refused and changes nothing.
    armed = await write_schema(client, test_project, require_owner=True, enforce_on_write=True)
    assert armed.status_code == 200, armed.text
    before_refusal = await accepted_state(session_maker, test_project, note["external_id"])
    journal_before_refusal = await journal_head(session_maker, test_project)

    refused = await client.patch(url, json={"operation": "append", "content": "Later prose."})
    assert refused.status_code == 400, refused.text
    detail = refused.json()["detail"]
    assert "owner" in detail
    assert "Nothing was written" in detail
    assert await accepted_state(session_maker, test_project, note["external_id"]) == before_refusal
    assert await journal_head(session_maker, test_project) == journal_before_refusal

    # 5) One edit that repairs the note is accepted, so enforcement has a way out.
    repaired = await client.patch(
        url,
        json={"operation": "append", "content": "Even later prose.", "metadata": {"owner": "sam"}},
    )
    assert repaired.status_code == 202, repaired.text
    assert "owner: sam" in (await client.get(url)).json()["content"]


# --- Creates and overwrites ---


@pytest.mark.asyncio
async def test_an_enforcing_schema_refuses_an_invalid_create(
    client: AsyncClient,
    test_project: Project,
) -> None:
    assert (
        await write_schema(client, test_project, require_owner=True, enforce_on_write=True)
    ).status_code == 200

    refused = await write_note(
        client,
        test_project,
        title="Pilot Two",
        directory="notes",
        content=pilot_note_markdown(owner=None),
    )

    assert refused.status_code == 400, refused.text
    assert "owner" in refused.json()["detail"]
    assert not Path(test_project.path, "notes/Pilot Two.md").exists()


@pytest.mark.asyncio
async def test_an_enforcing_schema_refuses_an_overwrite_that_drops_the_field(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_maker = engine_factory
    assert (
        await write_schema(client, test_project, require_owner=True, enforce_on_write=True)
    ).status_code == 200
    created = await write_note(
        client, test_project, title="Pilot One", directory="notes", content=pilot_note_markdown()
    )
    assert created.status_code == 200, created.text
    note = created.json()["entity"]
    before = await accepted_state(session_maker, test_project, note["external_id"])

    refused = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(owner=None),
        overwrite=True,
        replace_frontmatter=True,
    )

    assert refused.status_code == 400, refused.text
    assert "owner" in refused.json()["detail"]
    assert await accepted_state(session_maker, test_project, note["external_id"]) == before


@pytest.mark.asyncio
async def test_removing_the_type_cannot_bypass_enforcement(
    client: AsyncClient,
    test_project: Project,
) -> None:
    assert (
        await write_schema(client, test_project, require_owner=True, enforce_on_write=True)
    ).status_code == 200
    created = await write_note(
        client, test_project, title="Pilot One", directory="notes", content=pilot_note_markdown()
    )
    assert created.status_code == 200, created.text

    refused = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content="# A note with no frontmatter at all\n",
        overwrite=True,
        replace_frontmatter=True,
    )

    assert refused.status_code == 400, refused.text
    # The schema that governed the previous revision still names the note type.
    assert "Pilot" in refused.json()["detail"]


# --- Ingestion stays ungated ---


@pytest.mark.asyncio
async def test_indexing_from_disk_is_not_gated(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_maker = engine_factory
    assert (
        await write_schema(client, test_project, require_owner=True, enforce_on_write=True)
    ).status_code == 200

    # A file that the schema would reject arrives the way imports and edits on disk do.
    imported = Path(test_project.path, "notes/Imported Pilot.md")
    imported.parent.mkdir(parents=True, exist_ok=True)
    imported.write_text(pilot_note_markdown(owner=None), encoding="utf-8")

    await run_local_project_index_for_project(
        test_project,
        runtime_factory=LocalProjectIndexRuntimeFactory(batch_size=10),
        force_full=True,
    )

    async with db.scoped_session(session_maker) as session:
        indexed = await session.scalar(
            select(Entity).where(
                Entity.project_id == test_project.id,
                Entity.file_path == "notes/Imported Pilot.md",
            )
        )
    assert indexed is not None


# --- A note whose YAML spells `type:` as something other than text ---


def typed_schema_markdown() -> str:
    """A schema note whose governed type is the text YAML reads as a year."""
    return "\n".join(
        [
            "---",
            "type: schema",
            'entity: "2024"',
            "version: 1",
            "schema:",
            "  role: string",
            "settings:",
            "  validation: strict",
            "  frontmatter:",
            "    owner: string",
            "  enforce_on_write: true",
            "---",
            "",
            "# Typed pilot schema",
        ]
    )


async def write_typed_pilot_model(
    client: AsyncClient, test_project: Project, session_maker: async_sessionmaker[AsyncSession]
) -> str:
    """Index an enforcing schema for the type `2024`, then a `type: 2024` note from disk."""
    written = await write_note(
        client,
        test_project,
        title="Typed Pilot",
        directory="schema",
        content=typed_schema_markdown(),
    )
    assert written.status_code == 200, written.text

    content = pilot_note_markdown(owner=None).replace("type: Pilot", "type: 2024")
    return await index_disk_note(
        test_project, session_maker, file_path=TYPED_PILOT_NOTE, content=content
    )


@pytest.mark.parametrize(
    "type_lines",
    ["type: 2024", "type: true", "type:\n  - Pilot"],
    ids=["int", "bool", "list"],
)
@pytest.mark.asyncio
async def test_repairing_a_note_whose_type_is_not_yaml_text(
    type_lines: str,
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_maker = engine_factory
    assert (
        await write_schema(client, test_project, require_owner=True, enforce_on_write=True)
    ).status_code == 200

    content = pilot_note_markdown().replace("type: Pilot", type_lines)
    external_id = await index_disk_note(
        test_project, session_maker, file_path=TYPED_PILOT_NOTE, content=content
    )

    # The raw scalar reached the accepted revision, so the guard really reads it.
    async with db.scoped_session(session_maker) as session:
        accepted_markdown = await session.scalar(
            select(NoteContent.markdown_content).where(
                NoteContent.project_id == test_project.id,
                NoteContent.external_id == external_id,
            )
        )
    assert accepted_markdown is not None
    assert type_lines.splitlines()[0] in accepted_markdown

    repaired = await patch_note(client, test_project, external_id, metadata={"type": "Pilot"})

    assert repaired.status_code == 202, repaired.text
    read = await client.get(
        f"/v2/projects/{test_project.external_id}/knowledge/entities/{external_id}"
    )
    assert read.status_code == 200, read.text
    # The repair lands as the canonical note type, so the raw scalar is gone.
    assert "type: pilot" in read.json()["content"]


@pytest.mark.asyncio
async def test_the_indexed_type_still_cannot_bypass_enforcement(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    _, session_maker = engine_factory
    external_id = await write_typed_pilot_model(client, test_project, session_maker)
    before = await accepted_state(
        session_maker, test_project, external_id, file_path=TYPED_PILOT_NOTE
    )
    journal_before = await journal_head(session_maker, test_project)

    refused = await patch_note(
        client, test_project, external_id, operation="append", content="tail"
    )

    assert refused.status_code == 400, refused.text
    assert "owner" in refused.json()["detail"]
    assert (
        await accepted_state(session_maker, test_project, external_id, file_path=TYPED_PILOT_NOTE)
        == before
    )
    assert await journal_head(session_maker, test_project) == journal_before


@pytest.mark.asyncio
async def test_a_pinned_edit_still_reaches_the_guard(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
    app_config,
) -> None:
    _, session_maker = engine_factory
    external_id = await write_typed_pilot_model(client, test_project, session_maker)
    before = await accepted_state(
        session_maker, test_project, external_id, file_path=TYPED_PILOT_NOTE
    )
    checksum = before[0]
    assert checksum is not None
    app_config.require_note_checksum = True

    unpinned = await patch_note(
        client, test_project, external_id, operation="append", content="tail"
    )

    assert unpinned.status_code == 428, unpinned.text
    assert unpinned.json()["detail"]["code"] == "CHECKSUM_REQUIRED"
    assert (
        await accepted_state(session_maker, test_project, external_id, file_path=TYPED_PILOT_NOTE)
        == before
    )

    pinned = await patch_note(
        client, test_project, external_id, operation="append", content="tail", checksum=checksum
    )

    assert pinned.status_code == 400, pinned.text
    assert "owner" in pinned.json()["detail"]

    repaired = await patch_note(
        client,
        test_project,
        external_id,
        metadata={"type": "Pilot", "owner": "sam"},
        checksum=checksum,
    )

    assert repaired.status_code == 202, repaired.text


# --- A broken schema note cannot take writes down ---


@pytest.mark.asyncio
async def test_a_schema_note_that_cannot_be_parsed_does_not_block_writes(
    client: AsyncClient,
    test_project: Project,
) -> None:
    # `settings: {validation: off}` resolves YAML `off` to False, which schema parsing
    # rejects (see test-int/fixtures/schema/schemas/InvalidOffSchema.md). Enforcement is
    # opt-in, so a schema note that cannot be parsed is skipped rather than turning every
    # write of its type into a 400; bm_schema_validate still reports the parse error.
    broken = await write_note(
        client,
        test_project,
        title="Pilot",
        directory="schema",
        content="\n".join(
            [
                "---",
                "type: schema",
                "entity: Pilot",
                "schema:",
                "  name: string",
                "settings:",
                "  validation: off",
                "---",
                "",
                "# Pilot schema",
            ]
        ),
    )
    assert broken.status_code == 200, broken.text

    written = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(),
    )
    assert written.status_code == 200, written.text

    # The same holds for a schema note with no `schema:` dict at all.
    assert (
        await write_note(
            client,
            test_project,
            title="Pilot",
            directory="schema",
            content="\n".join(
                ["---", "type: schema", "entity: Pilot", "---", "", "# Pilot schema"]
            ),
            overwrite=True,
        )
    ).status_code == 200

    rewritten = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(),
        overwrite=True,
    )
    assert rewritten.status_code == 200, rewritten.text


# --- An advisory inline schema that cannot be parsed ---


@pytest.mark.asyncio
async def test_an_advisory_inline_schema_that_cannot_be_parsed_does_not_block_the_write(
    mcp_server: Any,
    client: AsyncClient,
    test_project: Project,
) -> None:
    # An inline schema is the note's own rule and stays advisory unless it opts in, so a
    # typo in its settings must not refuse the write. bm_schema_validate still reports it.
    written = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content="\n".join(
            [
                "---",
                "type: Pilot",
                "schema:",
                "  name: string",
                "settings:",
                "  validation: banana",
                "---",
                "",
                "A pilot note.",
            ]
        ),
    )
    assert written.status_code == 200, written.text
    assert Path(test_project.path, PILOT_NOTE).exists()

    async with Client(mcp_server) as mcp_client:
        with pytest.raises(ToolError) as error:
            await mcp_client.call_tool(
                "bm_schema_validate",
                {"identifier": "notes/Pilot One.md", "project": test_project.name},
            )

    assert "settings.validation" in str(error.value)


# --- An enforcing schema that cannot be parsed fails closed ---


@pytest.mark.asyncio
async def test_an_enforcing_schema_that_cannot_be_parsed_refuses_the_write(
    client: AsyncClient,
    test_project: Project,
) -> None:
    # `validation: off` is YAML False, which schema parsing rejects. This schema asked to
    # enforce, so the malformed definition must surface instead of silently switching
    # enforcement off: the write is refused and the detail names the bad setting.
    written_schema = await write_note(
        client,
        test_project,
        title="Pilot",
        directory="schema",
        content="\n".join(
            [
                "---",
                "type: schema",
                "entity: Pilot",
                "schema:",
                "  name: string",
                "settings:",
                "  validation: off",
                "  enforce_on_write: true",
                "---",
                "",
                "# Pilot schema",
            ]
        ),
    )
    assert written_schema.status_code == 200, written_schema.text

    refused = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(),
    )

    assert refused.status_code == 400, refused.text
    assert "settings.validation" in refused.json()["detail"]
    assert not Path(test_project.path, PILOT_NOTE).exists()


# --- A root create skips the note-path scan and stays gated ---


@pytest.mark.asyncio
async def test_a_root_create_is_still_gated_without_the_note_path_scan(
    client: AsyncClient,
    test_project: Project,
) -> None:
    # Main never scanned note paths for a create at the project root, and the schema guard
    # must not make it pay that read: the schema-only lookup still gates the write.
    assert (
        await write_schema(client, test_project, require_owner=True, enforce_on_write=True)
    ).status_code == 200

    refused = await write_note(
        client,
        test_project,
        title="Pilot Root",
        directory="",
        content=pilot_note_markdown(owner=None),
    )

    assert refused.status_code == 400, refused.text
    assert "owner" in refused.json()["detail"]
    assert not Path(test_project.path, "Pilot Root.md").exists()

    written = await write_note(
        client,
        test_project,
        title="Pilot Root",
        directory="",
        content=pilot_note_markdown(),
    )
    assert written.status_code == 200, written.text
    assert Path(test_project.path, "Pilot Root.md").exists()


# --- A required heading enforces beside frontmatter ---


@pytest.mark.asyncio
async def test_a_required_heading_enforces_beside_frontmatter(
    client: AsyncClient,
    test_project: Project,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> None:
    # settings.sections is a rule like any other, so it refuses a write on its own and
    # alongside the frontmatter rules: one write has to satisfy the whole note.
    _, session_maker = engine_factory
    assert (
        await write_schema(
            client, test_project, require_owner=True, enforce_on_write=True, require_section=True
        )
    ).status_code == 200

    # The frontmatter is complete, so only the missing heading refuses this create.
    missing_heading = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(),
    )
    assert missing_heading.status_code == 400, missing_heading.text
    detail = missing_heading.json()["detail"]
    assert "Missing heading: Decisions" in detail
    assert "owner" not in detail
    assert not Path(test_project.path, PILOT_NOTE).exists()

    # The heading alone is not enough: the field is part of the same rule.
    missing_field = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(owner=None, with_section=True),
    )
    assert missing_field.status_code == 400, missing_field.text
    assert "owner" in missing_field.json()["detail"]
    assert "Missing heading" not in missing_field.json()["detail"]

    # One write that adds the heading and the field satisfies both.
    created = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(with_section=True),
    )
    assert created.status_code == 200, created.text
    note = created.json()["entity"]
    url = f"/v2/projects/{test_project.external_id}/knowledge/entities/{note['external_id']}"
    accepted = await accepted_state(session_maker, test_project, note["external_id"])
    head = await journal_head(session_maker, test_project)

    # Dropping the heading is refused and leaves the revision, bytes and journal alone.
    dropped = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(),
        overwrite=True,
    )
    assert dropped.status_code == 400, dropped.text
    assert "Missing heading: Decisions" in dropped.json()["detail"]
    assert await accepted_state(session_maker, test_project, note["external_id"]) == accepted
    assert await journal_head(session_maker, test_project) == head

    # An overwrite that keeps both still lands.
    kept = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(with_section=True).replace(
            "A pilot note.", "An edited pilot note."
        ),
        overwrite=True,
    )
    assert kept.status_code == 200, kept.text
    assert "An edited pilot note." in (await client.get(url)).json()["content"]


# --- A non-string schema field name is a malformed schema either way ---


def boolean_key_schema(*, enforce_on_write: bool) -> str:
    """A Pilot schema whose field name is an unquoted `on`, which YAML reads as a bool."""
    lines = ["---", "type: schema", "entity: Pilot", "schema:", "  on: string", "settings:"]
    if enforce_on_write:
        lines.append("  enforce_on_write: true")
    lines.extend(["---", "", "# Pilot schema"])
    return "\n".join(lines)


@pytest.mark.asyncio
async def test_a_non_string_field_name_is_a_malformed_schema_either_way(
    mcp_server: Any,
    client: AsyncClient,
    test_project: Project,
) -> None:
    written_schema = await write_note(
        client,
        test_project,
        title="Pilot",
        directory="schema",
        content=boolean_key_schema(enforce_on_write=False),
    )
    assert written_schema.status_code == 200, written_schema.text

    # Advisory: the unparseable schema note is skipped, so the write goes through and
    # bm_schema_validate still reports why the schema cannot be read.
    written = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(),
    )
    assert written.status_code == 200, written.text
    assert Path(test_project.path, PILOT_NOTE).exists()

    async with Client(mcp_server) as mcp_client:
        with pytest.raises(ToolError) as error:
            await mcp_client.call_tool(
                "bm_schema_validate",
                {"identifier": "notes/Pilot One.md", "project": test_project.name},
            )

    assert "is not a string" in str(error.value)

    # The same schema note asking to enforce fails closed, with the actionable advice.
    enforcing = await write_note(
        client,
        test_project,
        title="Pilot",
        directory="schema",
        content=boolean_key_schema(enforce_on_write=True),
        overwrite=True,
    )
    assert enforcing.status_code == 200, enforcing.text

    refused = await write_note(
        client,
        test_project,
        title="Pilot Two",
        directory="notes",
        content=pilot_note_markdown(),
    )

    assert refused.status_code == 400, refused.text
    assert "is not a string" in refused.json()["detail"]
    assert not Path(test_project.path, "notes/Pilot Two.md").exists()


# --- What the validation report actually says ---


@pytest.mark.asyncio
async def test_bm_schema_validate_reports_the_missing_frontmatter_key(
    mcp_server: Any,
    client: AsyncClient,
    test_project: Project,
) -> None:
    assert (
        await write_schema(client, test_project, require_owner=True, enforce_on_write=False)
    ).status_code == 200
    created = await write_note(
        client,
        test_project,
        title="Pilot One",
        directory="notes",
        content=pilot_note_markdown(owner=None),
    )
    assert created.status_code == 200, created.text

    async with Client(mcp_server) as mcp_client:
        result = await mcp_client.call_tool(
            "bm_schema_validate",
            {"identifier": "notes/Pilot One.md", "project": test_project.name},
        )

    text = result.content[0].text  # pyright: ignore[reportAttributeAccessIssue]
    # This exact block is quoted in skills/memory-schema/SKILL.md and the bm-schema-validate
    # man page, so a formatter change has to update those docs too.
    assert text == "\n".join(
        [
            "# Schema Validation: Pilot",
            "",
            "Notes: 1 | Valid: 0 | Warnings: 0 | Errors: 1",
            "",
            "- **Pilot One** — INVALID",
            "  - error: Missing required frontmatter key: owner",
        ]
    )


# --- MCP reports the same refusal ---


@pytest.mark.asyncio
async def test_mcp_write_reports_the_refusal(
    mcp_server: Any,
    client: AsyncClient,
    test_project: Project,
) -> None:
    assert (
        await write_schema(client, test_project, require_owner=True, enforce_on_write=True)
    ).status_code == 200

    async with Client(mcp_server) as mcp_client:
        with pytest.raises(ToolError) as error:
            await mcp_client.call_tool(
                "bm_write",
                {
                    "project": test_project.name,
                    "title": "Pilot Two",
                    "directory": "notes",
                    "content": pilot_note_markdown(owner=None),
                },
            )

    message = str(error.value)
    assert "INVALID_ARGUMENTS" in message
    assert "Nothing was written" in message
    assert not Path(test_project.path, "notes/Pilot Two.md").exists()
