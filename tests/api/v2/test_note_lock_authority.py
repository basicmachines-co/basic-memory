"""A person the host vouches for may unlock a locked note; nobody else may.

The resolver stands in for a hosted runtime (Cloud's web app) that authenticated a
person. Without it every caller is an agent, and the lock stays one-way.
"""

import functools
from dataclasses import dataclass, replace
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from basic_memory.deps.services import get_note_content_mutation_service
from basic_memory.file_utils import remove_frontmatter
from basic_memory.markdown.note_lock import (
    AGENT_WRITER,
    NoteLockAuthority,
    PersonInWebApp,
    note_is_locked,
)
from basic_memory.services.note_content_writes import (
    NoteContentMutationActorContext,
    NoteContentMutationKind,
    NoteContentMutationService,
)

LOCKED_CONTENT = "---\nlocked: true\n---\n\nKeep this exact content.\n"


@dataclass
class LockAuthorityResolver:
    """Resolve every mutation with whichever lock authority the test sets."""

    lock_authority: NoteLockAuthority = AGENT_WRITER
    author: str | None = None

    def resolve_mutation_actor(
        self,
        *,
        mutation_kind: NoteContentMutationKind,
        requested: NoteContentMutationActorContext,
    ) -> NoteContentMutationActorContext:
        return replace(requested, lock_authority=self.lock_authority, author=self.author)


@pytest.fixture
def lock_resolver(app: FastAPI) -> LockAuthorityResolver:
    resolver = LockAuthorityResolver()

    @functools.wraps(get_note_content_mutation_service)
    async def resolved_service(**dependencies: Any) -> NoteContentMutationService:
        service = await get_note_content_mutation_service(**dependencies)
        service.actor_resolver = resolver
        return service

    app.dependency_overrides[get_note_content_mutation_service] = resolved_service
    return resolver


async def _create_locked(
    client: AsyncClient, v2_project_url: str, *, content: str = LOCKED_CONTENT
) -> str:
    return await _create_note(
        client,
        v2_project_url,
        title="Runbook",
        directory="protected",
        content=content,
    )


async def _create_note(
    client: AsyncClient,
    v2_project_url: str,
    *,
    title: str,
    directory: str,
    content: str,
) -> str:
    response = await client.post(
        f"{v2_project_url}/knowledge/entities",
        json={"title": title, "directory": directory, "content": content},
        params={"fast": False},
    )
    assert response.status_code == 202, response.text
    return f"{v2_project_url}/knowledge/entities/{response.json()['external_id']}"


async def _stored(client: AsyncClient, note_url: str) -> str:
    response = await client.get(note_url)
    assert response.status_code == 200, response.text
    content = response.json()["content"]
    assert isinstance(content, str)
    return content


async def _put(
    client: AsyncClient,
    note_url: str,
    content: str,
    *,
    title: str = "Runbook",
    directory: str = "protected",
):
    return await client.put(
        note_url,
        json={"title": title, "directory": directory, "content": content},
        params={"fast": False},
    )


def _without_lock(content: str) -> str:
    assert "locked: true\n" in content
    return content.replace("locked: true\n", "")


@pytest.mark.asyncio
async def test_person_can_unlock_and_then_edit(
    client: AsyncClient, v2_project_url: str, lock_resolver: LockAuthorityResolver
) -> None:
    lock_resolver.lock_authority = PersonInWebApp()
    lock_resolver.author = "Alice"
    note_url = await _create_locked(client, v2_project_url)
    locked = await _stored(client, note_url)

    response = await _put(client, note_url, _without_lock(locked))

    assert response.status_code == 202, response.text
    unlocked = await _stored(client, note_url)
    assert not note_is_locked(unlocked)
    assert "Keep this exact content." in unlocked

    edited = await _put(client, note_url, unlocked.replace("Keep this", "Now edit this"))
    assert edited.status_code == 202, edited.text
    assert "Now edit this exact content." in await _stored(client, note_url)


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", ["\n", "", "\r\n"], ids=["blank", "none", "crlf"])
async def test_person_can_unlock_with_body_whitespace(
    client: AsyncClient,
    v2_project_url: str,
    lock_resolver: LockAuthorityResolver,
    separator: str,
) -> None:
    lock_resolver.lock_authority = PersonInWebApp()
    lock_resolver.author = "Alice"
    body = separator + "    indented code\r\n    more\r\n\r\n"
    note_url = await _create_locked(
        client, v2_project_url, content="---\nlocked: true\n---\n" + body
    )
    locked = await _stored(client, note_url)

    response = await _put(client, note_url, _without_lock(locked))

    assert response.status_code == 202, response.text
    unlocked = await _stored(client, note_url)
    assert not note_is_locked(unlocked)
    assert remove_frontmatter(unlocked, strip=False) == body


