"""Tests for link resolution service."""

import uuid
from datetime import datetime, timezone

import pytest

import pytest_asyncio

from basic_memory.services.note_placement import note_path_readings
from basic_memory import db
from basic_memory.models.knowledge import Entity as EntityModel
from basic_memory.repository import EntityRepository
from basic_memory.schemas.base import Entity as EntitySchema
from basic_memory.services.link_resolver import LinkResolver


@pytest_asyncio.fixture
async def test_entities(entity_service, file_service):
    """Create a set of test entities.

    ├── components
    │   ├── Auth Service.md
    │   └── Core Service.md
    ├── config
    │   └── Service Config.md
    └── specs
        └── Core Features.md

    """

    e1, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Core Service",
            note_type="component",
            directory="components",
            project=entity_service.repository.project_id,
        )
    )
    e2, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Service Config",
            note_type="config",
            directory="config",
            project=entity_service.repository.project_id,
        )
    )
    e3, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Auth Service",
            note_type="component",
            directory="components",
            project=entity_service.repository.project_id,
        )
    )
    e4, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Core Features",
            note_type="specs",
            directory="specs",
            project=entity_service.repository.project_id,
        )
    )
    e5, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Sub Features 1",
            note_type="specs",
            directory="specs/subspec",
            project=entity_service.repository.project_id,
        )
    )
    e6, _ = await entity_service.create_or_update_entity(
        EntitySchema(
            title="Sub Features 2",
            note_type="specs",
            directory="specs/subspec",
            project=entity_service.repository.project_id,
        )
    )

    # non markdown entity
    async with db.scoped_session(entity_service.session_maker) as session:
        e7 = await entity_service.repository.add(
            session,
            EntityModel(
                title="Image.png",
                note_type="file",
                content_type="image/png",
                file_path="Image.png",
                permalink="image",  # Required for Postgres NOT NULL constraint
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
                project_id=entity_service.repository.project_id,
            ),
        )

    e8 = await entity_service.create_entity(  # duplicate title
        EntitySchema(
            title="Core Service",
            note_type="component",
            directory="components2",
            project=entity_service.repository.project_id,
        )
    )

    return [e1, e2, e3, e4, e5, e6, e7, e8]


@pytest_asyncio.fixture
async def link_resolver(
    entity_repository, search_service, test_entities, session_maker, app_config
):
    """Create LinkResolver instance with indexed test data."""
    # Index all test entities
    for entity in test_entities:
        await search_service.index_entity(entity)

    return LinkResolver(entity_repository, search_service, session_maker, app_config)


@pytest.fixture
def project_prefix(test_entities) -> str:
    """Project permalink prefix for expected permalinks."""
    return test_entities[0].permalink.split("/", 1)[0]


@pytest.mark.asyncio
async def test_exact_permalink_match(link_resolver, test_entities, project_prefix):
    """Test resolving a link that exactly matches a permalink."""
    entity = await link_resolver.resolve_link("components/core-service")
    assert entity.permalink == f"{project_prefix}/components/core-service"


@pytest.mark.asyncio
async def test_exact_title_match(link_resolver, test_entities, project_prefix):
    """Test resolving a link that matches an entity title."""
    entity = await link_resolver.resolve_link("Core Service")
    assert entity.permalink == f"{project_prefix}/components/core-service"


@pytest.mark.asyncio
async def test_duplicate_title_match(link_resolver, test_entities, project_prefix):
    """Test resolving a link that matches an entity title."""
    entity = await link_resolver.resolve_link("Core Service")
    assert entity.permalink == f"{project_prefix}/components/core-service"


@pytest.mark.asyncio
async def test_fuzzy_title_partial_match(link_resolver, project_prefix):
    # Test partial match
    result = await link_resolver.resolve_link("Auth Serv")
    assert result is not None, "Did not find partial match"
    assert result.permalink == f"{project_prefix}/components/auth-service"


@pytest.mark.asyncio
async def test_fuzzy_title_exact_match(link_resolver, project_prefix):
    # Test partial match
    result = await link_resolver.resolve_link("auth-service")
    assert result.permalink == f"{project_prefix}/components/auth-service"


@pytest.mark.asyncio
async def test_link_text_normalization(link_resolver):
    """Test link text normalization."""
    # Basic normalization
    text, alias = link_resolver._normalize_link_text("[[Core Service]]")
    assert text == "Core Service"
    assert alias is None

    # With alias
    text, alias = link_resolver._normalize_link_text("[[Core Service|Main Service]]")
    assert text == "Core Service"
    assert alias == "Main Service"

    # Extra whitespace
    text, alias = link_resolver._normalize_link_text("  [[  Core Service  |  Main Service  ]]  ")
    assert text == "Core Service"
    assert alias == "Main Service"


@pytest.mark.asyncio
async def test_resolve_none(link_resolver):
    """Test resolving non-existent entity."""
    # Basic new entity
    assert await link_resolver.resolve_link("New Feature") is None


@pytest.mark.asyncio
async def test_resolve_file(link_resolver):
    """Test resolving non-existent entity."""
    # Basic new entity
    resolved = await link_resolver.resolve_link("Image.png")
    assert resolved is not None
    assert resolved.note_type == "file"
    assert resolved.title == "Image.png"


@pytest.mark.asyncio
async def test_folder_title_pattern_with_md_extension(link_resolver, test_entities, project_prefix):
    """Test resolving folder/title patterns that need .md extension added.

    This tests the new logic added in step 4 of resolve_link that handles
    patterns like 'folder/title' by trying 'folder/title.md' as file path.
    """
    # Test folder/title pattern for markdown entities
    # "components/Core Service" should resolve to file path "components/Core Service.md"
    entity = await link_resolver.resolve_link("components/Core Service")
    assert entity is not None
    assert entity.permalink == f"{project_prefix}/components/core-service"
    assert entity.file_path == "components/Core Service.md"

    # Test with different entity
    entity = await link_resolver.resolve_link("config/Service Config")
    assert entity is not None
    assert entity.permalink == f"{project_prefix}/config/service-config"
    assert entity.file_path == "config/Service Config.md"

    # Test with nested folder structure
    entity = await link_resolver.resolve_link("specs/subspec/Sub Features 1")
    assert entity is not None
    assert entity.permalink == f"{project_prefix}/specs/subspec/sub-features-1"
    assert entity.file_path == "specs/subspec/Sub Features 1.md"

    # Test that it doesn't try to add .md to things that already have it
    entity = await link_resolver.resolve_link("components/Core Service.md")
    assert entity is not None
    assert entity.permalink == f"{project_prefix}/components/core-service"

    # A nonexistent root filename still stays unresolved.
    entity = await link_resolver.resolve_link("NonExistent")
    assert entity is None

    # Test that it doesn't interfere with exact permalink matches
    entity = await link_resolver.resolve_link("components/core-service")
    assert entity is not None
    assert entity.permalink == f"{project_prefix}/components/core-service"


