"""A note's wikilinks resolve in one request and one session.

Cloud's agent run page used to resolve each wikilink of a note with its own strict
``/links/resolve`` call, so a nineteen-link note cost nineteen HTTP requests, nineteen
transactions and a project check per link. ``/links/resolve-batch`` answers the same
nineteen targets in one request on the request's own session.

These tests measure the two ways on the real app: HTTP requests, SQL statements and
transaction starts, before (nineteen sequential single calls) and after (one batch call).
They assert only relative facts and request counts; the absolute numbers are printed for
the pull request body, because statement counts move with unrelated query changes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Request, Response
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.index.note_content_materialization import drain_pending_materializations
from basic_memory.models import Project
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.schemas.v2 import EntityResponseV2

BATCH_URL = "/knowledge/links/resolve-batch"
SINGLE_URL = "/knowledge/links/resolve"

type Target = dict[str, Any]


# --- Measurement ---


@dataclass(slots=True)
class Traffic:
    """What one way of answering the same targets costs."""

    requests: int = 0
    statements: int = 0
    begins: int = 0


@asynccontextmanager
async def measure(app: FastAPI, engine: AsyncEngine) -> AsyncIterator[tuple[Traffic, AsyncClient]]:
    """An HTTP client and the traffic counters for everything it runs.

    A statement is one ``before_cursor_execute``; a transaction is one engine ``begin``.
    The listeners come off in ``finally`` so a failure cannot leave them counting the
    next test's work, and the client is dedicated to this block so its request hook sees
    only this block's requests.
    """
    traffic = Traffic()

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        # A PRAGMA is the driver reading its own settings, not work the route asked for.
        if statement.lstrip().upper().startswith("PRAGMA"):
            return
        traffic.statements += 1

    def begin(conn):
        traffic.begins += 1

    async def count_request(request: Request) -> None:
        traffic.requests += 1

    sync_engine = engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
    event.listen(sync_engine, "begin", begin)
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://test",
            event_hooks={"request": [count_request]},
        ) as client:
            yield traffic, client
    finally:
        event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)
        event.remove(sync_engine, "begin", begin)


# --- Seeding ---


async def _create_note(
    client: AsyncClient, project_url: str, *, title: str, directory: str
) -> EntityResponseV2:
    response = await client.post(
        f"{project_url}/knowledge/entities",
        json={"title": title, "directory": directory, "content": f"# {title}\n\nBody of {title}."},
    )
    assert response.status_code == 202, response.text
    return EntityResponseV2.model_validate(response.json())


async def _create_other_project(
    session_maker: async_sessionmaker[AsyncSession], tmp_path, name: str = "other-project"
) -> Project:
    """Create a second project so a qualified reference names a real project."""
    async with db.scoped_session(session_maker) as session:
        return await ProjectRepository().create(
            session,
            {
                "name": name,
                "description": "Secondary project",
                "path": str(tmp_path / name),
                "is_active": True,
                "is_default": False,
            },
        )


@dataclass(frozen=True, slots=True)
class Corpus:
    """The notes the measured batch resolves against."""

    alpha: EntityResponseV2
    deep: EntityResponseV2
    release: EntityResponseV2
    remote: EntityResponseV2
    project: Project

    @property
    def url(self) -> str:
        return f"/v2/projects/{self.project.external_id}"

    @property
    def memory_url(self) -> str:
        """A routed memory:// URL naming Deep, the spelling a memory read hands back."""
        assert self.deep.permalink is not None
        return f"memory://{self.project.permalink}/{self.deep.permalink}"


async def _seed(
    client: AsyncClient,
    v2_project_url: str,
    session_maker: async_sessionmaker[AsyncSession],
    tmp_path,
    test_project: Project,
) -> Corpus:
    """Seed the spellings the batch has to answer: titles, paths, aliases and two projects."""
    alpha = await _create_note(client, v2_project_url, title="Alpha", directory="notes")
    await _create_note(client, v2_project_url, title="Beta", directory="notes")
    deep = await _create_note(client, v2_project_url, title="Deep", directory="plans/nested")
    # A note whose permalink differs from its file path, so the stem path is its own case.
    release = await _create_note(client, v2_project_url, title="Release 2.0", directory="specs")
    # The same file name in two folders: a relative link names the file beside it.
    await _create_note(client, v2_project_url, title="Sibling", directory="notes")
    await _create_note(client, v2_project_url, title="Sibling", directory="archive")
    # One title on two notes: a strict resolve refuses to guess between them (#1148).
    await _create_note(client, v2_project_url, title="Duplicate", directory="reports")
    await _create_note(client, v2_project_url, title="Duplicate", directory="archive")
    # A note in another project, reachable only through a qualified reference.
    other = await _create_other_project(session_maker, tmp_path)
    remote = await _create_note(
        client, f"/v2/projects/{other.external_id}", title="Remote Note", directory="notes"
    )
    await drain_pending_materializations()
    return Corpus(alpha=alpha, deep=deep, release=release, remote=remote, project=test_project)


