"""Relaxed-fallback rendering must survive the tokens the eligibility helper emits."""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from basic_memory.repository import sqlite_search_query
from basic_memory.repository import postgres_search_query
from basic_memory.repository.postgres_search_query import (
    PostgresFts,
    compile_fts_filter,
    relaxed_tsquery_text,
)
from basic_memory.repository.script_ngrams import script_query_token_groups
from basic_memory.repository.search_query import PreparedSearchQuery
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.search_index_row import SearchIndexRow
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
def test_postgres_does_not_compile_ineligible_or_duplicate_script_fallback(query: str) -> None:
    compiled = compile_fts_filter(
        ProjectScope.single(1),
        PreparedSearchQuery(search_text=query),
        allow_relaxed=True,
    )

    assert "relaxed_script" not in compiled.params


@pytest.mark.asyncio
async def test_postgres_script_only_syntax_error_does_not_repeat_the_bad_word_query(
    session_maker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    execute = AsyncMock(side_effect=RuntimeError("syntax error in tsquery"))
    monkeypatch.setattr(postgres_search_query, "execute_fts_statement", execute)

    async with session_maker() as session:
        results = await PostgresFts(session_maker).search(
            ProjectScope.single(1),
            PreparedSearchQuery(search_text="foo<bar 適者 生存"),
            limit=10,
            offset=0,
            allow_relaxed=True,
            session=session,
        )

    assert results == []
    assert execute.await_count == 1


@pytest.mark.asyncio
async def test_script_only_retry_telemetry_uses_query_words_and_logs_script_fallback(
    search_repository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spans: list[dict[str, object]] = []
    debug_messages: list[str] = []

    @contextmanager
    def record_span(_name: str, **attributes: object) -> Iterator[None]:
        spans.append(attributes)
        yield

    def record_debug(message: str, *_args: object) -> None:
        debug_messages.append(message)

    monkeypatch.setattr(sqlite_search_query.logfire, "span", record_span)
    monkeypatch.setattr(sqlite_search_query.logger, "debug", record_debug)
    monkeypatch.setattr(postgres_search_query.logger, "debug", record_debug)

    now = datetime.now(timezone.utc)
    await search_repository.index_item(
        SearchIndexRow(
            project_id=search_repository.project_id,
            id=2201,
            type="entity",
            file_path="notes/script-telemetry.md",
            title="Script telemetry",
            content_stems="顯示器",
            content_snippet="顯示器",
            permalink="notes/script-telemetry",
            created_at=now,
            updated_at=now,
        )
    )
    spans.clear()
    debug_messages.clear()

    results = await search_repository.search("顯示器 邊緣 磁感測", allow_relaxed=True)

    assert results
    retry_spans = [span for span in spans if span.get("token_count") is not None]
    assert len(retry_spans) == 1
    assert retry_spans[0]["token_count"] == 3
    assert any("relaxed_script=" in message for message in debug_messages)


@pytest.mark.asyncio
async def test_postgres_script_only_retry_telemetry_uses_query_words_and_logs_fallback(
    session_maker,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spans: list[dict[str, object]] = []
    debug_messages: list[str] = []

    @contextmanager
    def record_span(_name: str, **attributes: object) -> Iterator[None]:
        spans.append(attributes)
        yield

    def record_debug(message: str, *_args: object) -> None:
        debug_messages.append(message)

    execute = AsyncMock(side_effect=[[], []])
    monkeypatch.setattr(postgres_search_query.logfire, "span", record_span)
    monkeypatch.setattr(postgres_search_query, "execute_fts_statement", execute)
    monkeypatch.setattr(postgres_search_query.logger, "debug", record_debug)

    async with session_maker() as session:
        results = await PostgresFts(session_maker).search(
            ProjectScope.single(1),
            PreparedSearchQuery(search_text="顯示器 邊緣 磁感測"),
            limit=10,
            offset=0,
            allow_relaxed=True,
            session=session,
        )

    assert results == []
    assert execute.await_count == 2
    retry_spans = [span for span in spans if span.get("token_count") is not None]
    assert len(retry_spans) == 1
    assert retry_spans[0]["token_count"] == 3
    assert execute.await_args_list[1].args[2]["relaxed_script"] is True
    assert any("relaxed_script='True'" in message for message in debug_messages)


def test_postgres_compiles_strict_and_relaxed_script_predicates() -> None:
    compiled = compile_fts_filter(
        ProjectScope.single(1),
        PreparedSearchQuery(search_text="適者 生存"),
        allow_relaxed=True,
    )

    assert compiled.params["relaxed_script"] is False
    assert "CAST(:relaxed_script AS boolean)" in compiled.where_clause
    assert " AND " in compiled.where_clause
    assert " OR " in compiled.where_clause


def test_postgres_keeps_script_matching_strict_when_relaxation_is_disabled() -> None:
    compiled = compile_fts_filter(
        ProjectScope.single(1),
        PreparedSearchQuery(search_text="適者 生存"),
        allow_relaxed=False,
    )

    assert "relaxed_script" not in compiled.params
    assert "relaxed_script" not in compiled.where_clause
