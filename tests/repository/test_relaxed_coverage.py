"""The relaxed retry reports how much of the query each row matched, on both backends."""

from datetime import datetime, timezone

import pytest

from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_query import PreparedSearchQuery
from basic_memory.schemas.search import SearchRetrievalMode


def note(search_repository, row_id: int, content: str, title: str | None = None) -> SearchIndexRow:
    now = datetime.now(timezone.utc)
    return SearchIndexRow(
        project_id=search_repository.project_id,
        id=row_id,
        type="entity",
        entity_id=row_id,
        file_path=f"notes/{row_id}.md",
        title=title or f"Note {row_id}",
        content_stems=content,
        content_snippet=content,
        permalink=f"notes/{row_id}",
        created_at=now,
        updated_at=now,
    )


async def index_note(
    search_repository, row_id: int, content: str, *, title: str | None = None
) -> None:
    await search_repository.index_item(note(search_repository, row_id, content, title))


async def rank_by_coverage(search_repository, search_text: str) -> list[SearchIndexRow]:
    query = PreparedSearchQuery(search_text=search_text)
    reader = await search_repository._reader_for(query)
    return await reader.fts.search(
        reader.scope, query, limit=10, offset=0, allow_relaxed=True, rank_relaxed_by_coverage=True
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "coverage_by_content"),
    [
        pytest.param(
            "laptop backup restore garden",
            {"laptop backup restore": 0.75, "garden": 0.25},
            id="latin",
        ),
        # Repeating one word is still one word of the query.
        pytest.param(
            "laptop backup restore",
            {"laptop laptop laptop": 1 / 3, "backup and restore": 2 / 3},
            id="repeated-word",
        ),
        # Pasted text can hide a soft hyphen in a word. The retry looks for the word with
        # and without it, and both spellings are still one word of the query.
        pytest.param(
            "foo\u00adbar backup restore",
            {"foobar backup": 2 / 3, "foo\u00adbar": 1 / 3},
            id="soft-hyphen",
        ),
        # Script text counts by character pairs: 適者, 生存, 不存, 存在.
        pytest.param("適者 生存 不存在", {"適者 生存": 0.5, "生存": 0.25}, id="chinese"),
        # 哈哈 appears twice in the first word and still counts once.
        pytest.param("哈哈哈 生存 不存在", {"哈哈哈": 0.25}, id="repeated-pair"),
        pytest.param("さくら まつり とうきょう", {"さくら まつり": 0.5}, id="japanese"),
        # The question is one token of 8 characters, so 用 ("use") is 1 of 8 pieces.
        pytest.param(
            "用 TX500 拍溪流要怎麼設定？",
            {"TX500 拍溪流要怎麼設定": 7 / 8, "用 TX500 拍鳥": 1 / 8},
            id="chinese-question",
        ),
        pytest.param("검색 품질 개선", {"검색 품질": 2 / 3, "개선": 1 / 3}, id="korean"),
        # The Latin word stays required, so only the script tokens were relaxed.
        pytest.param("OpenAI 適者 生存", {"OpenAI 適者": 0.5}, id="mixed-required-word"),
        # Both channels relaxed: three Latin words and two script tokens.
        pytest.param(
            "laptop backup restore 適者 生存",
            {"laptop backup 適者": 0.6, "restore 生存": 0.4},
            id="mixed-relaxed-words",
        ),
        pytest.param("o'brien laptop garden", {"o'brien laptop": 2 / 3}, id="apostrophe"),
    ],
)
async def test_relaxed_rows_carry_the_share_of_the_query_they_matched(
    search_repository, query: str, coverage_by_content: dict[str, float]
) -> None:
    for row_id, content in enumerate(coverage_by_content, start=1):
        await index_note(search_repository, row_id, content)

    rows = await rank_by_coverage(search_repository, query)

    assert {row.content_snippet: row.relaxed_coverage for row in rows} == pytest.approx(
        coverage_by_content
    )


@pytest.mark.asyncio
async def test_a_word_found_only_in_the_title_counts(search_repository) -> None:
    await index_note(search_repository, 1, "restore", title="Laptop backup")

    rows = await rank_by_coverage(search_repository, "laptop backup restore garden")

    assert [row.relaxed_coverage for row in rows] == [pytest.approx(0.75)]


