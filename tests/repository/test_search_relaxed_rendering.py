"""Relaxed-fallback rendering must survive the tokens the eligibility helper emits."""

import sqlite3
from datetime import datetime, timezone

import pytest
from sqlalchemy import text

from basic_memory.repository.postgres_search_query import (
    PostgresFts,
    compile_fts_filter,
    relaxed_tsquery_text,
)
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.repository.script_ngrams import script_query_token_groups
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.search_query import PreparedSearchQuery, relaxed_script_token_groups
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.sqlite_search_query import relaxed_fts_text, relaxed_script_fts_text

CREATE_FTS = (
    "CREATE VIRTUAL TABLE t USING fts5("
    "body, tokenize='unicode61 tokenchars 0x2F', prefix='1,2,3,4')"
)
DOCUMENT = (
    "don't touch this п’ять проектів об'єкт доступу как отозвать выданный доступ पहुंच कैसे रद्द करें"
)


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("don't touch this", '"don\'t"* OR touch*'),
        ("скасувати об'єкт виданий доступ", 'скасувати* OR "об\'єкт"* OR виданий* OR доступ*'),
        ("п’ять виданих різних об’єктів", "п’ять* OR виданих* OR різних* OR об’єктів*"),
        ("how to revoke granted access", "revoke* OR granted* OR access*"),
    ],
)
def test_sqlite_relaxed_text_quotes_only_terms_that_need_it(query: str, expected: str) -> None:
    """Apostrophe terms are quoted; every other term renders exactly as before."""
    assert relaxed_fts_text(query) == expected


@pytest.mark.parametrize(
    "query",
    [
        "don't touch this",
        "скасувати об'єкт виданий доступ",
        "п’ять виданих різних об’єктів",
        "как отозвать выданный доступ",
        "पहुंच कैसे रद्द करें",
    ],
)
def test_sqlite_relaxed_text_is_accepted_by_fts5(query: str) -> None:
    """The rendered expression must parse.

    An unquoted apostrophe raises `fts5: syntax error`, which the repository
    catches and turns into an empty result — the relaxed retry then silently
    contributes nothing, which is the failure this fallback exists to prevent.
    """
    relaxed = relaxed_fts_text(query)
    assert relaxed is not None

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(CREATE_FTS)
        connection.execute("INSERT INTO t VALUES (?)", (DOCUMENT,))
        rows = connection.execute("SELECT rowid FROM t WHERE t MATCH ?", (relaxed,)).fetchall()
    finally:
        connection.close()
    assert rows, f"relaxed expression matched nothing: {relaxed}"


def test_sqlite_relaxed_text_bare_apostrophe_would_be_rejected() -> None:
    """Pin why the quoting exists, so removing it fails loudly rather than silently."""
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(CREATE_FTS)
        connection.execute("INSERT INTO t VALUES (?)", (DOCUMENT,))
        with pytest.raises(sqlite3.OperationalError, match="fts5: syntax error"):
            connection.execute("SELECT rowid FROM t WHERE t MATCH ?", ("don't* OR touch*",))
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("don't touch this", "'don''t':* | touch:*"),
        ("скасувати об'єкт виданий доступ", "скасувати:* | 'об''єкт':* | виданий:* | доступ:*"),
        ("how to revoke granted access", "revoke:* | granted:* | access:*"),
    ],
)
def test_postgres_relaxed_tsquery_quotes_apostrophe_lexemes(query: str, expected: str) -> None:
    """Postgres carries the same token shapes, so it needs the same escaping."""
    assert relaxed_tsquery_text(query) == expected


@pytest.mark.parametrize(
    ("document", "query"),
    [
        ("перевод права доступа", "пере­vод права доступа"),  # soft hyphen
        ("слово права доступа", "сло⁠во права доступа"),  # word joiner
        ("نمی‌خواهم دسترسی را لغو", "نمی‌خواهم دسترسی را لغو"),  # ZWNJ kept
    ],
)
def test_relaxed_terms_match_the_stored_note(document: str, query: str) -> None:
    """A term must match the note as stored, not as the query happened to be pasted.

    Rendering artifacts — a soft hyphen from a paginated document, a stray word
    joiner — are absent from the note, so carrying them into the term stops it
    matching. The Persian joiner is the opposite case: it is written in the text
    and indexed with it, so removing it would break the match instead.
    """
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(CREATE_FTS)
        connection.execute("INSERT INTO t VALUES (?)", (document,))
        relaxed = relaxed_fts_text(query)
        assert relaxed is not None
        rows = connection.execute("SELECT rowid FROM t WHERE t MATCH ?", (relaxed,)).fetchall()
    finally:
        connection.close()
    assert rows, f"relaxed expression did not match the stored note: {relaxed!r}"


@pytest.mark.parametrize("document", ["foo­bar", "foobar"])
def test_relaxed_terms_match_either_stored_form(document: str) -> None:
    """A format character is invisible, so the note may hold it or not.

    The two forms index differently — "foo­bar" as two tokens, "foobar" as
    one — and neither term matches the other note. Both forms are emitted, and
    the OR relaxation already builds covers whichever the note actually has.
    """
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute(CREATE_FTS)
        connection.execute("INSERT INTO t VALUES (?)", (document,))
        relaxed = relaxed_fts_text("foo­bar права доступа")
        assert relaxed is not None
        rows = connection.execute("SELECT rowid FROM t WHERE t MATCH ?", (relaxed,)).fetchall()
    finally:
        connection.close()
    assert rows, f"relaxed expression missed the note {document!r}: {relaxed!r}"


