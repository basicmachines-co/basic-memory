"""Tests for bulk exact link resolution used by relation repair."""

from datetime import datetime, timezone

import pytest
import pytest_asyncio

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.indexing.models import RelationTargetRequest
from basic_memory.models import Entity, Project
from basic_memory.repository import EntityRepository, ProjectRepository
from basic_memory.services.bulk_link_resolver import (
    BulkLinkResolver,
    ProjectEntityIdentityIndex,
    RelationTargetReference,
)
from basic_memory.services.exceptions import AmbiguousIdentifierError
from basic_memory.services.link_resolver import LinkResolver


def note_permalink(project: Project, path: str, app_config: BasicMemoryConfig) -> str:
    """Return the configured canonical permalink for a test note."""
    if app_config.permalinks_include_project:
        return f"{project.permalink}/{path}"
    return path


def test_relation_target_reference_keeps_incomplete_project_paths_local() -> None:
    target = RelationTargetReference.parse("/")

    assert target.project_path() == (None, "/")


@pytest_asyncio.fixture
async def bulk_entities(
    entity_repository: EntityRepository,
    test_project: Project,
    session_maker,
    app_config: BasicMemoryConfig,
) -> list[Entity]:
    """Create exact, ambiguous, and regular-file targets for bulk resolution."""
    now = datetime.now(timezone.utc)
    entities = [
        Entity(
            title="Auth Service",
            note_type="component",
            content_type="text/markdown",
            file_path="components/Auth Service.md",
            permalink=note_permalink(test_project, "components/auth-service", app_config),
            created_at=now,
            updated_at=now,
            project_id=test_project.id,
        ),
        Entity(
            title="Core Service",
            note_type="component",
            content_type="text/markdown",
            file_path="components/Core Service.md",
            permalink=note_permalink(test_project, "components/core-service", app_config),
            created_at=now,
            updated_at=now,
            project_id=test_project.id,
        ),
        Entity(
            title="Core Service",
            note_type="component",
            content_type="text/markdown",
            file_path="archive/Core Service.md",
            permalink=note_permalink(test_project, "archive/core-service", app_config),
            created_at=now,
            updated_at=now,
            project_id=test_project.id,
        ),
        Entity(
            title="image.png",
            note_type="file",
            content_type="image/png",
            file_path="assets/image.png",
            permalink=None,
            created_at=now,
            updated_at=now,
            project_id=test_project.id,
        ),
    ]
    async with db.scoped_session(session_maker) as session:
        for entity in entities:
            await entity_repository.add(session, entity)
    return entities


@pytest.mark.asyncio
async def test_bulk_resolution_matches_regular_strict_resolution(
    entity_repository: EntityRepository,
    search_service,
    session_maker,
    app_config: BasicMemoryConfig,
    bulk_entities: list[Entity],
) -> None:
    """The bulk flavor preserves the regular resolver's exact-match contract."""
    regular_resolver = LinkResolver(
        entity_repository,
        search_service,
        session_maker,
        app_config,
    )
    bulk_resolver = BulkLinkResolver(entity_repository, app_config)
    auth_service, _, _, image = bulk_entities
    assert auth_service.permalink is not None
    link_texts = [
        auth_service.external_id.upper(),
        auth_service.title,
        auth_service.permalink,
        auth_service.file_path,
        "components/Auth Service",
        image.title,
        "Does Not Exist",
        "Core Service",
    ]

    async with db.scoped_session(session_maker) as session:
        bulk_results = await bulk_resolver.resolve_relation_targets(
            [RelationTargetRequest(link_text) for link_text in link_texts],
            session=session,
        )
        for link_text in link_texts[:-1]:
            regular_result = await regular_resolver.resolve_link(
                link_text,
                strict=True,
                load_relations=False,
                session=session,
            )
            bulk_result = bulk_results[RelationTargetRequest(link_text)]
            assert (bulk_result.id if bulk_result else None) == (
                regular_result.id if regular_result else None
            )

        with pytest.raises(AmbiguousIdentifierError):
            await regular_resolver.resolve_link(
                "Core Service",
                strict=True,
                load_relations=False,
                session=session,
            )

    assert bulk_results[RelationTargetRequest("Core Service")] is None


