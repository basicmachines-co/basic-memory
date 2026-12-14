"""The bounded wikilink batch answers exactly what the single route answers.

Cloud's agent run page used to fan out one strict ``/links/resolve`` call per wikilink in
a note. ``/links/resolve-batch`` answers a whole page of them in one request, so these
tests compare every batch item against the real single-route answer it replaces: the
nested link body for a hit, and the detail text for a 404 or a 409. A batch that resolved
with its own lookup would be free to drift from the single answer, and these tests fail
when it does.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.deps.services import get_link_resolver_v2_external
from basic_memory.models import Project
from basic_memory.repository.project_repository import ProjectRepository
from basic_memory.schemas.v2 import MAX_LINK_RESOLVE_BATCH, EntityResponseV2

BATCH_URL = "/knowledge/links/resolve-batch"
SINGLE_URL = "/knowledge/links/resolve"

type Target = dict[str, Any]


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


async def _single(client: AsyncClient, project_url: str, target: Target) -> Response:
    """The strict single-route answer the batch item must match."""
    return await client.request(
        "QUERY", f"{project_url}{SINGLE_URL}", json={**target, "strict": True}
    )


async def _batch(client: AsyncClient, project_url: str, targets: list[Target]) -> Response:
    return await client.request("QUERY", f"{project_url}{BATCH_URL}", json={"targets": targets})


@dataclass(frozen=True, slots=True)
class Corpus:
    """The notes every batch test resolves against."""

    alpha: EntityResponseV2
    beta: EntityResponseV2
    deep: EntityResponseV2
    release: EntityResponseV2
    near_target: EntityResponseV2
    far_target: EntityResponseV2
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
    """Seed the spellings a batch has to answer: titles, paths, aliases and two projects."""
    alpha = await _create_note(client, v2_project_url, title="Alpha", directory="notes")
    beta = await _create_note(client, v2_project_url, title="Beta", directory="notes")
    deep = await _create_note(client, v2_project_url, title="Deep", directory="plans/nested")
    # A note whose permalink differs from its file path, so the stem path is its own case.
    release = await _create_note(client, v2_project_url, title="Release 2.0", directory="specs")
    # The same file name in two folders: a relative link names the file beside it.
    near_target = await _create_note(client, v2_project_url, title="Sibling", directory="notes")
    far_target = await _create_note(client, v2_project_url, title="Sibling", directory="archive")
    # One title on two notes: a strict resolve refuses to guess between them (#1148).
    await _create_note(client, v2_project_url, title="Duplicate", directory="reports")
    await _create_note(client, v2_project_url, title="Duplicate", directory="archive")
    # A note in another project, reachable only through a qualified reference.
    other = await _create_other_project(session_maker, tmp_path)
    remote = await _create_note(
        client, f"/v2/projects/{other.external_id}", title="Remote Note", directory="notes"
    )
    return Corpus(
        alpha=alpha,
        beta=beta,
        deep=deep,
        release=release,
        near_target=near_target,
        far_target=far_target,
        remote=remote,
        project=test_project,
    )


# Every target, the outcome the single route gives it, and what it proves.
MIXED_TARGETS: tuple[tuple[str, Target, int], ...] = (
    ("external-id", {"identifier": "ALPHA_EXTERNAL_ID"}, 200),
    ("permalink", {"identifier": "notes/alpha"}, 200),
    ("title", {"identifier": "Alpha"}, 200),
    ("file-path", {"identifier": "notes/alpha.md"}, 200),
    ("path-stem", {"identifier": "specs/Release 2.0"}, 200),
    ("case-mismatched-path", {"identifier": "notes/ALPHA.md"}, 200),
    ("memory-url", {"identifier": "MEMORY_URL"}, 200),
    (
        "source-relative",
        {"identifier": "./Deep.md", "source_path": "plans/nested/source.md"},
        200,
    ),
    (
        "source-relative-miss",
        {"identifier": "./Missing.md", "source_path": "plans/nested/source.md"},
        404,
    ),
    ("ambiguous-title", {"identifier": "Duplicate"}, 409),
    ("sibling-title", {"identifier": "Beta"}, 200),
    ("nested-title", {"identifier": "Deep"}, 200),
    ("title-miss", {"identifier": "Missing Note"}, 404),
    ("path-miss", {"identifier": "notes/missing.md"}, 404),
    # The other project's permalink only answers when the caller qualifies the project.
    ("unqualified-other-project", {"identifier": "notes/remote-note"}, 404),
    ("missing-project", {"identifier": "missing-project::Thing"}, 404),
    ("qualified-title", {"identifier": "other-project::Remote Note"}, 200),
    ("qualified-path", {"identifier": "other-project/notes/remote-note.md"}, 200),
    ("qualified-miss", {"identifier": "other-project::Nope"}, 404),
)


def _mixed_targets(corpus: Corpus) -> list[Target]:
    """The mixed target list with this run's generated identifiers filled in."""
    generated = {
        "ALPHA_EXTERNAL_ID": corpus.alpha.external_id,
        "MEMORY_URL": corpus.memory_url,
    }
    return [
        {**target, "identifier": generated.get(target["identifier"], target["identifier"])}
        for _, target, _ in MIXED_TARGETS
    ]