@pytest.mark.asyncio
async def test_person_can_unlock_by_setting_locked_false(
    client: AsyncClient, v2_project_url: str, lock_resolver: LockAuthorityResolver
) -> None:
    lock_resolver.lock_authority = PersonInWebApp()
    note_url = await _create_locked(client, v2_project_url)
    locked = await _stored(client, note_url)

    response = await _put(client, note_url, locked.replace("locked: true", "locked: false"))

    assert response.status_code == 202, response.text
    assert not note_is_locked(await _stored(client, note_url))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda c: _without_lock(c).replace("Keep", "Changed"), id="unlock-and-edit"),
        pytest.param(lambda c: _without_lock(c) + "\n", id="unlock-and-change-whitespace"),
        pytest.param(lambda c: c.replace("Keep", "Changed"), id="edit-while-locked"),
        pytest.param(
            lambda c: _without_lock(c).replace("---\n\n", "status: draft\n---\n\n", 1),
            id="unlock-and-add-frontmatter",
        ),
    ],
)
async def test_person_cannot_unlock_and_change_anything_else(
    client: AsyncClient,
    v2_project_url: str,
    lock_resolver: LockAuthorityResolver,
    change: Any,
) -> None:
    lock_resolver.lock_authority = PersonInWebApp()
    note_url = await _create_locked(client, v2_project_url)
    locked = await _stored(client, note_url)

    response = await _put(client, note_url, change(locked))

    assert response.status_code == 423, response.text
    assert await _stored(client, note_url) == locked


@pytest.mark.asyncio
async def test_person_without_author_cannot_change_updated_by_while_unlocking(
    client: AsyncClient, v2_project_url: str, lock_resolver: LockAuthorityResolver
) -> None:
    # No author means no stamp overwrites updated_by, so the caller's value would land.
    lock_resolver.lock_authority = PersonInWebApp()
    note_url = await _create_locked(client, v2_project_url)
    locked = await _stored(client, note_url)

    forged = _without_lock(locked).replace("---\n\n", "updated_by: Mallory\n---\n\n", 1)
    response = await _put(client, note_url, forged)

    assert response.status_code == 423, response.text
    assert await _stored(client, note_url) == locked


@pytest.mark.asyncio
async def test_person_can_unlock_a_note_an_agent_wrote(
    client: AsyncClient, v2_project_url: str, lock_resolver: LockAuthorityResolver
) -> None:
    # The unlock writes the person's updated_by over the agent's. That stamp is the
    # server's, so it is not an edit.
    lock_resolver.author = "Claude"
    note_url = await _create_locked(client, v2_project_url)
    locked = await _stored(client, note_url)
    assert "updated_by: Claude" in locked

    lock_resolver.lock_authority = PersonInWebApp()
    lock_resolver.author = "Alice"
    response = await _put(client, note_url, _without_lock(locked))

    assert response.status_code == 202, response.text
    unlocked = await _stored(client, note_url)
    assert not note_is_locked(unlocked)
    assert "updated_by: Alice" in unlocked


@pytest.mark.asyncio
async def test_agent_cannot_unlock(
    client: AsyncClient, v2_project_url: str, lock_resolver: LockAuthorityResolver
) -> None:
    note_url = await _create_locked(client, v2_project_url)
    locked = await _stored(client, note_url)

    response = await _put(client, note_url, _without_lock(locked))

    assert response.status_code == 423, response.text
    assert await _stored(client, note_url) == locked


@pytest.mark.asyncio
async def test_person_cannot_unlock_through_edit_or_delete(
    client: AsyncClient, v2_project_url: str, lock_resolver: LockAuthorityResolver
) -> None:
    lock_resolver.lock_authority = PersonInWebApp()
    note_url = await _create_locked(client, v2_project_url)
    locked = await _stored(client, note_url)

    edit = await client.patch(
        note_url,
        json={"operation": "find_replace", "find_text": "locked: true", "content": "locked: false"},
    )
    delete = await client.delete(note_url)

    assert edit.status_code == 423, edit.text
    assert delete.status_code == 423, delete.text
    assert await _stored(client, note_url) == locked


# --- A tightened enforcing schema must not deadlock a locked note ---
#
# The schema guard runs while the replacement is prepared, before the lock check. Without
# an exemption for a person's unlock, a note that a tightened schema made invalid could
# never be repaired: the schema would refuse the unlock, and the repair cannot ride along
# with it because an unlock must change nothing else.

PILOT_SCHEMA = "\n".join(
    [
        "---",
        "type: schema",
        "entity: Pilot",
        "version: 1",
        "schema:",
        "  role: string",
        "settings:",
        "  validation: strict",
        "  enforce_on_write: true",
        "  frontmatter:",
        "    owner: string",
        "---",
        "",
        "# Pilot schema",
    ]
)