@pytest.mark.asyncio
async def test_script_text_counts_across_the_parts_of_a_long_note(search_repository) -> None:
    """Postgres indexes a long note in parts of 8,000 characters."""
    await index_note(search_repository, 1, f"適者 {'filler ' * 2_000} 不存在")

    rows = await rank_by_coverage(search_repository, "適者 生存 不存在")

    assert [row.relaxed_coverage for row in rows] == [pytest.approx(0.75)]


@pytest.mark.asyncio
async def test_strict_match_keeps_full_coverage(search_repository) -> None:
    await index_note(search_repository, 1, "laptop backup restore")
    await index_note(search_repository, 2, "laptop only")

    rows = await rank_by_coverage(search_repository, "laptop backup restore")

    assert [(row.id, row.relaxed_coverage) for row in rows] == [(1, 1.0)]


@pytest.mark.asyncio
async def test_pasted_text_longer_than_an_sql_expression_can_nest(search_repository) -> None:
    """SQLite rejects expressions nested over 1,000 levels, so words are bound as one list."""
    words = ["laptop", *(f"missing{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(676))]
    query = " ".join([*words, *(f"{word}x" for word in words)])
    await index_note(search_repository, 1, "laptop")

    rows = await rank_by_coverage(search_repository, query)

    assert [row.relaxed_coverage for row in rows] == [pytest.approx(1 / (2 * len(words)))]


class BackupEmbeddingProvider:
    """Puts the question at cosine similarity 0.6 from the backup note and 0 from any other."""

    model_name = "stub"
    dimensions = 4

    async def embed_query(self, text: str) -> list[float]:
        return [0.6, 0.0, 0.8, 0.0]

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [
            [1.0, 0.0, 0.0, 0.0] if "backups" in text else [0.0, 1.0, 0.0, 0.0] for text in texts
        ]

    def runtime_log_attrs(self) -> dict[str, object]:
        return {}


@pytest.mark.asyncio
async def test_hybrid_ranks_the_answer_above_a_note_sharing_one_word(
    search_repository, session_maker, app_config
) -> None:
    """The real index, vectors, and fusion agree that one shared word is weak evidence."""
    repository = type(search_repository)(
        session_maker,
        project_id=search_repository.project_id,
        app_config=app_config,
        embedding_provider=BackupEmbeddingProvider(),
    )
    await repository.init_search_index()
    await index_note(repository, 1, "Weekly backups go to an external drive.")
    await index_note(repository, 2, "The laptop bag is in the hall.")
    for entity_id in (1, 2):
        await repository.sync_entity_vectors(entity_id)

    rows = await repository.search(
        "How do I keep my photos safe if the laptop breaks",
        retrieval_mode=SearchRetrievalMode.HYBRID,
    )

    assert [row.id for row in rows] == [1, 2]


@pytest.mark.asyncio
async def test_hybrid_pages_of_partial_matches_neither_repeat_nor_skip_notes(
    search_repository, session_maker, app_config
) -> None:
    """A page reads 100 candidates, and 120 notes outscore the ones matching more words."""
    repository = type(search_repository)(
        session_maker,
        project_id=search_repository.project_id,
        app_config=app_config,
        embedding_provider=BackupEmbeddingProvider(),
    )
    await repository.init_search_index()
    filler = " ".join(f"filler{i}" for i in range(40))
    contents = {
        **{i: "laptop breaks " * 10 for i in range(1, 121)},
        **{i: f"laptop breaks photos {filler}" for i in range(200, 206)},
        **{i: "garden" for i in range(300, 600)},
    }
    await repository.bulk_index_items(
        [note(repository, row_id, content) for row_id, content in contents.items()]
    )

    async def page(offset: int, limit: int) -> list[int]:
        rows = await repository.search(
            "laptop breaks photos missing",
            retrieval_mode=SearchRetrievalMode.HYBRID,
            limit=limit,
            offset=offset,
        )
        return [row.id for row in rows]

    whole = await page(0, 40)
    assert whole[:6] == list(range(200, 206))
    assert [row_id for offset in range(0, 40, 10) for row_id in await page(offset, 10)] == whole