def test_orthographic_joiners_are_not_duplicated_into_a_second_variant() -> None:
    """Joiners are written in the text, so the stored form has them.

    A stripped variant would only widen the OR with a term no note can hold.
    """
    relaxed = relaxed_fts_text("نمی‌خواهم دسترسی را لغو")
    assert relaxed == "نمی‌خواهم* OR دسترسی* OR را* OR لغو*"


def test_sqlite_relaxed_script_text_ors_user_delimited_phrases() -> None:
    assert relaxed_script_fts_text("適者 生存") == 'script_ngrams: ("適者" OR "生存")'
    assert relaxed_script_fts_text("OpenAI 適者 生存") == (
        ' AND (script_ngrams: ("適者" OR "生存"))'
    )
    assert relaxed_script_fts_text("適者生存") is None


@pytest.mark.parametrize(
    "query",
    [
        "適者/生存",
        "SPEC 16 顯示器 邊緣",
        "OpenAI GPT 適者/生存",
        "OpenAI 適者 適者",
    ],
)
def test_sqlite_script_relaxation_requires_eligible_distinct_token_groups(query: str) -> None:
    assert relaxed_script_fts_text(query) is None


def test_script_token_groups_keep_punctuation_runs_together_and_deduplicate() -> None:
    assert script_query_token_groups("顯示器 邊緣/面板 磁感測") == (
        (("顯示", "示器"),),
        (("邊緣",), ("面板",)),
        (("磁感", "感測"),),
    )
    assert script_query_token_groups("OpenAI 適者 適者") == ((("適者",),),)


def test_sqlite_relaxed_script_text_keeps_each_token_group_intact() -> None:
    assert relaxed_script_fts_text("顯示器 邊緣/面板 磁感測") == (
        'script_ngrams: ("顯示 示器" OR ("邊緣" AND "面板") OR "磁感 感測")'
    )


def test_sqlite_relaxed_script_text_does_not_match_only_one_punctuation_run() -> None:
    expression = relaxed_script_fts_text("顯示器 邊緣/面板 磁感測")
    assert expression is not None

    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("CREATE VIRTUAL TABLE t USING fts5(script_ngrams)")
        connection.execute("INSERT INTO t VALUES (?)", ("面板",))
        assert (
            connection.execute("SELECT rowid FROM t WHERE t MATCH ?", (expression,)).fetchall()
            == []
        )

        connection.execute("INSERT INTO t VALUES (?)", ("邊緣 面板",))
        assert connection.execute(
            "SELECT rowid FROM t WHERE t MATCH ?", (expression,)
        ).fetchall() == [(2,)]

    finally:
        connection.close()


@pytest.mark.parametrize(
    "query",
    [
        "適者/生存",
        "SPEC 16 顯示器 邊緣",
        "OpenAI GPT 適者/生存",
        "OpenAI 適者 適者",
    ],
)
def test_postgres_refuses_to_compile_ineligible_script_relaxation(query: str) -> None:
    assert relaxed_script_token_groups(query) is None
    with pytest.raises(ValueError, match="no script tokens eligible"):
        compile_fts_filter(
            ProjectScope.single(1),
            PreparedSearchQuery(search_text=query),
            allow_relaxed=True,
            relaxed_script=True,
        )


def test_postgres_strict_script_predicate_is_unchanged_by_relaxation_eligibility() -> None:
    """The first attempt runs the strict AND; only the retry compiles the OR of groups."""
    query = PreparedSearchQuery(search_text="適者 生存")
    plain = compile_fts_filter(ProjectScope.single(1), query)
    strict = compile_fts_filter(ProjectScope.single(1), query, allow_relaxed=True)
    relaxed = compile_fts_filter(
        ProjectScope.single(1), query, allow_relaxed=True, relaxed_script=True
    )

    assert strict.where_clause == plain.where_clause
    assert strict.params == plain.params
    assert relaxed.where_clause != strict.where_clause
    assert relaxed.params == strict.params


@pytest.mark.asyncio
async def test_postgres_script_retry_is_skipped_when_the_word_query_is_malformed(
    search_repository, session_maker
) -> None:
    """A strict tsquery syntax error comes from the word text.

    The script relaxation keeps that same word text, so retrying would fail the same
    way. The search answers with no rows and leaves the caller's session usable.
    """
    if not isinstance(search_repository, PostgresSearchRepository):
        pytest.skip("PostgreSQL raises tsquery syntax errors for malformed operands")

    now = datetime.now(timezone.utc)
    await search_repository.index_item(
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=2202,
            type="entity",
            file_path="notes/script-syntax-error.md",
            title="Script syntax error",
            content_stems="適者",
            content_snippet="適者",
            permalink="notes/script-syntax-error",
            created_at=now,
            updated_at=now,
        )
    )

    async with session_maker() as session:
        results = await PostgresFts(session_maker).search(
            ProjectScope.single(search_repository.project_id),
            PreparedSearchQuery(search_text="foo<bar 適者 生存"),
            limit=10,
            offset=0,
            allow_relaxed=True,
            session=session,
        )
        assert (await session.execute(text("SELECT 1"))).scalar_one() == 1

    assert results == []