def _locked_pilot(*, owner: str | None = None) -> str:
    lines = ["---", "type: Pilot", "locked: true"]
    if owner is not None:
        lines.append(f"owner: {owner}")
    lines.extend(["---", "", "- [role] lead", "", "A pilot note."])
    return "\n".join(lines)


def _with_owner(content: str) -> str:
    """The same note with `owner` added to its frontmatter, and nothing else changed."""
    head, body = content.split("\n---\n", 1)
    return f"{head}\nowner: sam\n---\n{body}"


async def _pilot_validation(client: AsyncClient, v2_project_url: str) -> dict[str, Any]:
    response = await client.post(f"{v2_project_url}/schema/validate", params={"note_type": "Pilot"})
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["total_notes"] == 1, report
    return report["results"][0]


async def _write_pilot_schema(client: AsyncClient, v2_project_url: str) -> None:
    await _create_note(
        client, v2_project_url, title="Pilot", directory="schema", content=PILOT_SCHEMA
    )


@pytest.mark.asyncio
async def test_a_persons_unlock_is_the_only_way_out_of_a_deadlocked_locked_note(
    client: AsyncClient, v2_project_url: str, lock_resolver: LockAuthorityResolver
) -> None:
    lock_resolver.lock_authority = PersonInWebApp()
    lock_resolver.author = "Alice"
    note_url = await _create_note(
        client, v2_project_url, title="Pilot One", directory="notes", content=_locked_pilot()
    )
    locked = await _stored(client, note_url)
    assert note_is_locked(locked)
    await _write_pilot_schema(client, v2_project_url)

    # 1) An ordinary edit is refused by the schema now, and changes nothing.
    unrelated = await _put(
        client,
        note_url,
        locked.replace("A pilot note.", "Edited."),
        title="Pilot One",
        directory="notes",
    )
    assert unrelated.status_code == 400, unrelated.text
    assert "owner" in unrelated.json()["detail"]
    assert await _stored(client, note_url) == locked

    # 2) An agent writing the exact unlock bytes is still refused by the lock, before the
    #    schema guard is reached.
    lock_resolver.lock_authority = AGENT_WRITER
    agent_unlock = await _put(
        client, note_url, _without_lock(locked), title="Pilot One", directory="notes"
    )
    assert agent_unlock.status_code == 423, agent_unlock.text
    assert await _stored(client, note_url) == locked

    # 3) A person cannot unlock and edit in one write. While the note still fails the
    #    schema, the schema guard refuses first.
    lock_resolver.lock_authority = PersonInWebApp()
    mixed_invalid = await _put(
        client,
        note_url,
        _without_lock(locked).replace("A pilot note.", "Edited."),
        title="Pilot One",
        directory="notes",
    )
    assert mixed_invalid.status_code == 400, mixed_invalid.text
    assert "locked" in mixed_invalid.json()["detail"]
    assert await _stored(client, note_url) == locked

    # 4) A person cannot unlock and repair in one write either: the repair would satisfy
    #    the schema, so the lock itself refuses it.
    mixed_repair = await _put(
        client,
        note_url,
        _with_owner(_without_lock(locked)),
        title="Pilot One",
        directory="notes",
    )
    assert mixed_repair.status_code == 423, mixed_repair.text
    assert await _stored(client, note_url) == locked

    # 5) The unlock-only write is the exempt one: it lands, and nothing repairs the note.
    unlocked_response = await _put(
        client, note_url, _without_lock(locked), title="Pilot One", directory="notes"
    )
    assert unlocked_response.status_code == 202, unlocked_response.text
    unlocked = await _stored(client, note_url)
    assert not note_is_locked(unlocked)
    assert (await _pilot_validation(client, v2_project_url))["passed"] is False

    # 6) The repair lands in the next content write.
    repaired = await _put(
        client, note_url, _with_owner(unlocked), title="Pilot One", directory="notes"
    )
    assert repaired.status_code == 202, repaired.text
    assert (await _pilot_validation(client, v2_project_url))["passed"] is True


@pytest.mark.asyncio
async def test_enforcement_leaves_the_lock_one_way_for_an_ordinary_edit(
    client: AsyncClient, v2_project_url: str, lock_resolver: LockAuthorityResolver
) -> None:
    # The locked note already satisfies the enforcing schema, so the guard has nothing to
    # refuse and the lock alone decides: an ordinary edit is still 423.
    lock_resolver.lock_authority = PersonInWebApp()
    note_url = await _create_note(
        client,
        v2_project_url,
        title="Pilot One",
        directory="notes",
        content=_locked_pilot(owner="sam"),
    )
    locked = await _stored(client, note_url)
    await _write_pilot_schema(client, v2_project_url)

    response = await _put(
        client,
        note_url,
        locked.replace("A pilot note.", "Edited."),
        title="Pilot One",
        directory="notes",
    )

    assert response.status_code == 423, response.text
    assert await _stored(client, note_url) == locked