@pytest.mark.asyncio
async def test_bulk_resolution_normalizes_file_paths(
    entity_repository: EntityRepository,
    session_maker,
    app_config: BasicMemoryConfig,
    bulk_entities: list[Entity],
) -> None:
    """Bulk file lookup uses the same Path normalization as EntityRepository."""
    image = bulk_entities[-1]
    now = datetime.now(timezone.utc)
    project_id = entity_repository.project_id
    assert project_id is not None
    custom_permalink_note = Entity(
        title="Custom Guide",
        note_type="note",
        content_type="text/markdown",
        file_path="docs/Guide.md",
        permalink="hand-picked-guide",
        created_at=now,
        updated_at=now,
        project_id=project_id,
    )
    root_filename_note = Entity(
        title="Alpha — a descriptive human title",
        note_type="note",
        content_type="text/markdown",
        file_path="alpha_note.md",
        permalink="descriptive-alpha",
        created_at=now,
        updated_at=now,
        project_id=project_id,
    )
    unicode_filename_note = Entity(
        title="A descriptive French school title",
        note_type="note",
        content_type="text/markdown",
        file_path="École_note.md",
        permalink="descriptive-school",
        created_at=now,
        updated_at=now,
        project_id=project_id,
    )
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(session, custom_permalink_note)
        await entity_repository.add(session, root_filename_note)
        await entity_repository.add(session, unicode_filename_note)

    resolver = BulkLinkResolver(entity_repository, app_config)

    async with db.scoped_session(session_maker) as session:
        results = {
            request.link_text: entity
            for request, entity in (
                await resolver.resolve_relation_targets(
                    [
                        RelationTargetRequest(link_text)
                        for link_text in (
                            "./assets//image.png",
                            "docs/Guide",
                            "alpha_note",
                            "alpha-note",
                            "ALPHA-NOTE.MD",
                            "école-note",
                        )
                    ],
                    session=session,
                )
            ).items()
        }

    resolved_image = results["./assets//image.png"]
    assert resolved_image is not None
    assert resolved_image.id == image.id
    resolved_guide = results["docs/Guide"]
    assert resolved_guide is not None
    assert resolved_guide.id == custom_permalink_note.id
    for identifier in ("alpha_note", "alpha-note", "ALPHA-NOTE.MD"):
        resolved_root_note = results[identifier]
        assert resolved_root_note is not None
        assert resolved_root_note.id == root_filename_note.id
    resolved_unicode_note = results["école-note"]
    assert resolved_unicode_note is not None
    assert resolved_unicode_note.id == unicode_filename_note.id


def test_project_entity_index_declines_ambiguous_file_path_aliases(
    test_project: Project,
    bulk_entities: list[Entity],
) -> None:
    """Bulk resolution never chooses between colliding underscore/hyphen aliases."""
    now = datetime.now(timezone.utc)
    project_id = test_project.id
    aliases = [
        Entity(
            title="Hyphenated target",
            note_type="note",
            content_type="text/markdown",
            file_path="alpha-note.md",
            permalink="hyphenated-target",
            created_at=now,
            updated_at=now,
            project_id=project_id,
        ),
        Entity(
            title="Underscored target",
            note_type="note",
            content_type="text/markdown",
            file_path="alpha_note.md",
            permalink="underscored-target",
            created_at=now,
            updated_at=now,
            project_id=project_id,
        ),
    ]
    index = ProjectEntityIdentityIndex.from_entities(test_project, [*bulk_entities, *aliases])

    match = index.resolve_strict(
        "ALPHA-NOTE",
        include_project_permalinks=False,
        workspace_permalink=None,
    )

    assert match.entity is None


def test_project_entity_index_reports_title_derived_permalink_ambiguity(
    test_project: Project,
    bulk_entities: list[Entity],
) -> None:
    bulk_entities[1].permalink = "core-service"
    index = ProjectEntityIdentityIndex.from_entities(test_project, bulk_entities)

    match = index.resolve_strict(
        "Core Service",
        include_project_permalinks=False,
        workspace_permalink=None,
    )

    assert match.entity is None
    assert match.ambiguous