@pytest.mark.asyncio
async def test_every_batch_item_matches_the_single_route_answer(
    client: AsyncClient, v2_project_url: str, session_maker, tmp_path, test_project: Project
) -> None:
    """A batch of mixed targets answers, in order, exactly what ten single calls would."""
    corpus = await _seed(client, v2_project_url, session_maker, tmp_path, test_project)
    targets = _mixed_targets(corpus)
    assert len(targets) == len(MIXED_TARGETS)

    singles = []
    for target in targets:
        single = await _single(client, v2_project_url, target)
        singles.append(single)

    expected_statuses = [expected for _, _, expected in MIXED_TARGETS]
    assert [single.status_code for single in singles] == expected_statuses, [
        (target, single.status_code, single.text) for target, single in zip(targets, singles)
    ]

    response = await _batch(client, v2_project_url, targets)
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == len(targets)
    assert [item["status"] for item in items] == expected_statuses

    for target, single, item in zip(targets, singles, items):
        assert item["identifier"] == target["identifier"], item
        assert item["source_path"] == target.get("source_path"), item
        if single.status_code == 200:
            # The whole nested link body, not a re-derived subset of it.
            assert item["link"] == single.json(), item
        else:
            assert item["detail"] == single.json()["detail"], item

    # Spot-check the identities the mixed list is built to reach, so a batch that
    # resolved everything to one nearby note still fails.
    by_name = dict(zip((name for name, _, _ in MIXED_TARGETS), items))
    assert by_name["path-stem"]["link"]["external_id"] == corpus.release.external_id
    assert by_name["nested-title"]["link"]["external_id"] == corpus.deep.external_id
    assert by_name["sibling-title"]["link"]["external_id"] == corpus.beta.external_id
    assert by_name["qualified-title"]["link"]["external_id"] == corpus.remote.external_id
    assert by_name["case-mismatched-path"]["link"]["external_id"] == corpus.alpha.external_id


@pytest.mark.asyncio
async def test_a_repeated_target_is_repeated_verbatim(
    client: AsyncClient, v2_project_url: str, session_maker, tmp_path, test_project: Project
) -> None:
    """A note that links one note three times keeps all three answers in place."""
    await _seed(client, v2_project_url, session_maker, tmp_path, test_project)
    targets: list[Target] = [
        {"identifier": "Alpha"},
        {"identifier": "Alpha"},
        {"identifier": "Missing Note"},
        {"identifier": "Alpha"},
    ]

    response = await _batch(client, v2_project_url, targets)
    assert response.status_code == 200, response.text
    items = response.json()["items"]

    assert [item["status"] for item in items] == [200, 200, 404, 200]
    assert items[0] == items[1] == items[3]
    assert items[2]["detail"] == "Link target not found: 'Missing Note'"


