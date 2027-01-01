"""Portable script n-gram analysis and full-text search regressions."""

from datetime import datetime, timezone

import pytest

from basic_memory import db
from basic_memory.models import Entity
from basic_memory.repository.script_ngrams import (
    ScriptExpressionOperator,
    WordOperand,
    analyze_script_query,
    build_script_ngrams,
    contains_non_latin_text,
    parse_script_expression,
    script_ngram_inputs,
    script_query_token_groups,
    script_run_grams,
    script_runs,
)
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("适者生存", (("适", "者", "生", "存"),)),
        ("適者生存", (("適", "者", "生", "存"),)),
        ("サバイバル", (("サ", "バ", "イ", "バ", "ル"),)),
        ("생존 경쟁", (("생", "존"), ("경", "쟁"))),
        ("ภาษาไทย", (("ภ", "า", "ษ", "า", "ไ", "ท", "ย"),)),
        ("時々", (("時", "々"),)),
        ("\U0001aff0\U0001aff3\U0001affd", (("\U0001aff0", "\U0001aff3", "\U0001affd"),)),
        ("ＡＢＣ", ()),
    ],
)
def test_script_runs_cover_cjk_scripts_and_normalize_width(
    text: str,
    expected: tuple[tuple[str, ...], ...],
) -> None:
    assert script_runs(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("привет мир", True),
        ("适者生存", True),
        ("مرحبا بالعالم", True),
        ("sourdough recipe", False),
        ("café résumé", False),
        ("hello мир", True),
    ],
)
def test_contains_non_latin_text_matches_only_non_latin_scripts(
    text: str,
    expected: bool,
) -> None:
    assert contains_non_latin_text(text) is expected


def test_script_run_grams_preserve_order_and_single_character_queries() -> None:
    assert script_run_grams(("适", "者", "生", "存")) == ("适者", "者生", "生存")
    assert script_run_grams(("猫",)) == ("猫",)


def test_script_runs_attach_combining_marks_to_the_previous_unit() -> None:
    text = "漢\N{VARIATION SELECTOR-1}"

    assert script_runs(text) == ((text,),)
    assert analyze_script_query(text).word_text is None


@pytest.mark.parametrize("join_control", ["\u200c", "\u200d"])
def test_script_runs_keep_join_controls_inside_ordered_runs(join_control: str) -> None:
    text = f"ក{join_control}ខ"

    assert script_runs(text) == (("ក", "ខ"),)
    assert analyze_script_query(text).gram_phrases == (("កខ",),)


def test_build_script_ngrams_keeps_runs_from_matching_across_boundaries() -> None:
    assert build_script_ngrams("适者", "生存") == ("适 者 适者 bm_script_boundary 生 存 生存")


def test_analyze_script_query_separates_word_and_ordered_script_terms() -> None:
    query = analyze_script_query("OpenAI 适者生存，サバイバル")

    assert query.word_text == "OpenAI"
    assert query.gram_phrases == (
        ("适者", "者生", "生存"),
        ("サバ", "バイ", "イバ", "バル"),
    )


def test_analyze_script_query_preserves_adjoining_word_and_script_token() -> None:
    query = analyze_script_query("foo適者bar")

    assert query.word_text == "foo適者bar"
    assert query.gram_phrases == (("適者",),)


def test_analyze_script_query_preserves_punctuation_separated_mixed_token() -> None:
    query = analyze_script_query("foo-適者-bar")

    assert query.word_text == "foo-適者-bar"
    assert query.gram_phrases == (("適者",),)


def test_analyze_script_query_keeps_mixed_token_on_word_channel() -> None:
    query = analyze_script_query("foo適者")

    assert query.word_text == "foo適者"
    assert query.gram_phrases == (("適者",),)


def test_analyze_script_query_preserves_compatibility_text_in_mixed_token() -> None:
    query = analyze_script_query("ＡＢＣ適者")

    assert query.word_text == "ＡＢＣ適者"
    assert query.gram_phrases == (("適者",),)


def test_analyze_script_query_retains_trailing_word_in_word_channel() -> None:
    query = analyze_script_query("適者OpenAI")

    assert query.word_text == "適者OpenAI"
    assert query.gram_phrases == (("適者",),)


def test_analyze_script_query_parses_a_mixed_word_and_script_expression() -> None:
    query = analyze_script_query("OpenAI OR 适者生存")

    assert query.word_text is None
    assert query.gram_phrases == (("适者", "者生", "生存"),)
    assert query.expression == (
        WordOperand(text="OpenAI"),
        ScriptExpressionOperator.OR,
        ("适者", "者生", "生存"),
    )


def test_analyze_script_query_keeps_a_word_only_expression_on_the_word_path() -> None:
    query = analyze_script_query("OpenAI OR Claude")

    assert query.word_text == "OpenAI OR Claude"
    assert query.gram_phrases == ()
    assert query.expression is None


def test_analyze_script_query_keeps_a_quoted_word_operand_on_the_word_path() -> None:
    query = analyze_script_query('"OpenAI" OR 適者')

    assert query.word_text == '"OpenAI" OR 適者'
    assert query.gram_phrases == ()
    assert query.expression is None


@pytest.mark.parametrize("text", ["NOT 生存", "生存 OR"])
def test_analyze_script_query_preserves_boundary_boolean_operators(text: str) -> None:
    query = analyze_script_query(text)

    assert query.word_text == text
    assert query.gram_phrases == ()