@pytest.mark.asyncio
async def test_bulk_resolution_routes_cross_project_targets(
    entity_repository: EntityRepository,
    session_maker,
    tmp_path,
    app_config: BasicMemoryConfig,
    bulk_entities: list[Entity],
) -> None:
    """Explicit and project/path references resolve from one multi-project snapshot."""
    project_repository = ProjectRepository()
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        other_project = await project_repository.create(
            session,
            {
                "name": "Other Project",
                "description": "Secondary project",
                "path": str(tmp_path / "other-project"),
                "is_active": True,
                "is_default": False,
            },
        )
        other_entity_repository = EntityRepository(project_id=other_project.id)
        target = await other_entity_repository.add(
            session,
            Entity(
                title="Cross Project Note",
                note_type="note",
                content_type="text/markdown",
                file_path="docs/Cross Project Note.md",
                permalink=note_permalink(
                    other_project,
                    "docs/cross-project-note",
                    app_config,
                ),
                created_at=now,
                updated_at=now,
                project_id=other_project.id,
            ),
        )

    resolver = BulkLinkResolver(
        entity_repository,
        app_config,
        project_repository=project_repository,
    )
    async with db.scoped_session(session_maker) as session:
        results = {
            request.link_text: entity
            for request, entity in (
                await resolver.resolve_relation_targets(
                    [
                        RelationTargetRequest(link_text)
                        for link_text in (
                            "other project::Cross Project Note",
                            "other project::Cross Project Note#Decisions",
                            "Other Project/docs/cross-project-note",
                            "missing::Cross Project Note",
                        )
                    ],
                    session=session,
                )
            ).items()
        }

    explicit_result = results["other project::Cross Project Note"]
    path_result = results["Other Project/docs/cross-project-note"]
    assert explicit_result is not None
    assert path_result is not None
    assert explicit_result.id == target.id
    assert path_result.id == target.id
    # A heading after the qualified note part still routes to that project.
    assert results["other project::Cross Project Note#Decisions"] == explicit_result
    assert results["missing::Cross Project Note"] is None


@pytest.mark.asyncio
async def test_bulk_resolution_skips_database_work_for_an_empty_batch(
    entity_repository: EntityRepository,
    session_maker,
    app_config: BasicMemoryConfig,
) -> None:
    resolver = BulkLinkResolver(entity_repository, app_config)

    async with db.scoped_session(session_maker) as session:
        assert await resolver.resolve_relation_targets([], session=session) == {}


@pytest.mark.asyncio
async def test_bulk_resolution_requires_the_current_project_to_exist(
    session_maker,
    app_config: BasicMemoryConfig,
) -> None:
    resolver = BulkLinkResolver(EntityRepository(project_id=999_999), app_config)

    async with db.scoped_session(session_maker) as session:
        with pytest.raises(RuntimeError, match="Current project 999999 does not exist"):
            await resolver.resolve_relation_targets(
                [RelationTargetRequest("Target")], session=session
            )


@pytest.mark.asyncio
async def test_path_targets_resolve_from_the_note_that_carries_them(
    entity_repository: EntityRepository,
    test_project: Project,
    session_maker,
    app_config: BasicMemoryConfig,
) -> None:
    """The same authored path names a different file from each source note."""
    now = datetime.now(timezone.utc)
    entities = [
        Entity(
            title=title,
            note_type="note",
            content_type="text/markdown",
            file_path=file_path,
            permalink=permalink,
            created_at=now,
            updated_at=now,
            project_id=test_project.id,
        )
        for title, file_path, permalink in (
            ("Alpha Guide", "alpha/Guide.md", "alpha/guide"),
            ("Beta Guide", "beta/Guide.md", "beta/guide"),
            ("Shared", "Shared.md", "shared"),
        )
    ]
    async with db.scoped_session(session_maker) as session:
        for entity in entities:
            await entity_repository.add(session, entity)
    alpha_guide, beta_guide, shared = entities
    from_alpha = RelationTargetRequest("./Guide.md", source_path="alpha/notes.md")
    from_beta = RelationTargetRequest("./Guide.md", source_path="beta/notes.md")
    up_from_alpha = RelationTargetRequest("../Shared.md", source_path="alpha/notes.md")
    wikilink_from_beta = RelationTargetRequest("[[../Shared.md|the shared note]]", "beta/notes.md")
    rooted = RelationTargetRequest("/beta/Guide.md", source_path="alpha/notes.md")
    escaping = RelationTargetRequest("../../Shared.md", source_path="alpha/notes.md")
    no_source = RelationTargetRequest("../Shared.md")
    by_title = RelationTargetRequest("./guide", source_path="alpha/notes.md")

    async with db.scoped_session(session_maker) as session:
        results = await BulkLinkResolver(entity_repository, app_config).resolve_relation_targets(
            [
                from_alpha,
                from_beta,
                up_from_alpha,
                wikilink_from_beta,
                rooted,
                escaping,
                no_source,
                by_title,
            ],
            session=session,
        )

    assert {request: entity.id if entity else None for request, entity in results.items()} == {
        from_alpha: alpha_guide.id,
        from_beta: beta_guide.id,
        up_from_alpha: shared.id,
        wikilink_from_beta: shared.id,
        rooted: beta_guide.id,
        escaping: None,
        no_source: None,
        # A path names a file exactly; it never falls back to a permalink or title.
        by_title: None,
    }