@pytest.mark.asyncio
async def test_the_same_identifier_resolves_separately_per_source(
    client: AsyncClient, v2_project_url: str, session_maker, tmp_path, test_project: Project
) -> None:
    """One relative link from two folders names the two different files beside them."""
    corpus = await _seed(client, v2_project_url, session_maker, tmp_path, test_project)
    targets: list[Target] = [
        {"identifier": "./Sibling.md", "source_path": "notes/source.md"},
        {"identifier": "./Sibling.md", "source_path": "archive/source.md"},
    ]

    response = await _batch(client, v2_project_url, targets)
    assert response.status_code == 200, response.text
    items = response.json()["items"]

    assert [item["status"] for item in items] == [200, 200], items
    assert items[0]["link"]["external_id"] == corpus.near_target.external_id
    assert items[1]["link"]["external_id"] == corpus.far_target.external_id
    for target, item in zip(targets, items):
        single = await _single(client, v2_project_url, target)
        assert item["link"] == single.json(), target


@pytest.mark.asyncio
async def test_a_missing_and_an_ambiguous_item_leave_their_siblings_answered(
    client: AsyncClient, v2_project_url: str, session_maker, tmp_path, test_project: Project
) -> None:
    """Each item carries its own outcome, so one 404 and one 409 cost no sibling answer."""
    await _seed(client, v2_project_url, session_maker, tmp_path, test_project)
    targets: list[Target] = [
        {"identifier": "Alpha"},
        {"identifier": "Duplicate"},
        {"identifier": "Missing Note"},
        {"identifier": "Beta"},
    ]

    response = await _batch(client, v2_project_url, targets)
    assert response.status_code == 200, response.text
    items = response.json()["items"]

    assert [item["status"] for item in items] == [200, 409, 404, 200]
    for position in (0, 3):
        single = await _single(client, v2_project_url, targets[position])
        assert items[position]["link"] == single.json()
    ambiguous = await _single(client, v2_project_url, targets[1])
    assert items[1]["detail"] == ambiguous.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("targets", "case"),
    [
        ([], "no targets"),
        ([{"identifier": "Alpha"}] * (MAX_LINK_RESOLVE_BATCH + 1), "one target over the limit"),
        ([{"identifier": ""}], "empty identifier"),
        ([{"identifier": "a" * 501}], "identifier over 500 characters"),
        ([{"identifier": "Alpha", "source_path": "a" * 501}], "source path over 500 characters"),
    ],
)
async def test_out_of_bounds_batches_are_refused(
    client: AsyncClient, v2_project_url: str, targets: list[Target], case: str
) -> None:
    """Trigger: a batch wider than the bound or a target outside the field limits.

    Why: one request resolves every target on a shared session, so its size is bounded,
    and its fields keep the single route's limits. Outcome: 422, never a partial answer.
    """
    response = await _batch(client, v2_project_url, targets)
    assert response.status_code == 422, (case, response.text)


@pytest.mark.asyncio
async def test_an_unexpected_resolver_failure_fails_the_whole_batch(
    app: FastAPI, v2_project_url: str
) -> None:
    """An unexpected failure is not turned into an item: the request answers 500."""

    class ExplodingResolver:
        async def resolve_link(self, *args, **kwargs):
            raise RuntimeError("resolver exploded mid-batch")

    app.dependency_overrides[get_link_resolver_v2_external] = lambda: ExplodingResolver()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
        ) as exploding_client:
            response = await _batch(exploding_client, v2_project_url, [{"identifier": "Alpha"}])
    finally:
        app.dependency_overrides.pop(get_link_resolver_v2_external, None)

    assert response.status_code == 500
    assert "items" not in response.json()
