"""Regression corpus for Russian inflections in SQLite text search (#2364).

Plain text search prepares each query word as an FTS5 prefix term. A prefix can
only match indexed words that start with the whole query, so an inflected query
such as «машинами» cannot match the shorter indexed form «машина». The desired
behavior below is marked ``xfail(strict=True)`` until opt-in Russian stemming
(or an equivalent index/query change) lands; a fix will turn these into XPASS
failures and force the markers to be removed.

The «день» / «дня» stem alternation is documented separately as a known miss:
stemming alone does not unify those forms, so it is not part of the strict
expected behavior above.
"""

from datetime import datetime, timezone

import pytest

from basic_memory import db
from basic_memory.models import Entity
from basic_memory.models.project import Project
from basic_memory.repository.search_repository import SearchIndexRow
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.schemas.search import SearchItemType

# The six-note corpus discussed on #2364. Titles and permalinks stay neutral so
# only the Russian body text can produce a match.
RUSSIAN_CORPUS: dict[str, str] = {
    "car": "В архиве сохранена машина.",
    "architecture": "Архитектура системы описана в README.",
    "tree": "Ёлка стоит в углу.",
    "cat": "Кот спит на диване.",
    "time": "Который час?",
    "release": "Через два дня релиз.",
}


async def _index_russian_corpus(
    search_repository: SQLiteSearchRepository,
    session_maker,
    test_project: Project,
) -> None:
    """Index the corpus through the real SQLite search repository."""
    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        entities: dict[str, Entity] = {}
        for slug in RUSSIAN_CORPUS:
            entity = Entity(
                project_id=test_project.id,
                title=f"Note {slug}",
                note_type="test",
                permalink=f"test/{slug}",
                file_path=f"test/{slug}.md",
                content_type="text/markdown",
                created_at=now,
                updated_at=now,
            )
            session.add(entity)
            entities[slug] = entity
        await session.flush()
        entity_ids = {slug: entity.id for slug, entity in entities.items()}

    for slug, text in RUSSIAN_CORPUS.items():
        await search_repository.index_item(
            SearchIndexRow(
                id=entity_ids[slug],
                type=SearchItemType.ENTITY.value,
                title=f"Note {slug}",
                content_stems=text,
                content_snippet=text,
                permalink=f"test/{slug}",
                file_path=f"test/{slug}.md",
                entity_id=entity_ids[slug],
                metadata={"note_type": "test"},
                created_at=now,
                updated_at=now,
                project_id=search_repository.project_id,
            )
        )


async def _search_slugs(search_repository: SQLiteSearchRepository, query: str) -> set[str]:
    """Return the corpus slugs a plain text query finds."""
    results = await search_repository.search(search_text=query)
    return {
        result.permalink.removeprefix("test/") for result in results if result.permalink is not None
    }


@pytest.mark.asyncio
async def test_russian_exact_and_prefix_queries_still_match(
    search_repository, session_maker, test_project: Project
) -> None:
    """Baseline: surface forms and true prefixes already work today."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Russian inflection corpus targets the SQLite FTS path (#2364)")

    await _index_russian_corpus(search_repository, session_maker, test_project)

    # «архив» is a true prefix of «архиве» and must not pull in «Архитектура».
    assert await _search_slugs(search_repository, "архив") == {"car"}
    assert await _search_slugs(search_repository, "машина") == {"car"}
    # Prefix matching also over-matches here: «кот*» finds «Который» too. That
    # is why the «кота» case below asserts the exact result set, not just a hit.
    assert await _search_slugs(search_repository, "кот") == {"cat", "time"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "expected"),
    [
        # The original #2364 report: instrumental plural vs nominative singular.
        ("машинами", {"car"}),
        # Nominative plural vs prepositional singular in the same note.
        ("архивы", {"car"}),
        # Short participle form vs the longer indexed «сохранена».
        ("сохранены", {"car"}),
        # ё/е folding: the query is typed with е, the note stores Ё.
        ("елки", {"tree"}),
        # Negative control: genitive «кота» must find «Кот» without also
        # matching the unrelated «Который» through a short shared stem.
        ("кота", {"cat"}),
    ],
)
@pytest.mark.xfail(
    strict=True,
    reason="#2364: SQLite FTS prefix matching misses Russian inflections",
)
async def test_russian_inflected_queries_match_indexed_forms(
    search_repository,
    session_maker,
    test_project: Project,
    query: str,
    expected: set[str],
) -> None:
    """Desired behavior once Russian stemming is available for text search."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Russian inflection corpus targets the SQLite FTS path (#2364)")

    await _index_russian_corpus(search_repository, session_maker, test_project)

    assert await _search_slugs(search_repository, query) == expected


@pytest.mark.asyncio
@pytest.mark.xfail(
    strict=False,
    reason="#2364 known miss: день/дня is a stem alternation stemming cannot unify",
)
async def test_russian_stem_alternation_known_miss(
    search_repository, session_maker, test_project: Project
) -> None:
    """«день» vs indexed «дня» needs lemmatization, not just stemming."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("Russian inflection corpus targets the SQLite FTS path (#2364)")

    await _index_russian_corpus(search_repository, session_maker, test_project)

    assert await _search_slugs(search_repository, "день") == {"release"}