@pytest.mark.asyncio
async def test_bulk_resolution_retries_own_project_qualified_targets(
    entity_repository: EntityRepository,
    search_service,
    session_maker,
    app_config: BasicMemoryConfig,
    test_project: Project,
    bulk_entities: list[Entity],
) -> None:
    """`[[<project>/assets/image.png]]` and `[[<project>/Title]]` resolve like LinkResolver."""
    auth_service, _, _, image = bulk_entities
    regular_resolver = LinkResolver(entity_repository, search_service, session_maker, app_config)
    bulk_resolver = BulkLinkResolver(entity_repository, app_config)
    link_texts = [
        f"{test_project.permalink}/{image.file_path}",
        f"{test_project.permalink}/{auth_service.title}",
    ]

    async with db.scoped_session(session_maker) as session:
        bulk_results = await bulk_resolver.resolve_relation_targets(
            [RelationTargetRequest(link_text) for link_text in link_texts],
            session=session,
        )
        for link_text, expected in zip(link_texts, (image, auth_service)):
            regular = await regular_resolver.resolve_link(
                link_text, strict=True, load_relations=False, session=session
            )
            bulk = bulk_results[RelationTargetRequest(link_text)]
            assert regular is not None and regular.id == expected.id, link_text
            assert bulk is not None and bulk.id == expected.id, link_text


@pytest.mark.asyncio
async def test_bulk_resolution_strips_workspace_and_project_prefixes(
    entity_repository: EntityRepository,
    session_maker,
    app_config: BasicMemoryConfig,
    test_project: Project,
    bulk_entities: list[Entity],
) -> None:
    """`[[<workspace>/<project>/assets/image.png]]` resolves on a workspace route."""
    from basic_memory.workspace_context import workspace_permalink_context

    image = bulk_entities[-1]
    link_text = f"team-paul/{test_project.permalink}/{image.file_path}"
    bulk_resolver = BulkLinkResolver(entity_repository, app_config)

    with workspace_permalink_context("team-paul", "organization"):
        async with db.scoped_session(session_maker) as session:
            results = await bulk_resolver.resolve_relation_targets(
                [RelationTargetRequest(link_text)], session=session
            )

    resolved = results[RelationTargetRequest(link_text)]
    assert resolved is not None and resolved.id == image.id


@pytest.mark.asyncio
async def test_bulk_resolution_matches_regular_for_markdown_paths_that_slug_alike(
    entity_repository: EntityRepository,
    search_service,
    session_maker,
    app_config: BasicMemoryConfig,
    test_project: Project,
) -> None:
    """Links to a `.md` path index to the note a read of that path returns.

    Covers a dotted name beside its stem (`X.ai.md`, `X.md`), two files whose names slug
    alike (`Foo Bar.md`, `foo-bar.md`), and a permalink another note declared, which still wins.
    """
    now = datetime.now(timezone.utc)
    rows = {
        "entities/X.md": "entities/x",
        "entities/X.ai.md": "entities/x.ai",
        "notes/foo-bar.md": "notes/foo-bar",
        "notes/Foo Bar.md": "notes/foo-bar-1",
        "claimed/Taken.md": "claimed/taken-file",
        "owner.md": "claimed/taken",
    }
    entities = {
        path: Entity(
            title=path.rsplit("/", 1)[-1].removesuffix(".md"),
            note_type="note",
            content_type="text/markdown",
            file_path=path,
            permalink=note_permalink(test_project, permalink, app_config),
            created_at=now,
            updated_at=now,
            project_id=test_project.id,
        )
        for path, permalink in rows.items()
    }
    async with db.scoped_session(session_maker) as session:
        for entity in entities.values():
            await entity_repository.add(session, entity)

    regular_resolver = LinkResolver(entity_repository, search_service, session_maker, app_config)
    bulk_resolver = BulkLinkResolver(entity_repository, app_config)
    expected = {
        "entities/X.md": entities["entities/X.md"],
        "entities/X.ai.md": entities["entities/X.ai.md"],
        "notes/foo-bar.md": entities["notes/foo-bar.md"],
        "notes/Foo Bar.md": entities["notes/Foo Bar.md"],
        "claimed/Taken.md": entities["owner.md"],
    }

    async with db.scoped_session(session_maker) as session:
        bulk_results = await bulk_resolver.resolve_relation_targets(
            [RelationTargetRequest(link_text) for link_text in expected],
            session=session,
        )
        for link_text, entity in expected.items():
            regular_result = await regular_resolver.resolve_link(
                link_text, strict=True, load_relations=False, session=session
            )
            bulk_result = bulk_results[RelationTargetRequest(link_text)]
            assert regular_result is not None and regular_result.id == entity.id, link_text
            assert bulk_result is not None and bulk_result.id == entity.id, link_text