@pytest.mark.asyncio
async def test_root_filename_alias_resolves_descriptive_title(
    entity_repository, session_maker, link_resolver
):
    """Root filename stems resolve independently of title and permalink (#1253)."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        target = await entity_repository.add(
            session,
            EntityModel(
                title="Alpha — a descriptive human title",
                note_type="note",
                content_type="text/markdown",
                file_path="alpha_note.md",
                permalink="descriptive-alpha",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )

    for identifier in ("alpha_note", "alpha-note", "ALPHA-NOTE", "ALPHA-NOTE.MD"):
        result = await link_resolver.resolve_link(identifier, strict=True, use_search=False)
        assert result is not None, identifier
        assert result.id == target.id


@pytest.mark.asyncio
async def test_file_path_alias_uses_backend_independent_unicode_casefolding(
    entity_repository, session_maker, link_resolver
):
    """SQLite and Postgres resolve non-ASCII filename case with identical rules."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        target = await entity_repository.add(
            session,
            EntityModel(
                title="A descriptive French school title",
                note_type="note",
                content_type="text/markdown",
                file_path="École_note.md",
                permalink="descriptive-school",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )

    result = await link_resolver.resolve_link("école-note", strict=True, use_search=False)

    assert result is not None
    assert result.id == target.id


@pytest.mark.asyncio
async def test_file_path_alias_collision_does_not_guess(
    entity_repository, session_maker, link_resolver
):
    """A forgiving alias must stay unresolved when two exact paths normalize to it."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        hyphenated = await entity_repository.add(
            session,
            EntityModel(
                title="Hyphenated target",
                note_type="note",
                content_type="text/markdown",
                file_path="alpha-note.md",
                permalink="hyphenated-target",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )
        await entity_repository.add(
            session,
            EntityModel(
                title="Underscored target",
                note_type="note",
                content_type="text/markdown",
                file_path="alpha_note.md",
                permalink="underscored-target",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )

    ambiguous = await link_resolver.resolve_link("ALPHA-NOTE", use_search=False)
    assert ambiguous is None

    exact = await link_resolver.resolve_link("alpha-note.md", use_search=False)
    assert exact is not None
    assert exact.id == hyphenated.id


# Tests for strict mode parameter combinations
@pytest.mark.asyncio
async def test_strict_mode_parameter_combinations(link_resolver, test_entities, project_prefix):
    """Test all combinations of use_search and strict parameters."""

    # Test queries
    exact_match = "Auth Service"  # Should always work (unique title)
    fuzzy_match = "Auth Serv"  # Should only work with fuzzy search enabled
    non_existent = "Does Not Exist"  # Should never work

    # Case 1: use_search=True, strict=False (default behavior - fuzzy matching allowed)
    result = await link_resolver.resolve_link(exact_match, use_search=True, strict=False)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/auth-service"

    result = await link_resolver.resolve_link(fuzzy_match, use_search=True, strict=False)
    assert result is not None  # Should find "Auth Service" via fuzzy matching
    assert result.permalink == f"{project_prefix}/components/auth-service"

    result = await link_resolver.resolve_link(non_existent, use_search=True, strict=False)
    assert result is None

    # Case 2: use_search=True, strict=True (exact matches only, even with search enabled)
    result = await link_resolver.resolve_link(exact_match, use_search=True, strict=True)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/auth-service"

    result = await link_resolver.resolve_link(fuzzy_match, use_search=True, strict=True)
    assert result is None  # Should NOT find via fuzzy matching in strict mode

    result = await link_resolver.resolve_link(non_existent, use_search=True, strict=True)
    assert result is None

    # Case 3: use_search=False, strict=False (no search, exact repository matches only)
    result = await link_resolver.resolve_link(exact_match, use_search=False, strict=False)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/auth-service"

    result = await link_resolver.resolve_link(fuzzy_match, use_search=False, strict=False)
    assert result is None  # No search means no fuzzy matching

    result = await link_resolver.resolve_link(non_existent, use_search=False, strict=False)
    assert result is None

    # Case 4: use_search=False, strict=True (redundant but should work same as case 3)
    result = await link_resolver.resolve_link(exact_match, use_search=False, strict=True)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/auth-service"

    result = await link_resolver.resolve_link(fuzzy_match, use_search=False, strict=True)
    assert result is None  # No search means no fuzzy matching

    result = await link_resolver.resolve_link(non_existent, use_search=False, strict=True)
    assert result is None


@pytest.mark.asyncio
async def test_exact_match_types_in_strict_mode(link_resolver, test_entities, project_prefix):
    """Test that all types of exact matches work in strict mode."""

    # 1. Exact permalink match
    result = await link_resolver.resolve_link("components/core-service", strict=True)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/core-service"

    # 2. Exact title match (unique title — an ambiguous title is covered separately by
    #    test_duplicate_title_raises_ambiguous_in_strict_mode).
    result = await link_resolver.resolve_link("Auth Service", strict=True)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/auth-service"

    # 3. Exact file path match
    result = await link_resolver.resolve_link("components/Core Service.md", strict=True)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/core-service"

    # 4. Folder/title pattern with .md extension added
    result = await link_resolver.resolve_link("components/Core Service", strict=True)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/core-service"

    # 5. Non-markdown file (Image.png)
    result = await link_resolver.resolve_link("Image.png", strict=True)
    assert result is not None
    assert result.title == "Image.png"


@pytest.mark.asyncio
async def test_fuzzy_matching_blocked_in_strict_mode(link_resolver, test_entities):
    """Test that various fuzzy matching scenarios are blocked in strict mode."""

    # Partial matches that would work in normal mode
    fuzzy_queries = [
        "Auth Serv",  # Partial title
        "auth-service",  # Lowercase permalink variation
        "Core",  # Single word from title
        "Service",  # Common word
        "Serv",  # Partial word
    ]

    for query in fuzzy_queries:
        # Should NOT work in strict mode
        strict_result = await link_resolver.resolve_link(query, strict=True)
        assert strict_result is None, f"Query '{query}' should return None in strict mode"


@pytest.mark.asyncio
async def test_link_normalization_with_strict_mode(link_resolver, test_entities, project_prefix):
    """Test that link normalization still works in strict mode."""

    # Test bracket removal and alias handling in strict mode. Use a unique title so this
    # exercises normalization, not duplicate-title resolution (ambiguity is covered by
    # test_duplicate_title_raises_ambiguous_in_strict_mode).
    queries_and_expected = [
        ("[[Auth Service]]", f"{project_prefix}/components/auth-service"),
        ("[[Auth Service|Main]]", f"{project_prefix}/components/auth-service"),
        ("  [[  Auth Service  ]]  ", f"{project_prefix}/components/auth-service"),
    ]

    for query, expected_permalink in queries_and_expected:
        result = await link_resolver.resolve_link(query, strict=True)
        assert result is not None, f"Query '{query}' should find entity in strict mode"
        assert result.permalink == expected_permalink


@pytest.mark.asyncio
async def test_duplicate_title_raises_ambiguous_in_strict_mode(
    link_resolver, test_entities, project_prefix
):
    """Strict resolution refuses to guess between same-title notes (#1148).

    "Core Service" appears twice (components/core-service and components2/core-service). A
    destructive (strict) resolve — edit_note / move_note — must fail loud instead of silently
    picking the shortest path, which is how those tools landed on the wrong entity when an
    original and a `-1` duplicate coexisted.
    """
    from basic_memory.services.exceptions import AmbiguousIdentifierError

    with pytest.raises(AmbiguousIdentifierError) as exc_info:
        await link_resolver.resolve_link("Core Service", strict=True)

    message = str(exc_info.value)
    assert "Core Service" in message
    assert f"{project_prefix}/components/core-service" in message
    assert f"{project_prefix}/components2/core-service" in message
    assert "exact permalink or external_id" in message
    # Both candidates are exposed for programmatic handling.
    assert len(exc_info.value.candidates) == 2


@pytest.mark.asyncio
async def test_duplicate_title_non_strict_keeps_shortest_path(link_resolver, project_prefix):
    """Non-strict resolution (wiki links, reads) still picks shortest path and never raises."""
    result = await link_resolver.resolve_link("Core Service", strict=False)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/core-service"


@pytest.mark.asyncio
async def test_unique_title_still_resolves_in_strict_mode(link_resolver, project_prefix):
    """A title with a single match is unaffected — strict resolution returns it, no error."""
    result = await link_resolver.resolve_link("Auth Service", strict=True)
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/auth-service"


@pytest.mark.asyncio
async def test_exact_file_path_wins_over_ambiguous_title_in_strict_mode(
    entity_repository, session_maker, link_resolver
):
    """An exact, unique file path disambiguates even when the title is shared (#1148, P2).

    Two notes share the title "Diagram.png"; only one has file_path equal to the identifier.
    File paths are part of the resolver contract and more precise than a title, so strict
    resolution must return the exact-path match rather than raising AmbiguousIdentifierError.
    Permalinks here are non-derived so the permalink step does not short-circuit first.
    """
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(
            session,
            EntityModel(
                title="Diagram.png",
                note_type="file",
                content_type="image/png",
                file_path="Diagram.png",
                permalink="diagram-root",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )
        await entity_repository.add(
            session,
            EntityModel(
                title="Diagram.png",
                note_type="file",
                content_type="image/png",
                file_path="archive/old-diagram.png",
                permalink="diagram-archive",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )

    result = await link_resolver.resolve_link("Diagram.png", strict=True)
    assert result is not None
    assert result.file_path == "Diagram.png"
    assert result.permalink == "diagram-root"


@pytest.mark.asyncio
async def test_ambiguous_title_not_bypassed_via_title_derived_permalink_in_strict_mode(
    entity_repository, session_maker, link_resolver
):
    """A duplicated title must not resolve via its own slug under a strict op (#1148, P1 follow-up).

    The original owns the title-derived permalink ("widget"); a duplicate got "widget-1".
    build_permalink_resolution_candidates slugifies "Widget" to "widget", so without the guard the
    permalink step would silently return the original for edit/move. A strict resolve of the bare
    (ambiguous) title must raise; an exact permalink still resolves precisely.
    """
    from basic_memory.services.exceptions import AmbiguousIdentifierError

    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(
            session,
            EntityModel(
                title="Widget",
                note_type="note",
                content_type="text/markdown",
                file_path="Widget.md",
                permalink="widget",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )
        await entity_repository.add(
            session,
            EntityModel(
                title="Widget",
                note_type="note",
                content_type="text/markdown",
                file_path="archive/Widget.md",
                permalink="widget-1",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )

    # Bare, ambiguous title raises even though a title-derived permalink ("widget") exists.
    with pytest.raises(AmbiguousIdentifierError):
        await link_resolver.resolve_link("Widget", strict=True)

    # An exact permalink is a precise pointer and still resolves.
    result = await link_resolver.resolve_link("widget", strict=True)
    assert result is not None
    assert result.permalink == "widget"


@pytest.mark.asyncio
async def test_exact_custom_permalink_resolves_despite_ambiguous_title_in_strict_mode(
    entity_repository, session_maker, link_resolver
):
    """An explicit non-slug permalink is accepted verbatim even when the title is shared (#1148).

    Custom frontmatter permalinks (e.g. "API_V2") are not slug-shaped, so exactness must come from
    the raw candidate that matched, not from slug shape. A caller passing that exact permalink must
    resolve to its entity — otherwise the ambiguity error would name a permalink the resolver then
    refuses to accept.
    """
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(
            session,
            EntityModel(
                title="API_V2",
                note_type="note",
                content_type="text/markdown",
                file_path="API_V2.md",
                permalink="API_V2",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )
        await entity_repository.add(
            session,
            EntityModel(
                title="API_V2",
                note_type="note",
                content_type="text/markdown",
                file_path="archive/API_V2.md",
                permalink="api-v2-1",
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )

    result = await link_resolver.resolve_link("API_V2", strict=True)
    assert result is not None
    assert result.permalink == "API_V2"


@pytest.mark.asyncio
async def test_cross_project_link_resolution(
    session_maker, entity_repository, search_service, tmp_path, app_config
):
    """Test resolving explicit cross-project links."""
    from basic_memory.repository.project_repository import ProjectRepository

    project_repo = ProjectRepository()
    async with db.scoped_session(session_maker) as session:
        other_project = await project_repo.create(
            session,
            {
                "name": "other-project",
                "description": "Secondary project",
                "path": str(tmp_path / "other-project"),
                "is_active": True,
                "is_default": False,
            },
        )

        now = datetime.now(timezone.utc)
        other_entity_repo = EntityRepository(project_id=other_project.id)
        target = await other_entity_repo.add(
            session,
            EntityModel(
                title="Cross Project Note",
                note_type="note",
                content_type="text/markdown",
                file_path="docs/Cross Project Note.md",
                permalink=f"{other_project.permalink}/docs/cross-project-note",
                created_at=now,
                updated_at=now,
                project_id=other_project.id,
            ),
        )

    resolver = LinkResolver(entity_repository, search_service, session_maker, app_config)
    resolved = await resolver.resolve_link("other-project::Cross Project Note", strict=True)

    assert resolved is not None
    assert resolved.id == target.id
    assert resolved.project_id == other_project.id

    # A heading after the qualified note part still resolves to that note: the
    # note part carries the routing, and the fragment stays authored navigation.
    by_heading = await resolver.resolve_link(
        "other-project::Cross Project Note#Decisions", strict=True
    )
    assert by_heading is not None
    assert by_heading.id == target.id


@pytest.mark.asyncio
async def test_a_project_separator_in_the_heading_does_not_qualify_the_link(
    link_resolver, test_entities
):
    """`::` inside a heading is heading text, not the cross-project marker (#135).

    Reading it as routing sent the lookup to a project named 'Auth Service#std',
    which does not exist, so the spelling resolved only through the note-part retry.
    """
    auth_service = test_entities[2]

    for kwargs in ({"strict": True}, {"use_search": False}):
        result = await link_resolver.resolve_link("Auth Service#std::vector", **kwargs)
        assert result is not None, kwargs
        assert result.id == auth_service.id, kwargs


# ============================================================================
# Context-aware resolution tests (source_path parameter)
# ============================================================================


@pytest_asyncio.fixture
async def context_aware_entities(entity_repository, session_maker):
    """Create entities for testing context-aware resolution.

    Structure:
    ├── testing.md                    (title: "testing", root level)
    ├── main/
    │   └── testing/
    │       ├── testing.md            (title: "testing", nested)
    │       └── another-test.md       (title: "another-test")
    ├── other/
    │   └── testing.md                (title: "testing", different branch)
    └── deep/
        └── nested/
            └── folder/
                └── note.md           (title: "note")
    """
    entities = []
    now = datetime.now(timezone.utc)
    project_id = entity_repository.project_id

    async with db.scoped_session(session_maker) as session:
        # Root level testing.md
        e1 = await entity_repository.add(
            session,
            EntityModel(
                title="testing",
                note_type="note",
                content_type="text/markdown",
                file_path="testing.md",
                permalink="testing",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e1)

        # main/testing/testing.md
        e2 = await entity_repository.add(
            session,
            EntityModel(
                title="testing",
                note_type="note",
                content_type="text/markdown",
                file_path="main/testing/testing.md",
                permalink="main/testing/testing",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e2)

        # main/testing/another-test.md
        e3 = await entity_repository.add(
            session,
            EntityModel(
                title="another-test",
                note_type="note",
                content_type="text/markdown",
                file_path="main/testing/another-test.md",
                permalink="main/testing/another-test",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e3)

        # other/testing.md
        e4 = await entity_repository.add(
            session,
            EntityModel(
                title="testing",
                note_type="note",
                content_type="text/markdown",
                file_path="other/testing.md",
                permalink="other/testing",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e4)

        # deep/nested/folder/note.md
        e5 = await entity_repository.add(
            session,
            EntityModel(
                title="note",
                note_type="note",
                content_type="text/markdown",
                file_path="deep/nested/folder/note.md",
                permalink="deep/nested/folder/note",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e5)

        # deep/note.md (for ancestor testing)
        e6 = await entity_repository.add(
            session,
            EntityModel(
                title="note",
                note_type="note",
                content_type="text/markdown",
                file_path="deep/note.md",
                permalink="deep/note",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e6)

        # note.md at root (for ancestor testing)
        e7 = await entity_repository.add(
            session,
            EntityModel(
                title="note",
                note_type="note",
                content_type="text/markdown",
                file_path="note.md",
                permalink="note",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e7)

    return entities


@pytest_asyncio.fixture
async def context_link_resolver(
    entity_repository, search_service, context_aware_entities, session_maker, app_config
):
    """Create LinkResolver instance with context-aware test data.

    Note: We don't index entities for search because these tests focus on
    exact title/permalink matching, not fuzzy search. The entities are
    database-only records (no files on disk).
    """
    return LinkResolver(entity_repository, search_service, session_maker, app_config)


@pytest.mark.asyncio
async def test_source_path_same_folder_preference(context_link_resolver):
    """Test that links prefer notes in the same folder as the source."""
    # From main/testing/another-test.md, [[testing]] should find main/testing/testing.md
    result = await context_link_resolver.resolve_link(
        "testing", source_path="main/testing/another-test.md"
    )
    assert result is not None
    assert result.file_path == "main/testing/testing.md"


@pytest.mark.asyncio
async def test_source_path_from_root_prefers_root(context_link_resolver):
    """Test that links from root-level notes prefer root-level matches."""
    # From root-note.md, [[testing]] should find testing.md (root level)
    result = await context_link_resolver.resolve_link("testing", source_path="some-root-note.md")
    assert result is not None
    assert result.file_path == "testing.md"


@pytest.mark.asyncio
async def test_source_path_different_branch_prefers_closest(context_link_resolver):
    """Test resolution when source is in a different branch of the folder tree."""
    # From other/testing.md, [[testing]] should find other/testing.md (same folder)
    # Wait, other/testing.md IS the testing note in that folder, so this tests self-reference
    # Let's test from a hypothetical other/different.md
    result = await context_link_resolver.resolve_link("testing", source_path="other/different.md")
    assert result is not None
    # Should find other/testing.md since it's in the same folder
    assert result.file_path == "other/testing.md"


@pytest.mark.asyncio
async def test_source_path_ancestor_preference(context_link_resolver):
    """Test that closer ancestors are preferred over distant ones."""
    # From deep/nested/folder/note.md, [[note]] with multiple "note" titles
    # should prefer the closest ancestor match

    # First verify there are multiple "note" entities
    # deep/nested/folder/note.md, deep/note.md, note.md

    # From deep/nested/folder/some-file.md, [[note]] should prefer:
    # 1. deep/nested/folder/note.md (same folder) - but that's the note itself
    # Let's say we're linking from a different file in that folder
    result = await context_link_resolver.resolve_link(
        "note", source_path="deep/nested/folder/other-file.md"
    )
    assert result is not None
    # Should find deep/nested/folder/note.md (same folder)
    assert result.file_path == "deep/nested/folder/note.md"


@pytest.mark.asyncio
async def test_source_path_parent_folder_preference(context_link_resolver):
    """Test that parent folder is preferred when no same-folder match exists."""
    # From deep/nested/folder/x.md where there's no "common" in same folder,
    # but there's one in deep/nested/ - should prefer closer ancestor

    # For this test, let's check that from deep/nested/other/file.md,
    # [[note]] finds deep/note.md (ancestor) rather than note.md (root)
    result = await context_link_resolver.resolve_link(
        "note", source_path="deep/nested/other/file.md"
    )
    assert result is not None
    # No note.md in deep/nested/other/, so should find deep/note.md (closest ancestor)
    # Actually deep/nested/folder/note.md might be considered... let me think
    # deep/nested/other/file.md -> ancestors are deep/nested/, deep/, root
    # Siblings/cousins like deep/nested/folder/ are NOT ancestors
    # So should find deep/note.md
    assert result.file_path == "deep/note.md"


@pytest.mark.asyncio
async def test_source_path_no_context_falls_back_to_shortest_path(context_link_resolver):
    """Test that without source_path, resolution falls back to shortest path."""
    # Without source_path, should use standard resolution (permalink first, then title)
    result = await context_link_resolver.resolve_link("testing")
    assert result is not None
    # Should get the one with shortest path or matching permalink
    # "testing" matches permalink "testing" of root testing.md
    assert result.file_path == "testing.md"


@pytest.mark.asyncio
async def test_source_path_unique_title_ignores_context(context_link_resolver):
    """Test that unique titles resolve correctly regardless of source_path."""
    # "another-test" only exists in one place
    result = await context_link_resolver.resolve_link(
        "another-test",
        source_path="other/some-file.md",  # Different folder
    )
    assert result is not None
    assert result.file_path == "main/testing/another-test.md"


@pytest.mark.asyncio
async def test_source_path_with_permalink_conflict(context_link_resolver):
    """Test that same-folder title match beats permalink match from different folder."""
    # Root testing.md has permalink "testing"
    # main/testing/testing.md has title "testing"
    # From main/testing/another-test.md, [[testing]] should prefer the same-folder match
    # even though there's a permalink match at root

    result = await context_link_resolver.resolve_link(
        "testing", source_path="main/testing/another-test.md"
    )
    assert result is not None
    # Should prefer same-folder title match over root permalink match
    assert result.file_path == "main/testing/testing.md"


@pytest.mark.asyncio
async def test_find_closest_entity_same_folder(context_link_resolver, context_aware_entities):
    """Test _find_closest_entity helper with same folder match."""
    # Get entities with title "testing"
    testing_entities = [e for e in context_aware_entities if e.title == "testing"]
    assert len(testing_entities) == 3  # root, main/testing, other

    closest = context_link_resolver._find_closest_entity(
        testing_entities, "main/testing/another-test.md"
    )
    assert closest.file_path == "main/testing/testing.md"


@pytest.mark.asyncio
async def test_find_closest_entity_ancestor_preference(
    context_link_resolver, context_aware_entities
):
    """Test _find_closest_entity prefers closer ancestors."""
    # Get entities with title "note"
    note_entities = [e for e in context_aware_entities if e.title == "note"]
    assert len(note_entities) == 3  # deep/nested/folder, deep, root

    # From deep/nested/other/file.md, should prefer deep/note.md over note.md
    closest = context_link_resolver._find_closest_entity(note_entities, "deep/nested/other/file.md")
    assert closest.file_path == "deep/note.md"


@pytest.mark.asyncio
async def test_find_closest_entity_root_source(context_link_resolver, context_aware_entities):
    """Test _find_closest_entity when source is at root."""
    testing_entities = [e for e in context_aware_entities if e.title == "testing"]

    # From root level, should prefer root testing.md
    closest = context_link_resolver._find_closest_entity(testing_entities, "some-root-file.md")
    assert closest.file_path == "testing.md"


@pytest.mark.asyncio
async def test_nonexistent_link_with_source_path(context_link_resolver):
    """Test that non-existent links return None even with source_path."""
    result = await context_link_resolver.resolve_link(
        "does-not-exist", source_path="main/testing/another-test.md"
    )
    assert result is None


# ============================================================================
# Relative path resolution tests
# ============================================================================


@pytest_asyncio.fixture
async def relative_path_entities(entity_repository, session_maker):
    """Create entities for testing relative path resolution.

    Structure:
    ├── testing/
    │   ├── link-test.md               (source file for testing)
    │   └── nested/
    │       ├── deep-note.md           (target for relative path)
    │       └── under_score.md         (target for filename alias)
    ├── nested/
    │   └── deep-note.md               (different deep-note at root level)
    └── other/
        └── file.md
    """
    entities = []
    now = datetime.now(timezone.utc)
    project_id = entity_repository.project_id

    async with db.scoped_session(session_maker) as session:
        # testing/link-test.md (source file)
        e1 = await entity_repository.add(
            session,
            EntityModel(
                title="link-test",
                note_type="note",
                content_type="text/markdown",
                file_path="testing/link-test.md",
                permalink="testing/link-test",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e1)

        # testing/nested/deep-note.md (relative target)
        e2 = await entity_repository.add(
            session,
            EntityModel(
                title="deep-note",
                note_type="note",
                content_type="text/markdown",
                file_path="testing/nested/deep-note.md",
                permalink="testing/nested/deep-note",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e2)

        # nested/deep-note.md (absolute path target)
        e3 = await entity_repository.add(
            session,
            EntityModel(
                title="deep-note",
                note_type="note",
                content_type="text/markdown",
                file_path="nested/deep-note.md",
                permalink="nested/deep-note",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e3)

        # other/file.md
        e4 = await entity_repository.add(
            session,
            EntityModel(
                title="file",
                note_type="note",
                content_type="text/markdown",
                file_path="other/file.md",
                permalink="other/file",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e4)

        # testing/nested/under_score.md (relative filename-alias target)
        e5 = await entity_repository.add(
            session,
            EntityModel(
                title="Relative target with descriptive title",
                note_type="note",
                content_type="text/markdown",
                file_path="testing/nested/under_score.md",
                permalink="relative-descriptive-target",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e5)

        # elsewhere/permalink-owner.md owns the exact permalink "nested/shadow-target",
        # while testing/nested/shadow_target.md is only an alias spelling away from the
        # same link text. Exact identities must win over forgiving alias spellings.
        e6 = await entity_repository.add(
            session,
            EntityModel(
                title="Exact permalink owner",
                note_type="note",
                content_type="text/markdown",
                file_path="elsewhere/permalink-owner.md",
                permalink="nested/shadow-target",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e6)

        # testing/nested/shadow_target.md (relative filename-alias decoy for e6)
        e7 = await entity_repository.add(
            session,
            EntityModel(
                title="Relative alias decoy",
                note_type="note",
                content_type="text/markdown",
                file_path="testing/nested/shadow_target.md",
                permalink="relative-alias-decoy",
                created_at=now,
                updated_at=now,
                project_id=project_id,
            ),
        )
        entities.append(e7)

    return entities


@pytest_asyncio.fixture
async def relative_path_resolver(
    entity_repository, search_service, relative_path_entities, session_maker, app_config
):
    """Create LinkResolver instance with relative path test data."""
    return LinkResolver(entity_repository, search_service, session_maker, app_config)


@pytest.mark.asyncio
async def test_relative_path_resolution_from_subfolder(relative_path_resolver):
    """Test that [[nested/deep-note]] from testing/link-test.md resolves to testing/nested/deep-note.md."""
    # From testing/link-test.md, [[nested/deep-note]] should resolve to testing/nested/deep-note.md
    result = await relative_path_resolver.resolve_link(
        "nested/deep-note", source_path="testing/link-test.md"
    )
    assert result is not None
    assert result.file_path == "testing/nested/deep-note.md"


@pytest.mark.asyncio
async def test_relative_path_resolution_uses_unique_filename_alias(relative_path_resolver):
    """Relative filename links apply the same underscore/hyphen alias as root links."""
    result = await relative_path_resolver.resolve_link(
        "nested/under-score", source_path="testing/link-test.md", use_search=False
    )

    assert result is not None
    assert result.file_path == "testing/nested/under_score.md"


@pytest.mark.asyncio
async def test_literal_path_resolves_a_source_relative_alias(relative_path_resolver):
    """A literal link takes the unique nearby alias spelling, not only the exact path."""
    match = await relative_path_resolver.match_entity(
        "nested/Under-Score.md",
        source_path="testing/link-test.md",
        strict=True,
        literal_path=True,
        load_relations=False,
    )

    assert match is not None
    assert match.entity.file_path == "testing/nested/under_score.md"
    assert match.exact is True


@pytest.mark.asyncio
async def test_exact_permalink_wins_over_relative_filename_alias(relative_path_resolver):
    """A note owning the exact permalink beats a source-relative alias spelling."""
    result = await relative_path_resolver.resolve_link(
        "nested/shadow-target", source_path="testing/link-test.md", use_search=False
    )

    assert result is not None
    assert result.file_path == "elsewhere/permalink-owner.md"


@pytest.mark.asyncio
async def test_relative_path_falls_back_to_absolute(relative_path_resolver):
    """Test that if relative path doesn't exist, falls back to absolute resolution."""
    # From other/file.md, [[nested/deep-note]] should resolve to nested/deep-note.md (absolute)
    # because other/nested/deep-note.md doesn't exist
    result = await relative_path_resolver.resolve_link(
        "nested/deep-note", source_path="other/file.md"
    )
    assert result is not None
    assert result.file_path == "nested/deep-note.md"


@pytest.mark.asyncio
async def test_relative_path_without_source_uses_absolute(relative_path_resolver):
    """Test that without source_path, paths are resolved as absolute."""
    # Without source_path, [[nested/deep-note]] should resolve to nested/deep-note.md
    result = await relative_path_resolver.resolve_link("nested/deep-note")
    assert result is not None
    assert result.file_path == "nested/deep-note.md"


@pytest.mark.asyncio
async def test_relative_path_from_root_falls_through(relative_path_resolver):
    """Test that paths from root-level files don't try relative resolution."""
    # From root-file.md (no folder), [[nested/deep-note]] should resolve to nested/deep-note.md
    result = await relative_path_resolver.resolve_link(
        "nested/deep-note", source_path="root-file.md"
    )
    assert result is not None
    assert result.file_path == "nested/deep-note.md"


@pytest.mark.asyncio
async def test_simple_link_no_slash_skips_relative_resolution(relative_path_resolver):
    """Test that links without '/' don't trigger relative path resolution."""
    # [[deep-note]] should use context-aware title matching, not relative paths
    result = await relative_path_resolver.resolve_link(
        "deep-note", source_path="testing/link-test.md"
    )
    assert result is not None
    # Should find testing/nested/deep-note.md via title match with same-folder preference
    # Actually both have title "deep-note", so it should prefer the one closer to source
    # testing/nested/ is not the same folder as testing/, but it's closer than nested/
    # The context-aware resolution will pick the closest match
    assert result.file_path == "testing/nested/deep-note.md"


# ============================================================================
# External ID (UUID) resolution tests
# ============================================================================


@pytest.mark.asyncio
async def test_resolve_link_by_external_id(link_resolver, test_entities):
    """Test resolving a link using a valid external_id (UUID)."""
    entity = test_entities[0]
    result = await link_resolver.resolve_link(entity.external_id)
    assert result is not None
    assert result.id == entity.id
    assert result.external_id == entity.external_id


@pytest.mark.asyncio
async def test_resolve_link_by_external_id_uppercase(link_resolver, test_entities):
    """Test that uppercase UUID is canonicalized and resolves correctly."""
    entity = test_entities[0]
    upper_id = entity.external_id.upper()
    result = await link_resolver.resolve_link(upper_id)
    assert result is not None
    assert result.id == entity.id


@pytest.mark.asyncio
async def test_resolve_link_by_external_id_nonexistent(link_resolver):
    """Test that a valid UUID format that doesn't match any entity returns None."""
    fake_id = str(uuid.uuid4())
    result = await link_resolver.resolve_link(fake_id)
    assert result is None


@pytest.mark.asyncio
async def test_resolve_link_non_uuid_falls_through(link_resolver, test_entities, project_prefix):
    """Test that non-UUID strings skip UUID resolution and use normal lookup."""
    result = await link_resolver.resolve_link("Core Service")
    assert result is not None
    assert result.permalink == f"{project_prefix}/components/core-service"


# ============================================================================
# Heading fragments in link text (#135)
# ============================================================================


@pytest.mark.asyncio
async def test_resolve_link_resolves_the_note_a_heading_fragment_names(
    link_resolver, test_entities, project_prefix
):
    """`[[Note#Heading]]` resolves the note; the fragment is authored navigation."""
    auth_service = test_entities[2]
    for kwargs in ({"use_search": False}, {"strict": True}, {}):
        result = await link_resolver.resolve_link("Auth Service#Budget Discussion", **kwargs)
        assert result is not None, kwargs
        assert result.id == auth_service.id, kwargs
        assert result.permalink == f"{project_prefix}/components/auth-service", kwargs


@pytest.mark.asyncio
async def test_resolve_link_keeps_a_note_named_with_a_hash(
    entity_repository, session_maker, link_resolver
):
    """A note genuinely named with a '#' wins: the literal spelling is tried first."""
    now = datetime.now(timezone.utc)
    project_id = entity_repository.project_id
    assert project_id is not None
    hash_note = EntityModel(
        title="C# Notes",
        note_type="note",
        content_type="text/markdown",
        file_path="C# Notes.md",
        permalink="c-notes",
        created_at=now,
        updated_at=now,
        project_id=project_id,
    )
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(session, hash_note)

    result = await link_resolver.resolve_link("C# Notes")

    assert result is not None and result.id == hash_note.id


@pytest.mark.asyncio
async def test_resolve_link_leaves_a_block_anchor_and_a_plain_link_alone(
    link_resolver, test_entities
):
    """A block anchor is not split, and a target without a fragment is unchanged."""
    # Without a fragment the whole spelling is one target, so it stays unresolved
    # rather than becoming the note before the '^'.
    assert await link_resolver.resolve_link("Auth Service#^budget-total", use_search=False) is None

    plain = await link_resolver.resolve_link("Auth Service")
    assert plain is not None and plain.id == test_entities[2].id


@pytest.mark.asyncio
async def test_a_slug_of_the_fragment_does_not_steal_another_note(
    entity_repository, session_maker, link_resolver, project_prefix
):
    """`Plan#Budget` is `Plan`: its slug is unrelated `Plan Budget`'s permalink (#135)."""
    now = datetime.now(timezone.utc)
    project_id = entity_repository.project_id
    assert project_id is not None
    plan = EntityModel(
        title="Plan",
        note_type="note",
        content_type="text/markdown",
        file_path="Plan.md",
        permalink=f"{project_prefix}/plan",
        created_at=now,
        updated_at=now,
        project_id=project_id,
    )
    plan_budget = EntityModel(
        title="Plan Budget",
        note_type="note",
        content_type="text/markdown",
        file_path="Plan Budget.md",
        permalink=f"{project_prefix}/plan-budget",
        created_at=now,
        updated_at=now,
        project_id=project_id,
    )
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(session, plan)
        await entity_repository.add(session, plan_budget)

    for kwargs in ({"use_search": False}, {"strict": True}, {}):
        result = await link_resolver.resolve_link("Plan#Budget", **kwargs)
        assert result is not None, kwargs
        assert result.id == plan.id, kwargs
    # The same spelling from a known source note takes the source-relative branch
    # first, whose permalink gather step carries the same guard.
    nearby = await link_resolver.resolve_link(
        "Plan#Budget", source_path="notes/Source.md", use_search=False
    )
    assert nearby is not None and nearby.id == plan.id


# ============================================================================
# Fuzzy search best-match selection tests (#640)
# ============================================================================


@pytest.mark.asyncio
async def test_fuzzy_search_selects_first_result(link_resolver, project_prefix):
    """Test that fuzzy search uses results[0] (best-ranked by the DB) regardless of score sign.

    Both SQLite (BM25, negative scores, ASC) and Postgres (ts_rank, positive scores, DESC)
    return the best match first. Using results[0] is backend-agnostic and correct.
    """
    result = await link_resolver.resolve_link("Auth Serv")
    assert result is not None
    # The best match for "Auth Serv" should be Auth Service
    assert result.permalink == f"{project_prefix}/components/auth-service"


# ============================================================================
# Own-project prefixed titles (#1626)
# ============================================================================


@pytest.mark.asyncio
async def test_own_project_prefixed_title_resolves_exactly(link_resolver, project_prefix):
    """A routed memory:// URL arrives as `<project>/<Title>`; the title must match exactly."""
    for kwargs in ({"use_search": False}, {"strict": True}, {}):
        result = await link_resolver.resolve_link(f"{project_prefix}/Service Config", **kwargs)
        assert result is not None, kwargs
        assert result.permalink == f"{project_prefix}/config/service-config"


@pytest.mark.asyncio
async def test_own_project_prefixed_miss_is_a_miss_without_search(link_resolver, project_prefix):
    missing = f"{project_prefix}/zzq-nothing"
    assert await link_resolver.resolve_link(missing, use_search=False) is None
    assert await link_resolver.resolve_link(missing, strict=True) is None


@pytest.mark.asyncio
async def test_non_markdown_path_beats_same_stem_markdown_permalink(
    entity_repository, session_maker, link_resolver, project_prefix
):
    """`components/core-service.txt` must not resolve to the Core Service note (#1629)."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        await entity_repository.add(
            session,
            EntityModel(
                title="core-service.txt",
                note_type="file",
                content_type="text/plain",
                file_path="components/core-service.txt",
                # Resource entities are indexed without a permalink.
                permalink=None,
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )

    for identifier in (
        "components/core-service.txt",
        f"{project_prefix}/components/core-service.txt",
        # Routing accepts any spelling of the project prefix that normalizes to it.
        f"{project_prefix.upper()}/components/core-service.txt",
    ):
        for kwargs in ({}, {"strict": True}):
            result = await link_resolver.resolve_link(identifier, **kwargs)
            assert result is not None, (identifier, kwargs)
            assert result.file_path == "components/core-service.txt"
        # Entity reads (the API resolve path) accept the same routed identifiers.
        entity = await link_resolver.resolve_entity(identifier, strict=True)
        assert entity is not None, identifier
        assert entity.file_path == "components/core-service.txt"

    markdown = await link_resolver.resolve_link("components/core-service")
    assert markdown is not None
    assert markdown.permalink == f"{project_prefix}/components/core-service"


@pytest.mark.asyncio
async def test_workspace_qualified_title_resolves_exactly(link_resolver, project_prefix):
    """Workspace routes qualify as `<workspace>/<project>/<Title>` (#1626 review)."""
    from basic_memory.workspace_context import workspace_permalink_context

    with workspace_permalink_context("team-paul", "organization"):
        result = await link_resolver.resolve_link(
            f"team-paul/{project_prefix}/Service Config", use_search=False
        )
    assert result is not None
    assert result.title == "Service Config"
    # No project, or a bare prefix with nothing below it, leaves only the text as written.
    assert note_path_readings("anything/at-all", project_permalink=None) == ("anything/at-all",)
    assert note_path_readings(f"{project_prefix}/", project_permalink=project_prefix) == (
        f"{project_prefix}/",
    )


async def _add_note(entity_repository, session_maker, file_path: str, permalink: str):
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        return await entity_repository.add(
            session,
            EntityModel(
                title=file_path.rsplit("/", 1)[-1].removesuffix(".md"),
                note_type="note",
                content_type="text/markdown",
                file_path=file_path,
                permalink=permalink,
                created_at=now,
                updated_at=now,
                project_id=entity_repository.project_id,
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("include_project", [True, False])
@pytest.mark.parametrize("workspace_slug", [None, "team-paul"])
async def test_dotted_note_name_resolves_by_exact_path_not_to_its_sibling(
    entity_repository,
    search_service,
    session_maker,
    app_config,
    test_project,
    include_project,
    workspace_slug,
):
    """`entities/X.ai.md` must reach itself, not its sibling `entities/X.md`.

    `.ai` is an extension `mimetypes` knows. Slugging the path twice dropped it, so the
    qualified candidate was `entities/x`, the sibling's permalink, and a read, edit, move
    or delete by path acted on the wrong note.
    """
    from basic_memory.workspace_context import workspace_permalink_context
    from basic_memory.utils import build_file_path_permalink

    config = app_config.model_copy(update={"permalinks_include_project": include_project})
    resolver = LinkResolver(entity_repository, search_service, session_maker, config)
    scope = workspace_permalink_context(workspace_slug, "organization" if workspace_slug else None)

    def permalink(path: str) -> str:
        return build_file_path_permalink(
            test_project.permalink,
            path,
            include_project=include_project,
            workspace_permalink=workspace_slug,
        )

    plain = await _add_note(
        entity_repository, session_maker, "entities/X.md", permalink("entities/X.md")
    )
    dotted = await _add_note(
        entity_repository, session_maker, "entities/X.ai.md", permalink("entities/X.ai.md")
    )
    assert dotted.permalink.endswith("entities/x.ai")

    with scope:
        for note in (plain, dotted):
            for strict in (True, False):
                entity = await resolver.resolve_entity(note.file_path, strict=strict)
                assert entity is not None, (note.file_path, strict)
                assert entity.id == note.id, (note.file_path, strict, entity.file_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("base_owner", ["notes/Foo Bar.md", "notes/foo-bar.md"])
async def test_files_whose_names_slug_alike_resolve_by_exact_path(
    entity_repository, session_maker, link_resolver, test_project, base_owner
):
    """`notes/Foo Bar.md` and `notes/foo-bar.md` share a slug; each path reaches its own file.

    Whichever was indexed first owns the base permalink and the other gets `-1`. The slug
    of the other file's path is then the first one's permalink, which used to win.
    """
    paths = ["notes/Foo Bar.md", "notes/foo-bar.md"]
    other = next(path for path in paths if path != base_owner)
    notes = {
        base_owner: await _add_note(
            entity_repository, session_maker, base_owner, f"{test_project.permalink}/notes/foo-bar"
        ),
        other: await _add_note(
            entity_repository, session_maker, other, f"{test_project.permalink}/notes/foo-bar-1"
        ),
    }

    for path, note in notes.items():
        for strict in (True, False):
            entity = await link_resolver.resolve_entity(path, strict=strict)
            assert entity is not None, (path, strict)
            assert entity.id == note.id, (path, strict, entity.file_path)
            linked = await link_resolver.resolve_link(path, strict=strict)
            assert linked is not None and linked.id == note.id, (path, strict)


@pytest.mark.asyncio
async def test_declared_permalink_still_beats_a_file_whose_name_slugs_to_it(
    entity_repository, session_maker, link_resolver, test_project
):
    """A frontmatter permalink is a claim on the identifier, unlike a slug collision (#2024 review)."""
    file_note = await _add_note(
        entity_repository, session_maker, "notes/Foo Bar.md", f"{test_project.permalink}/notes/x"
    )
    owner = await _add_note(
        entity_repository, session_maker, "owner.md", f"{test_project.permalink}/notes/foo-bar"
    )

    for strict in (True, False):
        entity = await link_resolver.resolve_entity("notes/Foo Bar.md", strict=strict)
        assert entity is not None and entity.id == owner.id, strict
    assert file_note.permalink != owner.permalink
