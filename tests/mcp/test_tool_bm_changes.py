"""bm_changes reads a project's change journal after a position (#2244)."""

import functools
from typing import Any
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastmcp.exceptions import ToolError

from basic_memory.deps.services import get_note_content_mutation_service
from basic_memory.mcp.tools import bm_changes, bm_move, bm_write
from basic_memory.services.note_content_writes import (
    NoteContentMutationActorContext,
    NoteContentMutationKind,
    NoteContentMutationService,
)

SIGNED_IN_USER_ID = UUID("22222222-2222-4222-8222-222222222222")


class SignedInPerson:
    """Attribute every write to one signed-in person, as a hosted runtime does."""

    def __init__(self, *, author: str | None = None) -> None:
        self.author = author

    def resolve_mutation_actor(
        self,
        *,
        mutation_kind: NoteContentMutationKind,
        requested: NoteContentMutationActorContext,
    ) -> NoteContentMutationActorContext:
        return NoteContentMutationActorContext(
            user_profile_id=SIGNED_IN_USER_ID, source=requested.source, author=self.author
        )


def sign_in(app: FastAPI, person: SignedInPerson | None = None) -> None:
    """Resolve every mutation through `person`, as a hosted runtime does."""

    # FastAPI reads the override's parameters through __wrapped__, so the real
    # dependency's wiring still builds the service this override decorates.
    @functools.wraps(get_note_content_mutation_service)
    async def attributed_service(**dependencies: Any) -> NoteContentMutationService:
        service = await get_note_content_mutation_service(**dependencies)
        service.actor_resolver = person or SignedInPerson()
        return service

    app.dependency_overrides[get_note_content_mutation_service] = attributed_service


@pytest.mark.asyncio
async def test_json_pages_through_the_journal(client, test_project):
    await bm_write(identifier="drafts/a.md", content="A", project=test_project.name)
    await bm_write(identifier="drafts/b.md", content="B", project=test_project.name)
    await bm_move(identifier="drafts/a.md", destination="final/a.md", project=test_project.name)

    first = await bm_changes(limit=2, output_format="json", project=test_project.name)
    assert isinstance(first, dict)
    rest = await bm_changes(
        after=first["next_after"], output_format="json", project=test_project.name
    )
    assert isinstance(rest, dict)

    assert first["has_more"] is True
    assert [c["file_path"] for c in first["changes"]] == ["drafts/a.md", "drafts/b.md"]
    [moved] = rest["changes"]
    assert (moved["operation"], moved["previous_file_path"], moved["file_path"]) == (
        "moved",
        "drafts/a.md",
        "final/a.md",
    )
    assert rest["has_more"] is False
    assert rest["next_after"] == rest["head"] == moved["position"]
    # No signed-in person behind a local write: the id is null, not left out.
    assert [c["user_id"] for c in first["changes"] + rest["changes"]] == [None, None, None]


@pytest.mark.asyncio
async def test_a_signed_in_write_shows_the_persons_user_id(app, client, test_project):
    await bm_write(identifier="notes/local.md", content="L", project=test_project.name)
    sign_in(app)
    await bm_write(identifier="notes/signed.md", content="S", project=test_project.name)

    page = await bm_changes(output_format="json", project=test_project.name)
    assert isinstance(page, dict)
    assert [c["user_id"] for c in page["changes"]] == [None, str(SIGNED_IN_USER_ID)]

    text = await bm_changes(project=test_project.name)
    assert isinstance(text, str)
    *_, local, signed = text.splitlines()
    assert local.endswith("source=api")
    assert signed.endswith(f"source=api user={SIGNED_IN_USER_ID}")


@pytest.mark.asyncio
async def test_a_named_signed_in_write_shows_the_author(app, client, test_project):
    sign_in(app, SignedInPerson(author="José Núñez"))
    await bm_write(identifier="notes/named.md", content="N", project=test_project.name)

    page = await bm_changes(output_format="json", project=test_project.name)
    assert isinstance(page, dict)
    [change] = page["changes"]
    assert change["author"] == "José Núñez"
    assert (change["actor_kind"], change["actor_name"]) == ("user", "José Núñez")
    assert change["user_id"] == str(SIGNED_IN_USER_ID)

    text = await bm_changes(project=test_project.name)
    assert isinstance(text, str)
    *_, line = text.splitlines()
    # The label stays one value, and Unicode names are not escaped away.
    assert line.endswith(f' source=api author="José Núñez" user={SIGNED_IN_USER_ID}')


@pytest.mark.asyncio
async def test_text_lists_one_line_per_change(client, test_project):
    await bm_write(identifier="notes/a.md", content="A", project=test_project.name)
    await bm_move(identifier="notes/a.md", destination="done/a.md", project=test_project.name)

    text = await bm_changes(project=test_project.name)
    assert isinstance(text, str)
    head, next_after, has_more, created, moved = text.splitlines()

    assert head == "head: 2"
    assert next_after == "next_after: 2"
    assert has_more == "has_more: false"
    assert created.startswith("1 created notes/a.md checksum=")
    assert moved.startswith("2 moved done/a.md (from notes/a.md) checksum=")
    assert moved.endswith("source=api")


@pytest.mark.asyncio
async def test_text_says_when_nothing_is_new(client, test_project):
    text = await bm_changes(project=test_project.name)

    assert text == "head: 0\nnext_after: 0\nhas_more: false\nNo changes after this position."


@pytest.mark.asyncio
async def test_a_position_past_the_head_is_refused_with_the_head(client, test_project):
    with pytest.raises(ToolError, match=r"past the journal's head \(0\)") as raised:
        await bm_changes(after=5, project=test_project.name)

    assert "bm_changes(after=0" in str(raised.value)