@pytest.mark.asyncio
async def test_heading_fragment_resolves_to_its_note(
    entity_repository: EntityRepository,
    search_service,
    session_maker,
    app_config: BasicMemoryConfig,
    bulk_entities: list[Entity],
) -> None:
    """`[[Note#Heading]]` points at the note; the fragment is authored navigation (#135).

    Both resolvers agree on the spelling. A path target keeps carrying its fragment
    and still resolves the file it names, and a block anchor names nothing.
    """
    auth_service = bulk_entities[0]
    fragments = {
        "components/Auth Service.md#Budget Discussion": auth_service.id,
        "Auth Service#Budget Discussion": auth_service.id,
        "./components/Auth Service.md#Budget": auth_service.id,
        "Auth Service#^block-id": None,
        "Missing Note#Heading": None,
    }
    requests = [
        RelationTargetRequest(
            link_text, source_path="Source.md" if link_text.startswith("./") else None
        )
        for link_text in fragments
    ]

    bulk_resolver = BulkLinkResolver(entity_repository, app_config)
    regular_resolver = LinkResolver(entity_repository, search_service, session_maker, app_config)

    async with db.scoped_session(session_maker) as session:
        bulk_results = await bulk_resolver.resolve_relation_targets(requests, session=session)
        for request in requests:
            expected_id = fragments[request.link_text]
            bulk_result = bulk_results[request]
            assert (bulk_result.id if bulk_result else None) == expected_id, request.link_text
            regular_result = await regular_resolver.resolve_link(
                request.link_text,
                strict=True,
                source_path=request.source_path,
                load_relations=False,
                session=session,
            )
            assert (regular_result.id if regular_result else None) == expected_id, request.link_text


@pytest.mark.asyncio
async def test_heading_split_prefers_a_note_named_with_a_hash(
    entity_repository: EntityRepository,
    session_maker,
    app_config: BasicMemoryConfig,
    test_project: Project,
) -> None:
    """A note genuinely named with a '#' wins over reading it as note plus heading (#135).

    The literal spelling is looked up first, so `C# Notes` is that note even though
    its first '#' could have been read as the start of a heading.
    """
    now = datetime.now(timezone.utc)
    hash_note = Entity(
        title="C# Notes",
        note_type="note",
        content_type="text/markdown",
        file_path="C# Notes.md",
        permalink=note_permalink(test_project, "c-notes", app_config),
        created_at=now,
        updated_at=now,
        project_id=test_project.id,
    )
    single_letter_note = Entity(
        title="C",
        note_type="note",
        content_type="text/markdown",
        file_path="C.md",
        permalink=note_permalink(test_project, "c", app_config),
        created_at=now,
        updated_at=now,
        project_id=test_project.id,
    )
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(session, hash_note)
        await entity_repository.add(session, single_letter_note)

    resolver = BulkLinkResolver(entity_repository, app_config)

    async with db.scoped_session(session_maker) as session:
        results = await resolver.resolve_relation_targets(
            [RelationTargetRequest("C# Notes")], session=session
        )

    resolved = results[RelationTargetRequest("C# Notes")]
    assert resolved is not None and resolved.id == hash_note.id