def test_analyze_script_query_treats_lowercase_boolean_words_as_natural_language() -> None:
    query = analyze_script_query("OpenAI and 适者生存")

    assert query.word_text == "OpenAI and"
    assert query.gram_phrases == (("适者", "者生", "生存"),)


def test_analyze_script_query_preserves_quoted_mixed_script_semantics() -> None:
    query = analyze_script_query('"OpenAI 适者生存"')

    assert query.word_text == '"OpenAI 适者生存"'
    assert query.gram_phrases == ()


def test_analyze_script_query_preserves_compatibility_characters_in_word_text() -> None:
    query = analyze_script_query("ＡＢＣ ﬁnance 适者生存")

    assert query.word_text == "ＡＢＣ ﬁnance"
    assert query.gram_phrases == (("适者", "者生", "生存"),)


def test_analyze_script_query_treats_compatibility_boolean_text_as_natural_language() -> None:
    query = analyze_script_query("适者 ＡＮＤ 生存")

    assert query.word_text == "ＡＮＤ"
    assert query.gram_phrases == (("适者",), ("生存",))


@pytest.mark.parametrize("separator", ["\t", "\n"])
def test_analyze_script_query_matches_backend_boolean_whitespace(separator: str) -> None:
    query = analyze_script_query(f"适者{separator}AND{separator}生存")

    assert query.word_text == "and"
    assert query.gram_phrases == (("适者",), ("生存",))


@pytest.mark.parametrize("text", ["!!!", "😀"])
def test_analyze_script_query_preserves_punctuation_only_text(text: str) -> None:
    query = analyze_script_query(text)

    assert query.word_text == text
    assert query.gram_phrases == ()


def test_parse_script_expression_accepts_a_quoted_run_as_one_operand() -> None:
    assert parse_script_expression('"適者生存"') == (("適者", "者生", "生存"),)


def test_parse_script_expression_keeps_grouping_in_source_order() -> None:
    assert parse_script_expression("(適者 OR 天擇) AND 生存") == (
        ScriptExpressionOperator.LPAREN,
        ("適者",),
        ScriptExpressionOperator.OR,
        ("天擇",),
        ScriptExpressionOperator.RPAREN,
        ScriptExpressionOperator.AND,
        ("生存",),
    )


def test_parse_script_expression_spells_and_not_as_binary_not() -> None:
    # FTS5 has no "AND NOT": its binary NOT already means "left operand, not right".
    assert parse_script_expression("適者 AND NOT 天擇") == (
        ("適者",),
        ScriptExpressionOperator.NOT,
        ("天擇",),
    )


@pytest.mark.parametrize(
    "text",
    [
        "",
        "NOT 適者",
        "適者 OR",
        "適者 天擇",
        "(適者 OR 天擇",
        "適者 OR 天擇)",
        "(適者) 天擇",
        "適者 (天擇)",
        "() OR 適者",
        '"適者 生存"',
        '"適者，生存"',
        '"適者',
        '"" OR 適者',
        "適者* OR 天擇",
        "foo適者 OR 天擇",
        "適者 OR 天擇\u200c",
    ],
)
def test_parse_script_expression_rejects_ambiguous_input(text: str) -> None:
    assert parse_script_expression(text) is None


def test_analyze_script_query_parses_an_all_script_boolean_expression() -> None:
    query = analyze_script_query("適者 OR 天擇")

    assert query.word_text is None
    assert query.gram_phrases == (("適者",), ("天擇",))
    assert query.expression == (
        ("適者",),
        ScriptExpressionOperator.OR,
        ("天擇",),
    )


def test_analyze_script_query_keeps_one_phrase_per_expression_operand() -> None:
    query = analyze_script_query("適者 OR 適者")

    assert query.gram_phrases == (("適者",),)
    assert query.expression == (("適者",), ScriptExpressionOperator.OR, ("適者",))


@pytest.mark.parametrize("text", ["適者 OR 天擇*", "NOT 適者"])
def test_analyze_script_query_keeps_unsupported_expressions_on_the_word_path(
    text: str,
) -> None:
    query = analyze_script_query(text)

    assert query.word_text == text
    assert query.gram_phrases == ()
    assert query.expression is None


def test_script_query_token_groups_leave_parsed_expressions_alone() -> None:
    assert script_query_token_groups("適者 OR 天擇") == ()
    assert script_query_token_groups("適者 天擇") == ((("適者",),), (("天擇",),))