def _targets(corpus: Corpus) -> list[Target]:
    """The nineteen mixed targets: every spelling and outcome the single route answers."""
    generated = {
        "ALPHA_EXTERNAL_ID": corpus.alpha.external_id,
        "MEMORY_URL": corpus.memory_url,
    }
    targets = [
        {"identifier": "ALPHA_EXTERNAL_ID"},
        {"identifier": "notes/alpha"},
        {"identifier": "Alpha"},
        {"identifier": "notes/alpha.md"},
        {"identifier": "specs/Release 2.0"},
        {"identifier": "notes/ALPHA.md"},
        {"identifier": "MEMORY_URL"},
        {"identifier": "./Deep.md", "source_path": "plans/nested/source.md"},
        {"identifier": "./Missing.md", "source_path": "plans/nested/source.md"},
        {"identifier": "Duplicate"},
        {"identifier": "Beta"},
        {"identifier": "Deep"},
        {"identifier": "Missing Note"},
        {"identifier": "notes/missing.md"},
        # The other project's permalink only answers when the caller qualifies it.
        {"identifier": "notes/remote-note"},
        {"identifier": "missing-project::Thing"},
        {"identifier": "other-project::Remote Note"},
        {"identifier": "other-project/notes/remote-note.md"},
        {"identifier": "other-project::Nope"},
    ]
    return [
        {**target, "identifier": generated.get(target["identifier"], target["identifier"])}
        for target in targets
    ]


def _report(backend: str, single: Traffic, batch: Traffic, cases: int) -> None:
    """Print the before/after numbers the pull request body carries."""
    print(f"\n=== link resolve batch: {backend}, {cases} targets ===")
    for label, traffic in ((f"{cases} single calls", single), ("1 batch call", batch)):
        print(
            f"{label:>16}: {traffic.requests:2d} requests  "
            f"{traffic.statements:4d} statements  {traffic.begins:3d} transaction starts"
        )


# --- Tests ---


@pytest.mark.asyncio
async def test_one_batch_answers_nineteen_targets_for_one_request(
    client: AsyncClient,
    app: FastAPI,
    engine_factory,
    test_project: Project,
    tmp_path,
    app_config,
) -> None:
    """One batch request answers what nineteen single requests answered, and costs less."""
    engine, session_maker = engine_factory
    corpus = await _seed(
        client,
        f"/v2/projects/{test_project.external_id}",
        session_maker,
        tmp_path,
        test_project,
    )
    targets = _targets(corpus)

    async with measure(app, engine) as (single_traffic, single_client):
        single_answers: list[Response] = []
        for target in targets:
            single_answers.append(
                await single_client.request(
                    "QUERY", f"{corpus.url}{SINGLE_URL}", json={**target, "strict": True}
                )
            )

    async with measure(app, engine) as (batch_traffic, batch_client):
        batch_response = await batch_client.request(
            "QUERY", f"{corpus.url}{BATCH_URL}", json={"targets": targets}
        )

    _report(app_config.database_backend.value, single_traffic, batch_traffic, len(targets))

    # One request answers the page: no per-target fan-out, in either direction.
    assert single_traffic.requests == len(targets)
    assert batch_traffic.requests == 1

    # The shared session is one transaction for the whole batch, not one per target.
    # The bound is loose on purpose: the path dependency's project check is its own.
    assert batch_traffic.begins < single_traffic.begins
    assert batch_traffic.begins <= 3
    assert batch_traffic.statements < single_traffic.statements

    assert batch_response.status_code == 200, batch_response.text
    items = batch_response.json()["items"]
    assert len(items) == len(targets)
    assert [item["status"] for item in items] == [answer.status_code for answer in single_answers]
    for target, answer, item in zip(targets, single_answers, items):
        assert item["identifier"] == target["identifier"], item
        assert item["source_path"] == target.get("source_path"), item
        if answer.status_code == 200:
            assert item["link"] == answer.json(), item
        else:
            assert item["detail"] == answer.json()["detail"], item