@pytest.mark.asyncio
async def test_an_ambiguous_hash_name_does_not_fall_back_to_its_note_part(
    entity_repository: EntityRepository,
    session_maker,
    app_config: BasicMemoryConfig,
    test_project: Project,
) -> None:
    """Two `C# Notes` are ambiguous, so the note part `C` must not win (#135).

    `bm_read` re-raises AMBIGUOUS for the same spelling, so relation repair must
    leave the target unresolved instead of binding it to `C`.
    """
    now = datetime.now(timezone.utc)
    for file_path, permalink in (
        ("one/C# Notes.md", "one/c-notes"),
        ("two/C# Notes.md", "two/c-notes"),
    ):
        async with db.scoped_session(session_maker) as session:
            await entity_repository.add(
                session,
                Entity(
                    title="C# Notes",
                    note_type="note",
                    content_type="text/markdown",
                    file_path=file_path,
                    permalink=note_permalink(test_project, permalink, app_config),
                    created_at=now,
                    updated_at=now,
                    project_id=test_project.id,
                ),
            )
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(
            session,
            Entity(
                title="C",
                note_type="note",
                content_type="text/markdown",
                file_path="C.md",
                permalink=note_permalink(test_project, "c", app_config),
                created_at=now,
                updated_at=now,
                project_id=test_project.id,
            ),
        )

    resolver = BulkLinkResolver(entity_repository, app_config)

    async with db.scoped_session(session_maker) as session:
        results = await resolver.resolve_relation_targets(
            [RelationTargetRequest("C# Notes")], session=session
        )

    assert results[RelationTargetRequest("C# Notes")] is None


@pytest.mark.asyncio
async def test_a_slug_of_the_fragment_does_not_steal_another_note(
    entity_repository: EntityRepository,
    search_service,
    session_maker,
    app_config: BasicMemoryConfig,
    test_project: Project,
) -> None:
    """`Plan#Budget` resolves to `Plan`, not to its slug neighbour `Plan Budget` (#135).

    `generate_permalink('Plan#Budget')` is `plan-budget`, the permalink of the
    unrelated `Plan Budget`, so the derived permalink candidate must not match.
    """
    now = datetime.now(timezone.utc)
    plan = Entity(
        title="Plan",
        note_type="note",
        content_type="text/markdown",
        file_path="Plan.md",
        permalink=note_permalink(test_project, "plan", app_config),
        created_at=now,
        updated_at=now,
        project_id=test_project.id,
    )
    plan_budget = Entity(
        title="Plan Budget",
        note_type="note",
        content_type="text/markdown",
        file_path="Plan Budget.md",
        permalink=note_permalink(test_project, "plan-budget", app_config),
        created_at=now,
        updated_at=now,
        project_id=test_project.id,
    )
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(session, plan)
        await entity_repository.add(session, plan_budget)

    request = RelationTargetRequest("Plan#Budget")
    async with db.scoped_session(session_maker) as session:
        results = await BulkLinkResolver(entity_repository, app_config).resolve_relation_targets(
            [request], session=session
        )
        bulk_result = results[request]
        assert bulk_result is not None and bulk_result.id == plan.id

        regular = await LinkResolver(
            entity_repository, search_service, session_maker, app_config
        ).resolve_link("Plan#Budget", strict=True, load_relations=False, session=session)
        assert regular is not None and regular.id == plan.id


@pytest.mark.asyncio
async def test_a_project_separator_in_the_heading_does_not_qualify_the_link(
    entity_repository: EntityRepository,
    app_config: BasicMemoryConfig,
    session_maker,
    bulk_entities: list[Entity],
) -> None:
    """`[[Auth Service#std::vector]]` is a heading, not a project reference (#135).

    Marking the target qualified routed it through a project named 'Auth Service#std',
    which does not exist, so the relation was dropped until a reindex repaired it.
    """
    request = RelationTargetRequest("Auth Service#std::vector")

    async with db.scoped_session(session_maker) as session:
        results = await BulkLinkResolver(entity_repository, app_config).resolve_relation_targets(
            [request], session=session
        )

    bulk_result = results[request]
    assert bulk_result is not None
    assert bulk_result.id == bulk_entities[0].id