@pytest.mark.asyncio
async def test_compatibility_boolean_text_uses_script_substring_search(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1307,
        type="entity",
        file_path="notes/compatibility-boolean.md",
        title="Compatibility Boolean",
        content_stems="不适者 ＡＮＤ 生存者",
        content_snippet="不适者 ＡＮＤ 生存者",
        permalink="notes/compatibility-boolean",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("适者 ＡＮＤ 生存")

    assert [result.id for result in results] == [1307]


@pytest.mark.asyncio
async def test_non_space_boolean_text_uses_script_substring_search(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1308,
        type="entity",
        file_path="notes/non-space-boolean.md",
        title="Non-space Boolean",
        content_stems="不适者\tAND\t生存者",
        content_snippet="不适者\tAND\t生存者",
        permalink="notes/non-space-boolean",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("适者\tAND\t生存")

    assert [result.id for result in results] == [1308]


@pytest.mark.asyncio
@pytest.mark.parametrize("query", ["!!!", "😀"])
async def test_punctuation_only_search_does_not_return_every_row(
    search_repository,
    query: str,
) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1310,
        type="entity",
        file_path="notes/punctuation-decoy.md",
        title="Punctuation decoy",
        content_stems="ordinary searchable words",
        content_snippet="ordinary searchable words",
        permalink="notes/punctuation-decoy",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    assert await search_repository.search(query) == []


@pytest.mark.asyncio
async def test_sqlite_script_search_combines_metadata_and_title_filters(
    search_repository,
    session_maker,
) -> None:
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite-specific FTS5 rowid regression")

    now = datetime.now(timezone.utc)
    async with db.scoped_session(session_maker) as session:
        entity = Entity(
            project_id=search_repository.project_id,
            title="Evolution match",
            note_type="note",
            permalink="notes/evolution-filtered",
            file_path="notes/evolution-filtered.md",
            content_type="text/markdown",
            entity_metadata={"region": "asia"},
            created_at=now,
            updated_at=now,
        )
        session.add(entity)
        await session.flush()
        entity_id = entity.id

    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=entity_id,
        type="entity",
        entity_id=entity_id,
        file_path="notes/evolution-filtered.md",
        title="Evolution match",
        content_stems="不适者生存者",
        content_snippet="不适者生存者",
        permalink="notes/evolution-filtered",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search(
        "适者",
        title="Evolution match",
        metadata_filters={"region": "asia"},
    )

    assert [result.id for result in results] == [entity_id]


@pytest.mark.asyncio
async def test_search_matches_cjk_substring_without_matching_reordered_characters(
    search_repository,
) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1294,
        type="entity",
        file_path="notes/evolution.md",
        title="進化について",
        content_stems="OpenAI and 即适者生存的讨论与黑猫，時々更新",
        content_snippet="OpenAI and 即适者生存的讨论与黑猫，時々更新",
        permalink="notes/evolution",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    assert [result.id for result in await search_repository.search("适者生存")] == [1294]
    assert [result.id for result in await search_repository.search("OpenAI 适者生存")] == [1294]
    assert [result.id for result in await search_repository.search("OpenAI and 适者生存")] == [1294]
    assert [result.id for result in await search_repository.search("猫")] == [1294]
    assert [result.id for result in await search_repository.search("時々")] == [1294]
    assert await search_repository.search("适生者存") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("join_control", ["\u200c", "\u200d"])
async def test_search_preserves_order_across_join_controls(
    search_repository,
    join_control: str,
) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1317,
            type="entity",
            file_path="notes/join-control-match.md",
            title="Join control match",
            content_stems=f"ក{join_control}ខ",
            content_snippet=f"ក{join_control}ខ",
            permalink="notes/join-control-match",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1318,
            type="entity",
            file_path="notes/join-control-reversed.md",
            title="Join control reversed",
            content_stems=f"ខ{join_control}ក",
            content_snippet=f"ខ{join_control}ក",
            permalink="notes/join-control-reversed",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search(f"ក{join_control}ខ")

    assert [result.id for result in results] == [1317]


@pytest.mark.asyncio
async def test_search_matches_katakana_extended_b_substring(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1319,
        type="entity",
        file_path="notes/katakana-extended-b.md",
        title="Katakana extended B",
        content_stems="\U0001aff0\U0001aff3\U0001affd",
        content_snippet="\U0001aff0\U0001aff3\U0001affd",
        permalink="notes/katakana-extended-b",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("\U0001aff3")

    assert [result.id for result in results] == [1319]


@pytest.mark.asyncio
async def test_search_preserves_adjoining_word_and_script_token(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1311,
        type="entity",
        file_path="notes/adjoining-script.md",
        title="Adjoining script",
        content_stems="foo適者bar",
        content_snippet="foo適者bar",
        permalink="notes/adjoining-script",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("foo適者bar")

    assert [result.id for result in results] == [1311]


@pytest.mark.asyncio
async def test_mixed_token_query_does_not_combine_terms_across_tokens(search_repository) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1326,
            type="entity",
            file_path="notes/mixed-token-match.md",
            title="Mixed token match",
            content_stems="foo適者bar",
            content_snippet="foo適者bar",
            permalink="notes/mixed-token-match",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1327,
            type="entity",
            file_path="notes/distributed-token-decoy.md",
            title="Distributed token decoy",
            content_stems="foo生存bar x適者y",
            content_snippet="foo生存bar x適者y",
            permalink="notes/distributed-token-decoy",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("foo適者bar")

    assert [result.id for result in results] == [1326]


@pytest.mark.asyncio
async def test_search_matches_script_substring_inside_longer_mixed_token(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1312,
        type="entity",
        file_path="notes/longer-adjoining-script.md",
        title="Longer adjoining script",
        content_stems="foo不適者bar",
        content_snippet="foo不適者bar",
        permalink="notes/longer-adjoining-script",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("適者")

    assert [result.id for result in results] == [1312]


@pytest.mark.asyncio
async def test_search_preserves_compatibility_bytes_in_mixed_prefix(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1314,
        type="entity",
        file_path="notes/compatibility-prefix-script.md",
        title="Compatibility prefix script",
        content_stems="ＡＢＣ適者",
        content_snippet="ＡＢＣ適者",
        permalink="notes/compatibility-prefix-script",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("ＡＢＣ適者")

    assert [result.id for result in results] == [1314]


@pytest.mark.asyncio
async def test_search_requires_trailing_word_in_mixed_token(search_repository) -> None:
    now = datetime.now(timezone.utc)
    matching_row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1315,
        type="entity",
        file_path="notes/trailing-mixed-word.md",
        title="Trailing mixed word",
        content_stems="適者OpenAI",
        content_snippet="適者OpenAI",
        permalink="notes/trailing-mixed-word",
        created_at=now,
        updated_at=now,
    )
    nonmatching_row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1316,
        type="entity",
        file_path="notes/script-only.md",
        title="Script only",
        content_stems="適者",
        content_snippet="適者",
        permalink="notes/script-only",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(matching_row)
    await search_repository.index_item(nonmatching_row)

    results = await search_repository.search("適者OpenAI")

    assert [result.id for result in results] == [1315]


@pytest.mark.asyncio
async def test_search_preserves_punctuation_separated_mixed_token(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1313,
        type="entity",
        file_path="notes/punctuation-separated-script.md",
        title="Punctuation-separated script",
        content_stems="foo-適者-bar",
        content_snippet="foo-適者-bar",
        permalink="notes/punctuation-separated-script",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("foo-適者-bar")

    assert [result.id for result in results] == [1313]


@pytest.mark.asyncio
async def test_mixed_word_and_script_search_preserves_fts_ranking(search_repository) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1296,
            type="entity",
            file_path="notes/strong-match.md",
            title="OpenAI OpenAI OpenAI",
            content_stems="OpenAI 即适者生存",
            content_snippet="OpenAI 即适者生存",
            permalink="notes/strong-match",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1297,
            type="entity",
            file_path="notes/weaker-match.md",
            title="Weaker match",
            content_stems="OpenAI 即适者生存",
            content_snippet="OpenAI 即适者生存",
            permalink="notes/weaker-match",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("OpenAI 适者生存")

    assert [result.id for result in results] == [1296, 1297]
    assert all(result.score != 0.0 for result in results)


@pytest.mark.asyncio
async def test_sqlite_mixed_search_requires_all_words_in_one_column(search_repository) -> None:
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite preserves its established per-column word matching")

    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1305,
            type="entity",
            file_path="notes/same-column.md",
            title="Same column",
            content_stems="alpha beta 適者生存",
            content_snippet="alpha beta 適者生存",
            permalink="notes/same-column",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1306,
            type="entity",
            file_path="notes/split-columns.md",
            title="alpha",
            content_stems="beta 適者生存",
            content_snippet="beta 適者生存",
            permalink="notes/split-columns",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("alpha beta 適者生存")

    assert [result.id for result in results] == [1305]


@pytest.mark.asyncio
async def test_sqlite_relaxed_search_keeps_word_and_script_channels_distinct(
    search_repository,
) -> None:
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite-specific relaxed FTS5 regression")

    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1312,
        type="entity",
        file_path="notes/script-only.md",
        title="Script only",
        content_stems="適者",
        content_snippet="適者",
        permalink="notes/script-only",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("missing 適者", allow_relaxed=True)

    assert results == []


@pytest.mark.asyncio
async def test_relaxed_search_ors_user_delimited_script_phrases(search_repository) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1313,
            type="entity",
            file_path="notes/first-script-phrase.md",
            title="First script phrase",
            content_stems="適者",
            content_snippet="適者",
            permalink="notes/first-script-phrase",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1314,
            type="entity",
            file_path="notes/second-script-phrase.md",
            title="Second script phrase",
            content_stems="生存",
            content_snippet="生存",
            permalink="notes/second-script-phrase",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1315,
            type="entity",
            file_path="notes/mixed-script-phrase.md",
            title="Mixed script phrase",
            content_stems="OpenAI 適者",
            content_snippet="OpenAI 適者",
            permalink="notes/mixed-script-phrase",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1316,
            type="entity",
            file_path="notes/third-script-phrase.md",
            title="Third script phrase",
            content_stems="不存在",
            content_snippet="不存在",
            permalink="notes/third-script-phrase",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    strict_results = await search_repository.search("適者 生存 不存在", allow_relaxed=False)
    pure_script_results = await search_repository.search("適者 生存 不存在", allow_relaxed=True)
    mixed_results = await search_repository.search("OpenAI 適者 生存", allow_relaxed=True)

    assert strict_results == []
    assert {result.id for result in pure_script_results} == {1313, 1314, 1315, 1316}
    assert [result.id for result in mixed_results] == [1315]


@pytest.mark.asyncio
async def test_search_ranking_includes_every_script_run(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1300,
        type="entity",
        file_path="notes/multiple-runs.md",
        title="Multiple runs",
        content_stems="适者 生存 生存",
        content_snippet="适者 生存 生存",
        permalink="notes/multiple-runs",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    first_run_results = await search_repository.search("适者")
    all_run_results = await search_repository.search("适者 生存")

    assert [result.id for result in all_run_results] == [1300]
    assert all_run_results[0].score != first_run_results[0].score


@pytest.mark.asyncio
async def test_postgres_ranking_adds_contributions_from_every_script_run(
    search_repository,
) -> None:
    if not isinstance(search_repository, PostgresSearchRepository):
        pytest.skip("PostgreSQL combines independently ranked script phrases")

    now = datetime.now(timezone.utc)
    shared_first_run = "適者 " * 5
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1302,
            type="entity",
            file_path="notes/one-secondary-match.md",
            title="One secondary match",
            content_stems=f"{shared_first_run}生存",
            content_snippet=f"{shared_first_run}生存",
            permalink="notes/one-secondary-match",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1303,
            type="entity",
            file_path="notes/many-secondary-matches.md",
            title="Many secondary matches",
            content_stems=f"{shared_first_run}{'生存 ' * 5}",
            content_snippet=f"{shared_first_run}{'生存 ' * 5}",
            permalink="notes/many-secondary-matches",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("適者 生存")

    assert [result.id for result in results] == [1303, 1302]
    assert results[0].score > results[1].score


@pytest.mark.asyncio
async def test_postgres_mixed_search_ignores_empty_stopword_query(search_repository) -> None:
    if not isinstance(search_repository, PostgresSearchRepository):
        pytest.skip("PostgreSQL's English dictionary removes stopwords")

    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1304,
        type="entity",
        file_path="notes/stopword-and-script.md",
        title="Script match",
        content_stems="適者生存",
        content_snippet="適者生存",
        permalink="notes/stopword-and-script",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("the 適者生存")

    assert [result.id for result in results] == [1304]


@pytest.mark.asyncio
async def test_quoted_mixed_script_search_preserves_phrase_adjacency(search_repository) -> None:
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite-specific quoted FTS5 regression")

    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1298,
            type="entity",
            file_path="notes/adjacent.md",
            title="Adjacent",
            content_stems="OpenAI 适者生存",
            content_snippet="OpenAI 适者生存",
            permalink="notes/adjacent",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1299,
            type="entity",
            file_path="notes/separated.md",
            title="Separated",
            content_stems="OpenAI words far away from 适者生存",
            content_snippet="OpenAI words far away from 适者生存",
            permalink="notes/separated",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search('"OpenAI 适者生存"')

    assert [result.id for result in results] == [1298]


@pytest.mark.asyncio
async def test_word_search_preserves_nfkc_sensitive_compatibility_characters(
    search_repository,
) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1301,
        type="entity",
        file_path="notes/compatibility.md",
        title="Compatibility",
        content_stems="ＡＢＣ ﬁnance",
        content_snippet="ＡＢＣ ﬁnance",
        permalink="notes/compatibility",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("ＡＢＣ ﬁnance")

    assert [result.id for result in results] == [1301]


@pytest.mark.asyncio
async def test_search_matches_script_text_beyond_the_parent_fts_limit(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1295,
        type="entity",
        file_path="notes/long.md",
        title="進化 Long note",
        content_stems="bounded parent search text",
        content_snippet=f"{'x' * 9_000} 适者生存",
        permalink="notes/long",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    assert [result.id for result in await search_repository.search("适者生存")] == [1295]
    assert [result.id for result in await search_repository.search("進化 适者生存")] == [1295]


@pytest.mark.asyncio
async def test_sqlite_index_does_not_duplicate_content_snippet_in_script_ngrams(
    search_repository,
    session_maker,
) -> None:
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite indexes content_snippet alongside content_stems")

    from sqlalchemy import text

    now = datetime.now(timezone.utc)
    body = "獨特字詞測試內容"
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1330,
        type="entity",
        file_path="notes/dedupe.md",
        title="Dedupe",
        content_stems=f"Dedupe\n{body}",
        content_snippet=body,
        permalink="notes/dedupe",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    async with db.scoped_session(session_maker) as session:
        stored = (
            await session.execute(
                text("SELECT script_ngrams FROM search_index WHERE id = 1330"),
            )
        ).scalar_one()

    assert stored.count("獨特") == 1
    assert [result.id for result in await search_repository.search("獨特字詞")] == [1330]


@pytest.mark.asyncio
async def test_sqlite_bulk_index_dedupes_truncated_long_body_while_keeping_tail(
    search_repository,
    session_maker,
) -> None:
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("SQLite indexes content_snippet alongside content_stems")

    from sqlalchemy import text

    now = datetime.now(timezone.utc)
    full_body = f"前端詞彙 {'x' * 6500} 尾端詞彙"
    truncated_stems = f"LongTitle\n{full_body}"[:6000]
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1331,
        type="entity",
        file_path="notes/long-dedupe.md",
        title="LongTitle",
        content_stems=truncated_stems,
        content_snippet=full_body,
        permalink="notes/long-dedupe",
        created_at=now,
        updated_at=now,
    )
    await search_repository.bulk_index_items([row])

    async with db.scoped_session(session_maker) as session:
        stored = (
            await session.execute(
                text("SELECT script_ngrams FROM search_index WHERE id = 1331"),
            )
        ).scalar_one()

    assert stored.count("前端") == 1
    assert stored.count("尾端") == 1
    assert [result.id for result in await search_repository.search("前端詞彙")] == [1331]
    assert [result.id for result in await search_repository.search("尾端詞彙")] == [1331]


@pytest.mark.asyncio
async def test_quoted_cjk_phrase_matches_contiguous_substring(search_repository) -> None:
    """A quoted all-script phrase asks the script channel for a contiguous substring.

    Both backends read an unsegmented run as one whole token, so quoting only matched a
    run that started with the phrase. The quote now parses as one script operand, which
    keeps the substring semantics an unquoted run already has mid-run and as a suffix.
    """
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1332,
            type="entity",
            file_path="notes/quoted-mid-run.md",
            title="Quoted mid run",
            content_stems="演化適者生存理論",
            content_snippet="演化適者生存理論",
            permalink="notes/quoted-mid-run",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1333,
            type="entity",
            file_path="notes/quoted-separated.md",
            title="Quoted separated",
            content_stems="演化適者與生存理論",
            content_snippet="演化適者與生存理論",
            permalink="notes/quoted-separated",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1334,
            type="entity",
            file_path="notes/quoted-reordered.md",
            title="Quoted reordered",
            content_stems="生存適者",
            content_snippet="生存適者",
            permalink="notes/quoted-reordered",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1335,
            type="entity",
            file_path="notes/quoted-punctuated.md",
            title="Quoted punctuated",
            content_stems="適者，生存",
            content_snippet="適者，生存",
            permalink="notes/quoted-punctuated",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1336,
            type="entity",
            file_path="notes/quoted-run-suffix.md",
            title="Quoted run suffix",
            content_stems="黑貓適者生存",
            content_snippet="黑貓適者生存",
            permalink="notes/quoted-run-suffix",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search('"適者生存"')

    assert {result.id for result in results} == {1332, 1336}


@pytest.mark.asyncio
async def test_quoted_single_character_operand_matches_inside_a_run(search_repository) -> None:
    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1337,
        type="entity",
        file_path="notes/quoted-single-character.md",
        title="Quoted single character",
        content_stems="進化論",
        content_snippet="進化論",
        permalink="notes/quoted-single-character",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search('"化"')

    assert [result.id for result in results] == [1337]


@pytest.mark.asyncio
async def test_script_or_expression_matches_either_operand(search_repository) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1338,
            type="entity",
            file_path="notes/or-first.md",
            title="Or first",
            content_stems="適者",
            content_snippet="適者",
            permalink="notes/or-first",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1339,
            type="entity",
            file_path="notes/or-second.md",
            title="Or second",
            content_stems="天擇",
            content_snippet="天擇",
            permalink="notes/or-second",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1340,
            type="entity",
            file_path="notes/or-neither.md",
            title="Or neither",
            content_stems="生存",
            content_snippet="生存",
            permalink="notes/or-neither",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("適者 OR 天擇")

    assert {result.id for result in results} == {1338, 1339}


@pytest.mark.asyncio
async def test_script_and_expression_requires_every_operand(search_repository) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1341,
            type="entity",
            file_path="notes/and-both.md",
            title="And both",
            content_stems="適者 生存",
            content_snippet="適者 生存",
            permalink="notes/and-both",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1342,
            type="entity",
            file_path="notes/and-first-only.md",
            title="And first only",
            content_stems="適者",
            content_snippet="適者",
            permalink="notes/and-first-only",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1343,
            type="entity",
            file_path="notes/and-second-only.md",
            title="And second only",
            content_stems="生存",
            content_snippet="生存",
            permalink="notes/and-second-only",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("適者 AND 生存")

    assert [result.id for result in results] == [1341]


@pytest.mark.asyncio
async def test_script_not_expression_excludes_its_operand(search_repository) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1344,
            type="entity",
            file_path="notes/not-kept.md",
            title="Not kept",
            content_stems="適者",
            content_snippet="適者",
            permalink="notes/not-kept",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1345,
            type="entity",
            file_path="notes/not-excluded.md",
            title="Not excluded",
            content_stems="適者 天擇",
            content_snippet="適者 天擇",
            permalink="notes/not-excluded",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("適者 NOT 天擇")

    assert [result.id for result in results] == [1344]


@pytest.mark.asyncio
async def test_script_grouped_expression_applies_parentheses(search_repository) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1346,
            type="entity",
            file_path="notes/grouped-first.md",
            title="Grouped first",
            content_stems="適者 生存",
            content_snippet="適者 生存",
            permalink="notes/grouped-first",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1347,
            type="entity",
            file_path="notes/grouped-second.md",
            title="Grouped second",
            content_stems="天擇 生存",
            content_snippet="天擇 生存",
            permalink="notes/grouped-second",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1348,
            type="entity",
            file_path="notes/grouped-without-survival.md",
            title="Grouped without survival",
            content_stems="適者 天擇",
            content_snippet="適者 天擇",
            permalink="notes/grouped-without-survival",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("(適者 OR 天擇) AND 生存")

    assert {result.id for result in results} == {1346, 1347}


async def _index_mixed_corpus(search_repository) -> None:
    """One note per cell of a word operand crossed with a script operand.

    Two notes hold 適者 inside the longer run 演化適者生存理論, so only substring
    matching finds it: the word channel never tokenizes it as 適者. One of them also
    holds OpenAI, so AND and NOT — not just OR — fail without the substring channel.
    """
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1353,
            type="entity",
            file_path="notes/mixed-both.md",
            title="Mixed both",
            content_stems="OpenAI 適者 筆記",
            content_snippet="OpenAI 適者 筆記",
            permalink="notes/mixed-both",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1354,
            type="entity",
            file_path="notes/mixed-word-only.md",
            title="Mixed word only",
            content_stems="OpenAI release notes",
            content_snippet="OpenAI release notes",
            permalink="notes/mixed-word-only",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1355,
            type="entity",
            file_path="notes/mixed-script-only.md",
            title="Mixed script only",
            content_stems="演化適者生存理論",
            content_snippet="演化適者生存理論",
            permalink="notes/mixed-script-only",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1362,
            type="entity",
            file_path="notes/mixed-both-mid-run.md",
            title="Mixed both mid run",
            content_stems="OpenAI 演化適者生存理論",
            content_snippet="OpenAI 演化適者生存理論",
            permalink="notes/mixed-both-mid-run",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)


@pytest.mark.asyncio
async def test_mixed_and_expression_requires_the_word_and_script_operands(
    search_repository,
) -> None:
    await _index_mixed_corpus(search_repository)

    results = await search_repository.search("OpenAI AND 適者")

    # 1362 holds 適者 only mid-run, so the word channel alone never selects it.
    assert {result.id for result in results} == {1353, 1362}


@pytest.mark.asyncio
async def test_mixed_or_expression_matches_either_channel(search_repository) -> None:
    await _index_mixed_corpus(search_repository)

    results = await search_repository.search("OpenAI OR 適者")

    assert {result.id for result in results} == {1353, 1354, 1355, 1362}


@pytest.mark.asyncio
async def test_mixed_not_expression_excludes_the_script_operand(search_repository) -> None:
    # The mid-run note holds OpenAI and 適者 only inside the longer run, so excluding
    # it is exactly the substring matching the word channel could not express before
    # #2436.
    await _index_mixed_corpus(search_repository)

    results = await search_repository.search("OpenAI NOT 適者")

    assert [result.id for result in results] == [1354]


@pytest.mark.asyncio
async def test_mixed_expression_matches_simplified_chinese_substrings(search_repository) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1356,
            type="entity",
            file_path="notes/mixed-simplified-both.md",
            title="Mixed simplified both",
            content_stems="OpenAI 深度学习框架对比",
            content_snippet="OpenAI 深度学习框架对比",
            permalink="notes/mixed-simplified-both",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1357,
            type="entity",
            file_path="notes/mixed-simplified-word-only.md",
            title="Mixed simplified word only",
            content_stems="OpenAI release notes",
            content_snippet="OpenAI release notes",
            permalink="notes/mixed-simplified-word-only",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1358,
            type="entity",
            file_path="notes/mixed-simplified-script-only.md",
            title="Mixed simplified script only",
            content_stems="深度学习入门",
            content_snippet="深度学习入门",
            permalink="notes/mixed-simplified-script-only",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    # 学习 matches inside the longer run 深度学习.
    results = await search_repository.search("OpenAI AND 学习")
    assert [result.id for result in results] == [1356]

    results = await search_repository.search("OpenAI OR 学习")
    assert {result.id for result in results} == {1356, 1357, 1358}

    results = await search_repository.search("OpenAI NOT 学习")
    assert [result.id for result in results] == [1357]

    results = await search_repository.search('OpenAI AND "深度学习"')
    assert [result.id for result in results] == [1356]


@pytest.mark.asyncio
async def test_mixed_expression_eliminates_stopword_operands_on_postgres(search_repository) -> None:
    """A stopword word operand vanishes the way to_tsquery eliminates it.

    The per-operand split tests each word on its own, where 'the' becomes an empty
    tsquery that matches nothing. Without elimination the always-false predicate
    suppresses the script match instead of dropping out of the Boolean structure.
    """
    if not isinstance(search_repository, PostgresSearchRepository):
        pytest.skip("SQLite FTS5 keeps stopwords as ordinary terms")

    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1359,
            type="entity",
            file_path="notes/stopword-script.md",
            title="Stopword script",
            content_stems="適者生存指南",
            content_snippet="適者生存指南",
            permalink="notes/stopword-script",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1360,
            type="entity",
            file_path="notes/stopword-word.md",
            title="Stopword word",
            content_stems="the survival guide",
            content_snippet="the survival guide",
            permalink="notes/stopword-word",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("the AND 適者生存")
    assert [result.id for result in results] == [1359]

    results = await search_repository.search("適者生存 NOT the")
    assert [result.id for result in results] == [1359]

    # A vanished left operand of NOT leaves the negation: 'the NOT x' reads as '!x'.
    results = await search_repository.search("the NOT 適者生存")
    assert [result.id for result in results] == [1360]


@pytest.mark.asyncio
async def test_mixed_expression_eliminates_punctuated_stopword_operands_on_postgres(
    search_repository,
) -> None:
    """A stopword carrying sentence punctuation vanishes like the bare stopword.

    to_tsquery('english', ...) lexes "the." as the stopword "the" and eliminates it,
    so the operand must drop out of the expression. Keeping it tests an empty tsquery
    per operand and suppresses the script match.
    """
    if not isinstance(search_repository, PostgresSearchRepository):
        pytest.skip("SQLite FTS5 keeps stopwords as ordinary terms")

    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1363,
            type="entity",
            file_path="notes/punctuated-stopword-script.md",
            title="Punctuated stopword script",
            content_stems="適者生存指南",
            content_snippet="適者生存指南",
            permalink="notes/punctuated-stopword-script",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1364,
            type="entity",
            file_path="notes/punctuated-stopword-word.md",
            title="Punctuated stopword word",
            content_stems="the survival guide",
            content_snippet="the survival guide",
            permalink="notes/punctuated-stopword-word",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search("the. AND 適者生存")
    assert [result.id for result in results] == [1363]

    results = await search_repository.search("the, NOT 適者生存")
    assert [result.id for result in results] == [1364]


@pytest.mark.asyncio
async def test_mixed_or_expression_matches_a_word_conjunction_spanning_chunks(
    search_repository,
) -> None:
    """A word operand's conjunction is document-wide even across chunk boundaries.

    The candidate scan must admit any row holding one lexeme of an operand; requiring
    the whole conjunction in a single parent or chunk vector drops the row before the
    document-wide predicate can establish the match.
    """
    if not isinstance(search_repository, PostgresSearchRepository):
        pytest.skip("SQLite reads ``foo:bar`` as the adjacent phrase, not a conjunction")

    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1361,
        type="entity",
        file_path="notes/mixed-spanning-chunks.md",
        title="Mixed spanning chunks",
        content_stems="foo",
        content_snippet=f"{'x' * 9_000} bar",
        permalink="notes/mixed-spanning-chunks",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    results = await search_repository.search("foo:bar OR 適者")

    assert [result.id for result in results] == [1361]


@pytest.mark.asyncio
async def test_quoted_script_operands_keep_substring_semantics_in_an_expression(
    search_repository,
) -> None:
    now = datetime.now(timezone.utc)
    rows = [
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1349,
            type="entity",
            file_path="notes/expression-substring.md",
            title="Expression substring",
            content_stems="演化適者生存理論",
            content_snippet="演化適者生存理論",
            permalink="notes/expression-substring",
            created_at=now,
            updated_at=now,
        ),
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=1350,
            type="entity",
            file_path="notes/expression-other-operand.md",
            title="Expression other operand",
            content_stems="演化天擇理論",
            content_snippet="演化天擇理論",
            permalink="notes/expression-other-operand",
            created_at=now,
            updated_at=now,
        ),
    ]
    await search_repository.bulk_index_items(rows)

    results = await search_repository.search('"適者生存" OR "天擇"')

    assert {result.id for result in results} == {1349, 1350}


@pytest.mark.asyncio
async def test_not_expression_excludes_an_operand_from_a_later_chunk(search_repository) -> None:
    """An excluded operand applies to the whole note, not to the parent's bounded text.

    Postgres indexes the tail of a long body only in its chunk index, so a negation has
    to read every chunk. Reading one row's tsquery would call the excluded run absent.
    """
    if not isinstance(search_repository, PostgresSearchRepository):
        pytest.skip("SQLite indexes the whole body in one row")

    now = datetime.now(timezone.utc)
    row = SearchIndexRow(
        project_id=search_repository.project_id,
        id=1352,
        type="entity",
        file_path="notes/not-in-later-chunk.md",
        title="Not in a later chunk",
        content_stems="適者",
        content_snippet=f"{'x' * 9_000} 天擇",
        permalink="notes/not-in-later-chunk",
        created_at=now,
        updated_at=now,
    )
    await search_repository.index_item(row)

    assert await search_repository.search("適者 NOT 天擇") == []


def test_script_ngram_inputs_edge_cases() -> None:
    assert script_ngram_inputs("T", "stems", None) == ("T", "stems")
    assert script_ngram_inputs("T", None, "snip") == ("T", "snip")
    assert script_ngram_inputs("T", "T\nbody", "body") == ("T", "T\nbody")
    assert script_ngram_inputs("T", "body", "prefix body suffix") == ("T", "prefix body suffix")
    assert script_ngram_inputs("T", "disjoint stems", "other snippet") == (
        "T",
        "disjoint stems",
        "other snippet",
    )

    # When the first 64 chars of the body also appear earlier in metadata/title,
    # overlap detection must advance to the actual truncated body suffix.
    shared_prefix = "A" * 70
    full_body = f"{shared_prefix} middle tail"
    stems = f"{shared_prefix} title-extra\n{shared_prefix} mid"
    assert script_ngram_inputs("T", stems, full_body) == (
        "T",
        f"{shared_prefix} title-extra\n",
        full_body,
    )

    # Short (<64 char) truncated overlap at a newline boundary must still deduplicate.
    long_meta = "meta " * 1196
    short_overlap_body = "前端獨特詞彙" * 30
    stems_short_overlap = f"{long_meta}\n{short_overlap_body}"[:6000]
    assert script_ngram_inputs("T", stems_short_overlap, short_overlap_body) == (
        "T",
        f"{long_meta}\n",
        short_overlap_body,
    )

    # Must never split a contiguous CJK/script run mid-run (which would drop the boundary bigram).
    contiguous_stems = "專利" + "侵權分析" * 20
    contiguous_snippet = "侵權分析" * 25
    assert script_ngram_inputs("T", contiguous_stems, contiguous_snippet) == (
        "T",
        contiguous_stems,
        contiguous_snippet,
    )
    assert (
        "利侵"
        in build_script_ngrams(
            *script_ngram_inputs("T", contiguous_stems, contiguous_snippet)
        ).split()
    )