@pytest.mark.asyncio
async def test_targeted_lookups_answer_like_the_whole_project(
    entity_repository: EntityRepository,
    test_project: Project,
    app_config: BasicMemoryConfig,
    session_maker,
    bulk_entities: list[Entity],
) -> None:
    """Reading only the notes a link could name never changes which note it resolves to.

    `resolve_relation_targets_among` over every note is the whole-project answer. A lookup
    key the targeted query misses shows up here as a different note, or a lost ambiguity.
    """
    now = datetime.now(timezone.utc)
    more_notes = [
        # (title, file path, permalink)
        ("C# Notes", "lang/C# Notes.md", "lang/c-notes"),
        ("C", "lang/C.md", "lang/c"),
        ("Plan", "Plan.md", "plan"),
        ("Plan Budget", "Plan Budget.md", "plan-budget"),
        ("Claude", "ai/Claude.md", "ai/claude"),
        ("Claude AI", "ai/Claude.ai.md", "ai/claude.ai"),
        ("Hyphen", "alias/alpha-note.md", "alias/hyphen"),
        ("Underscore", "alias/alpha_note.md", "alias/underscore"),
        ("Lone Alias", "alias/beta_note.md", "alias/lone"),
        ("Custom", "docs/Guide.md", "ses_AbCd"),
        ("Nested", f"{test_project.permalink}/Nested.md", f"{test_project.permalink}/nested"),
        ("École", "École_note.md", "ecole-note"),
    ]
    notes = [
        Entity(
            title=title,
            note_type="note",
            content_type="text/markdown",
            file_path=file_path,
            permalink=note_permalink(test_project, permalink, app_config),
            created_at=now,
            updated_at=now,
            project_id=test_project.id,
        )
        for title, file_path, permalink in more_notes
    ]
    async with db.scoped_session(session_maker) as session:
        for note in notes:
            await entity_repository.add(session, note)

    everything = [*bulk_entities, *notes]
    spellings = {
        spelling
        for note in everything
        for name in (note.title, note.file_path, note.file_path.removesuffix(".md"), note.permalink)
        if name is not None
        for spelling in (
            name,
            name.upper(),
            name.replace("_", "-"),
            f"{name}#Heading",
            f"{test_project.permalink}/{name}",
            f"{test_project.name}::{name}",
        )
    }
    requests = [
        *(RelationTargetRequest(spelling) for spelling in sorted(spellings)),
        *(RelationTargetRequest(note.external_id.upper()) for note in everything),
        RelationTargetRequest("./C.md", source_path="lang/index.md"),
        RelationTargetRequest("../Plan.md", source_path="lang/index.md"),
        RelationTargetRequest("/ai/Claude.ai.md", source_path="lang/index.md"),
        RelationTargetRequest("Nothing Like This"),
        RelationTargetRequest("/"),
    ]

    resolver = BulkLinkResolver(entity_repository, app_config)
    targeted: dict[RelationTargetRequest, str | None] = {}
    async with db.scoped_session(session_maker) as session:
        # One link per call: in a shared batch, another link's lookup can read the note
        # this one needs and hide a key this one is missing.
        for request in requests:
            found = (await resolver.resolve_relation_targets([request], session=session))[request]
            targeted[request] = found.file_path if found else None
        whole_project = {
            request: entity.file_path if entity else None
            for request, entity in (
                await resolver.resolve_relation_targets_among(requests, everything, session=session)
            ).items()
        }

    assert targeted == whole_project
    # The spellings above cover matches and refusals, not only one of them.
    assert set(targeted.values()) >= {None, *(note.file_path for note in notes[:6])}


@pytest.mark.asyncio
async def test_a_large_batch_of_targets_is_split_across_statements(
    entity_repository: EntityRepository,
    app_config: BasicMemoryConfig,
    session_maker,
    bulk_entities: list[Entity],
) -> None:
    """A whole-project pass can carry thousands of links, more than one statement can bind."""
    requests = [RelationTargetRequest(f"Missing {n}") for n in range(40_000)]
    requests.append(RelationTargetRequest(bulk_entities[0].title))

    async with db.scoped_session(session_maker) as session:
        results = await BulkLinkResolver(entity_repository, app_config).resolve_relation_targets(
            requests, session=session
        )

    found = {request.link_text: entity.id for request, entity in results.items() if entity}
    assert found == {bulk_entities[0].title: bulk_entities[0].id}
