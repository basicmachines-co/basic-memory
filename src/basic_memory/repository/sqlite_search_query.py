"""SQLite FTS5 query preparation and execution.

Term preparation and filter compilation are pure functions over a ``ProjectScope`` and
a ``PreparedSearchQuery``. ``SQLiteFts`` runs the compiled statement and owns FTS5's
failure semantics. Nothing here initializes or mutates an index.
"""

import json
import re
import time
from collections.abc import Collection, Sequence
from typing import Any

import logfire
from loguru import logger
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.repository.metadata_filters import build_sqlite_json_path, parse_metadata_filters
from basic_memory.repository.script_ngrams import (
    ScriptExpression,
    ScriptExpressionOperator,
    analyze_script_query,
)
from basic_memory.repository.search_filters import (
    AFTER_DATE_ORDER_BY,
    SQLITE_FILTER_DIALECT,
    CompiledFilter,
    metadata_contains_like_condition,
    metadata_filter_content_type_condition,
    shared_filter_conditions,
)
from basic_memory.repository.search_index_row import (
    SearchIndexKey,
    SearchIndexRow,
    capped_snippet_columns,
    snippet_length_columns,
)
from basic_memory.repository.search_query import (
    PreparedSearchQuery,
    relaxed_query_words,
    relaxed_script_grams,
    relaxed_script_token_groups,
    relaxed_word_spellings,
)
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.search_trace import SearchTraceCollector, build_fts_page_stage

SQLITE_WORD_COLUMNS = "{title content_stems content_snippet}"

# Characters that indicate a term should be quoted (parentheses excluded: valid syntax).
_NEEDS_QUOTING_CHARS = frozenset(" .:;,<>?/-'\"[]{}+!@#$%^&=|\\~`")
# Characters that can cause FTS5 syntax errors when read as operators.
_PROBLEMATIC_CHARS = frozenset("\"'()[]{}+!@#$%^&=|\\~`")
# Characters that indicate quoting for spaces, dots, colons, and hyphens followed by
# wildcards, which FTS5 mishandles.
_SPACE_OR_SPECIAL_CHARS = frozenset(" .:;,<>?/-")
# A word of a multi-word query holding any of these is quoted as its own phrase.
_WORD_QUOTING_CHARS = _PROBLEMATIC_CHARS | _SPACE_OR_SPECIAL_CHARS
_BOOLEAN_OPERATOR_PATTERN = r"(\bAND\b|\bOR\b|\bNOT\b)"


def _result_columns(text_columns: str) -> str:
    """The columns every FTS statement returns, plus a score."""
    return f"""
                search_index.project_id,
                search_index.id,
                search_index.title,
                search_index.permalink,
                search_index.file_path,
                search_index.type,
                search_index.metadata,
                search_index.from_id,
                search_index.to_id,
                search_index.relation_type,
                search_index.entity_id,
                {text_columns},
                search_index.category,
                search_index.created_at,
                search_index.updated_at"""


# --- Term preparation ---


def needs_quoting(term: str) -> bool:
    """Whether a term must be quoted for FTS5 safety."""
    if not term or not term.strip():
        return False
    return any(c in _NEEDS_QUOTING_CHARS for c in term)


def _is_caller_quoted(term: str) -> bool:
    """Whether the whole term is one phrase the caller wrapped in double quotes."""
    return len(term) > 2 and term.startswith('"') and term.endswith('"') and term.count('"') == 2


def _prepare_query_word(word: str, is_prefix: bool) -> str:
    """Prepare one word of a multi-word query as an FTS5 term or phrase."""
    # A caller's own trailing wildcard ("cache*") is the prefix marker; it is re-added
    # once below, after any quoting, so it never becomes "cache**".
    caller_wildcard = word.endswith("*") and not _is_caller_quoted(word)
    if caller_wildcard:
        word = word.rstrip("*")
    # A file path matches exactly; a prefix wildcard would also match "x.md.bak".
    is_file_path = "/" in word and word.endswith(".md")
    star = "*" if (is_prefix or caller_wildcard) and not is_file_path else ""
    if _is_caller_quoted(word):
        return f"{word}{star}"
    # A "*" left anywhere but the end ("*cache") is not FTS5 syntax; quote it as text.
    if "*" in word or any(c in _WORD_QUOTING_CHARS for c in word):
        escaped_word = word.replace('"', '""')
        return f'"{escaped_word}"{star}'
    return f"{word}{star}"


def prepare_single_term(term: str, is_prefix: bool = True) -> str:
    """Prepare one search term with no Boolean operators.

    ``is_prefix`` adds the ``*`` suffix so simple terms match by prefix.
    """
    if not term or not term.strip():
        return term

    term = term.strip()

    # A term the caller already wrapped in double quotes is an explicit FTS5 phrase;
    # quoting it again would search for the quote characters themselves.
    if _is_caller_quoted(term):
        return f"{term}*" if is_prefix else term

    # A proper wildcard pattern ("hello*", "test*world") is left alone.
    if "*" in term and all(c.isalnum() or c in "*_-" for c in term):
        return term

    # Natural-language queries arrive with sentence punctuation that FTS5 treats as
    # syntax ("When did Melanie paint a sunrise?"). The tokenizer ignores this
    # punctuation in the index, so stripping it from word edges loses nothing, but
    # leaving it forces the whole question into an exact-phrase match that returns
    # zero rows and silently disables the FTS half of hybrid search. Interior
    # characters (hyphens, slashes in permalinks and paths) are untouched.
    if " " in term:
        words = [word.strip("?!.,;:") for word in term.split()]
        term = " ".join(word for word in words if word)
        if not term:
            return ""

    has_problematic = any(c in _PROBLEMATIC_CHARS for c in term)
    has_spaces_or_special = any(c in _SPACE_OR_SPECIAL_CHARS for c in term)

    if has_problematic or has_spaces_or_special:
        if " " in term:
            # Trigger: a multi-word query.
            # Why: quoting the whole query makes it one exact phrase, which needs the
            #   words adjacent and in order, so "IT-644 cacheability" found nothing even
            #   though both words are in the note (#1657).
            # Outcome: every word must match, in any order. A word with FTS5-significant
            #   punctuation ("IT-644", "#344", "config.json") is quoted as its own phrase,
            #   and a phrase the caller quoted ("a b") stays one unit.
            # A word with no letters or digits ("&", "--", '""') has no tokens in the
            # index, and as an empty phrase it would make the AND match nothing.
            words = [
                word for word in re.findall(r'"[^"]*"|\S+', term) if any(c.isalnum() for c in word)
            ]
            return " AND ".join(_prepare_query_word(word, is_prefix) for word in words)

        # Terms with problematic characters or file paths use exact phrase matching.
        escaped_term = term.replace('"', '""')
        if is_prefix and not ("/" in term and term.endswith(".md")):
            return f'"{escaped_term}"*'
        return f'"{escaped_term}"'

    if is_prefix:
        return f"{term}*"
    return term


def prepare_parenthetical_term(term: str) -> str:
    """Prepare a term containing parentheses, preserving them for grouping."""
    result = ""
    index = 0
    while index < len(term):
        if term[index] in "()":
            result += term[index]
            index += 1
            continue
        start = index
        while index < len(term) and term[index] not in "()":
            index += 1
        content = term[start:index].strip()
        if content:
            # Quote only when the content needs it; simple words stay bare.
            if needs_quoting(content):
                escaped_content = content.replace('"', '""')
                result += f'"{escaped_content}"'
            else:
                result += content
    return result


def prepare_boolean_query(query: str) -> str:
    """Quote the terms of a Boolean query while preserving its operators and grouping."""
    processed_parts: list[str] = []
    for part in re.split(_BOOLEAN_OPERATOR_PATTERN, query):
        part = part.strip()
        if not part:
            continue
        if part in ("AND", "OR", "NOT"):
            # FTS5's NOT is binary ("a NOT b" already means a and not b), so
            # "a AND NOT b" is a syntax error, which the search answers with no rows.
            if part == "NOT" and processed_parts and processed_parts[-1] == "AND":
                processed_parts.pop()
            processed_parts.append(part)
        elif "(" in part or ")" in part:
            processed_parts.append(prepare_parenthetical_term(part))
        else:
            # Boolean queries do not get prefix wildcards.
            processed_parts.append(prepare_single_term(part, is_prefix=False))
    return " ".join(processed_parts)


def prepare_search_term(term: str, is_prefix: bool = True) -> str:
    """Prepare user text as an FTS5 query.

    Boolean operators (AND, OR, NOT) are preserved. Terms with FTS5 special
    characters are quoted. Simple terms get prefix wildcards.
    """
    if any(op in f" {term} " for op in (" AND ", " OR ", " NOT ")):
        return prepare_boolean_query(term)
    return prepare_single_term(term, is_prefix)


# FTS5 spells the parsed operators itself, so only these fixed tokens reach the statement.
_SCRIPT_EXPRESSION_TOKENS: dict[ScriptExpressionOperator, str] = {
    ScriptExpressionOperator.AND: "AND",
    ScriptExpressionOperator.OR: "OR",
    # FTS5's NOT is binary and binds tighter than AND, as the parser assumes.
    ScriptExpressionOperator.NOT: "NOT",
    ScriptExpressionOperator.LPAREN: "(",
    ScriptExpressionOperator.RPAREN: ")",
}


def _script_expression_fts(expression: ScriptExpression) -> str:
    """Render a parsed all-script expression as an FTS5 Boolean query.

    Each operand is one phrase of its ordered grams, so it matches only contiguous index
    terms. Nothing but those grams and the fixed operator tokens is emitted, so user text
    never becomes FTS5 syntax.
    """
    return " ".join(
        _SCRIPT_EXPRESSION_TOKENS[part]
        if isinstance(part, ScriptExpressionOperator)
        else f'"{" ".join(part)}"'
        for part in expression
    )


def _relaxed_fts_term(word: str) -> str:
    """Render one relaxed word as an FTS5-safe prefix expression.

    A word token can contain an apostrophe ("об'єкт", "don't"). Interpolated bare it
    is FTS5 syntax, not text: the whole expression fails to parse, the caller swallows
    the syntax error, and the relaxed retry returns nothing, which is the silent-empty
    FTS failure this fallback exists to prevent.
    """
    if "'" in word or '"' in word:
        return '"{}"*'.format(word.replace('"', '""'))
    return f"{word}*"


def relaxed_fts_terms(search_text: str | None) -> list[str]:
    """FTS5 prefix expressions, one per word a failed strict query may relax to."""
    return [
        " OR ".join(_relaxed_fts_term(spelling) for spelling in spellings)
        for spellings in relaxed_word_spellings(search_text)
    ]


def relaxed_fts_text(search_text: str | None) -> str | None:
    """OR-relaxed FTS5 expression for a failed strict query, or None."""
    return " OR ".join(relaxed_fts_terms(search_text)) or None


def relaxed_script_fts_text(search_text: str) -> str | None:
    """OR-relaxed FTS5 script clause for user-delimited script tokens, or None.

    Each token group stays an AND of its ordered phrases; the groups are OR-ed.
    """
    token_groups = relaxed_script_token_groups(search_text)
    if token_groups is None:
        return None

    group_expressions = []
    for group in token_groups:
        phrases = [f'"{" ".join(phrase)}"' for phrase in group]
        group_expression = " AND ".join(phrases)
        group_expressions.append(f"({group_expression})" if len(phrases) > 1 else group_expression)

    script_clause = f"script_ngrams: ({' OR '.join(group_expressions)})"
    # The statement matches ``:text || :script_text``; after word text the clause needs AND.
    word_text = analyze_script_query(search_text.strip()).word_text
    return f" AND ({script_clause})" if word_text else script_clause


# Counts, per row, how many of the JSON list of FTS5 expressions in ``:relaxed_terms``
# match it. One bind keeps the statement the same size for a pasted page of text, where
# one expression per word would pass SQLite's nesting limit. MATERIALIZED runs each
# MATCH once instead of once per result row. It counts every project's rows: project_id
# is not indexed in FTS5, so filtering here reads each row and is slower.
RELAXED_MATCHES_CTE = """
            WITH relaxed_matches AS MATERIALIZED (
                SELECT matched_row.rowid AS row_id, count(*) AS matched
                FROM json_each(:relaxed_terms) AS term
                CROSS JOIN search_index AS matched_row
                WHERE matched_row.search_index MATCH term.value
                GROUP BY matched_row.rowid
            )"""
RELAXED_COVERAGE_COLUMN = """
                (SELECT matched FROM relaxed_matches WHERE row_id = search_index.rowid)
                    * 1.0 / json_array_length(:relaxed_terms) AS relaxed_coverage,"""


def is_fts5_syntax_error(exc: Exception) -> bool:
    return "fts5: syntax error" in str(exc).lower()


# --- Filter compilation ---


# bm25() takes one weight per ``search_index`` column, in the order the FTS5
# table declares them (models/search.py CREATE_SEARCH_INDEX: id, title,
# content_stems, content_snippet, script_ngrams, permalink, file_path, type,
# project_id, from_id, to_id, relation_type, entity_id, category, metadata,
# created_at, updated_at). The title is weighted above the body so a note whose
# title is the query does not rank below notes that merely mention the words.
SEARCH_INDEX_BM25_WEIGHTS: tuple[float, ...] = (1.0, 5.0) + (1.0,) * 15

BM25_SCORE_EXPRESSION = (
    f"bm25(search_index, {', '.join(str(weight) for weight in SEARCH_INDEX_BM25_WEIGHTS)})"
)


def compile_fts_filter(
    scope: ProjectScope,
    query: PreparedSearchQuery,
    *,
    entity_columns: Collection[str],
    candidate_keys: Sequence[SearchIndexKey] | None = None,
) -> CompiledFilter:
    """Compile SQLite FTS FROM/WHERE/score shared by search and count.

    ``entity_columns`` is the live column set of the ``entity`` table. Generated
    frontmatter columns are used when present and fall back to ``json_extract``.
    """
    params: dict[str, Any] = {}
    conditions = shared_filter_conditions(
        scope, params, dialect=SQLITE_FILTER_DIALECT, query=query, candidate_keys=candidate_keys
    )
    match_conditions: list[str] = []
    from_clause = "search_index"
    score_expression = BM25_SCORE_EXPRESSION
    search_text = query.search_text

    # Wildcard-only and blank text add no text condition: every row matches.
    if search_text and search_text.strip() not in ("", "*"):
        script_query = analyze_script_query(search_text.strip())
        # Trigger: the query contains text from an unsegmented script.
        # Why: the script channel needs one table-level MATCH alongside word fields.
        # Outcome: mixed queries rank all terms together; word-only queries retain
        # their established per-column matching and ranking behavior.
        if script_query.gram_phrases:
            params["text"] = ""
            params["script_text"] = ""
            if script_query.word_text:
                prepared_text = prepare_search_term(script_query.word_text)
                params["text"] = (
                    f"(title: ({prepared_text}) OR "
                    f"content_stems: ({prepared_text}) OR "
                    f"content_snippet: ({prepared_text}))"
                )
            # Trigger: the whole query parsed as script operands joined by operators.
            # Why: a quoted or explicit Boolean operand has to keep the script channel's
            #      substring semantics instead of whole-token word matching.
            # Outcome: the expression renders its own AND/OR/NOT structure; every other
            #      query keeps the AND across its ordered phrases.
            script_phrases = (
                _script_expression_fts(script_query.expression)
                if script_query.expression is not None
                else " AND ".join(f'"{" ".join(phrase)}"' for phrase in script_query.gram_phrases)
            )
            script_clause = f"script_ngrams: ({script_phrases})"
            params["script_text"] = (
                f" AND ({script_clause})" if script_query.word_text else script_clause
            )
            match_conditions.append("search_index MATCH (:text || :script_text)")
        else:
            word_text = (
                script_query.word_text
                if script_query.word_text is not None
                else search_text.strip()
            )
            prepared_text = prepare_search_term(word_text)
            # content_stems is capped for Postgres index-row compatibility, while
            # SQLite stores the complete note body in its FTS5 content_snippet column.
            # Trigger: the query excludes a term with NOT.
            # Why: per-column MATCH predicates OR-ed together evaluate NOT inside each
            #      column, so "coffee NOT pour" matched a note whose title has "coffee"
            #      while its body has "pour".
            # Outcome: one column-filtered MATCH applies the exclusion to the whole row;
            #      other queries keep their established per-column matching.
            if re.search(r"\bNOT\b", prepared_text):
                params["text"] = f"{{title content_stems content_snippet}} : ({prepared_text})"
                match_conditions.append("search_index MATCH :text")
            else:
                params["text"] = prepared_text
                match_conditions.append(
                    "(search_index.title MATCH :text OR "
                    "search_index.content_stems MATCH :text OR "
                    "search_index.content_snippet MATCH :text)"
                )

    leading_order_by = ""
    if query.title:
        params["title_text"] = prepare_search_term(query.title.strip(), is_prefix=False)
        match_conditions.append("search_index.title MATCH :title_text")
        # Trigger: title search.
        # Why: bm25 normalizes by the whole row's length, so among notes whose titles
        #   all contain the query the shortest body wins, and the note titled exactly
        #   the query can rank below a longer title (#1956).
        # Outcome: an exact title match (ASCII case-insensitive) sorts first; bm25
        #   orders the rest.
        params["title_exact"] = query.title.strip()
        leading_order_by = "(lower(search_index.title) = lower(:title_exact)) DESC, "

    has_permalink_fts_alternative = False
    if isinstance(query.permalink_match, list):
        alternatives = []
        for index, pattern in enumerate(query.permalink_match):
            name = f"permalink_pattern_{index}"
            permalink_text = pattern.lower().strip()
            params[name] = permalink_text
            if "*" in pattern:
                alternatives.append(f"search_index.permalink GLOB :{name}")
            elif "/" in permalink_text:
                alternatives.append(f"search_index.permalink = :{name}")
            else:
                # MATCH cannot share an outer OR with equality/GLOB. Filter by
                # rowid so alternatives leave the outer text/title ranking intact.
                has_permalink_fts_alternative = True
                params[name] = prepare_search_term(permalink_text, is_prefix=False)
                alternatives.append(
                    "search_index.rowid IN (SELECT rowid FROM search_index "
                    f"WHERE search_index.permalink MATCH :{name})"
                )
        conditions.append(f"({' OR '.join(alternatives)})")
    elif query.permalink_match:
        # GLOB patterns keep their syntax; prepare_search_term would quote the slashes.
        permalink_text = query.permalink_match.lower().strip()
        params["permalink"] = permalink_text
        if "*" in query.permalink_match:
            conditions.append("search_index.permalink GLOB :permalink")
        elif "/" in permalink_text:
            conditions.append("search_index.permalink = :permalink")
        else:
            # A bare name without a path matches through FTS5.
            params["permalink"] = prepare_search_term(permalink_text, is_prefix=False)
            match_conditions.append("search_index.permalink MATCH :permalink")

    if query.metadata_filters:
        parsed_filters = parse_metadata_filters(query.metadata_filters)
        from_clause = "search_index JOIN entity ON search_index.entity_id = entity.id"
        # Frontmatter filters answer for notes only; see
        # metadata_filter_content_type_condition for why every regular file would
        # otherwise satisfy a null predicate.
        conditions.append(metadata_filter_content_type_condition(params))

        for idx, filt in enumerate(parsed_filters):
            path_param = f"meta_path_{idx}"
            extract_expr = None

            if filt.path_parts == ["status"] and "frontmatter_status" in entity_columns:
                extract_expr = "entity.frontmatter_status"
            elif filt.path_parts == ["type"] and "frontmatter_type" in entity_columns:
                extract_expr = "entity.frontmatter_type"
            elif filt.path_parts == ["tags"] and "tags_json" in entity_columns:
                extract_expr = "entity.tags_json"

            if extract_expr is None:
                params[path_param] = build_sqlite_json_path(filt.path_parts)
                extract_expr = f"json_extract(entity.entity_metadata, :{path_param})"

            # json_extract returns SQL NULL both for a missing key and for an explicit
            # JSON null, and the generated frontmatter_* columns are that same
            # json_extract, so IS NULL means "the note carries no value here", the
            # question ``{"owner": None}`` asks. ``= NULL`` is never true.
            if filt.op == "is_null":
                conditions.append(f"{extract_expr} IS NULL")
                continue

            if filt.op == "is_not_null":
                conditions.append(f"{extract_expr} IS NOT NULL")
                continue

            if filt.op == "eq":
                value_param = f"meta_val_{idx}"
                params[value_param] = filt.value
                conditions.append(f"{extract_expr} = :{value_param}")
                continue

            if filt.op == "in":
                placeholders: list[str] = []
                for j, val in enumerate(filt.value):
                    value_param = f"meta_val_{idx}_{j}"
                    params[value_param] = val
                    placeholders.append(f":{value_param}")
                conditions.append(f"{extract_expr} IN ({', '.join(placeholders)})")
                continue

            if filt.op == "contains":
                # Membership walks the original metadata document, not tags_json.
                # The generated column holds json_extract's result, which is plain
                # text for a scalar such as `tags: ""`, and json_each() raises
                # "malformed JSON" on it. json_each(doc, path) treats a scalar as
                # one value and simply finds no match.
                params[path_param] = build_sqlite_json_path(filt.path_parts)
                tag_conditions: list[str] = []
                for j, val in enumerate(filt.value):
                    value_param = f"meta_val_{idx}_{j}"
                    params[value_param] = val
                    # The exact JSON-membership test is the primary path; the
                    # substring patterns only reach values stored as array text.
                    like_condition = metadata_contains_like_condition(
                        extract_expr,
                        val,
                        param_prefix=value_param,
                        params=params,
                    )
                    tag_conditions.append(
                        "("
                        "EXISTS (SELECT 1 FROM json_each(entity.entity_metadata, "
                        f":{path_param}) WHERE value = :{value_param}) "
                        f"OR {like_condition}"
                        ")"
                    )
                conditions.append(" AND ".join(tag_conditions))
                continue

            if filt.op in {"gt", "gte", "lt", "lte", "between"}:
                # Trigger: a numeric bound against a value that is not a number
                #          (frontmatter `version: v13` under `$between [1, 2]`).
                # Why: CAST('v13' AS REAL) is 0.0, so the note would match `$lt 5`.
                # Outcome: comparing the NUMERIC cast with the raw value applies numeric
                #          affinity to the raw value, which converts only a well-formed
                #          number. Anything else stays text, the test is false, and the
                #          value compares as NULL and drops out, as on Postgres.
                compare_expr = (
                    f"CASE WHEN CAST({extract_expr} AS NUMERIC) = {extract_expr} "
                    f"THEN CAST({extract_expr} AS REAL) END"
                    if filt.comparison == "numeric"
                    else extract_expr
                )
                if filt.op == "between":
                    min_param = f"meta_val_{idx}_min"
                    max_param = f"meta_val_{idx}_max"
                    params[min_param] = filt.value[0]
                    params[max_param] = filt.value[1]
                    conditions.append(f"{compare_expr} BETWEEN :{min_param} AND :{max_param}")
                else:
                    value_param = f"meta_val_{idx}"
                    params[value_param] = filt.value
                    operator = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}[filt.op]
                    conditions.append(f"{compare_expr} {operator} :{value_param}")
                continue

    # Trigger: SQLite rejects some Boolean combinations of MATCH predicates,
    # including a word-field OR expression combined with the script channel.
    # Why: each MATCH must be evaluated in an FTS-valid query context.
    # Outcome: keep one outer MATCH for bm25 ranking and intersect the rest by rowid.
    if len(match_conditions) > 1:
        ranked_match, *additional_matches = match_conditions
        conditions.extend(
            f"search_index.rowid IN (SELECT rowid FROM search_index WHERE {match_condition})"
            for match_condition in additional_matches
        )
        match_conditions = [ranked_match]

    # MATCH and BM25 must run together before metadata joins or bare permalink
    # alternatives. SQLite can plan a rowid union outside the MATCH context. Moving only
    # MATCH into a rowid subquery leaves the outer BM25 without match context,
    # yielding zero scores and ordering matching notes by id instead of relevance.
    # OFFSET 0 prevents SQLite from flattening this query back into the outer filters,
    # where per-column OR MATCH predicates cannot retain a valid FTS context.
    if (query.metadata_filters or has_permalink_fts_alternative) and match_conditions:
        # Scope before materialization so unrelated projects do not pay the cost
        # of ranking and projecting every matching note into the derived table.
        scope_where = scope.predicate("search_index.project_id", params)
        match_where = " AND ".join([*match_conditions, scope_where])
        from_clause = (
            "(SELECT search_index.rowid AS rowid, search_index.*, "
            f"{BM25_SCORE_EXPRESSION} AS fts_score "
            f"FROM search_index WHERE {match_where} LIMIT -1 OFFSET 0) AS search_index "
        )
        if query.metadata_filters:
            from_clause += "JOIN entity ON search_index.entity_id = entity.id"
        score_expression = "search_index.fts_score"
    else:
        conditions.extend(match_conditions)

    return CompiledFilter(
        from_clause=from_clause,
        where_clause=" AND ".join(conditions),
        params=params,
        order_by_clause=AFTER_DATE_ORDER_BY if query.after_date else "",
        score_expression=score_expression,
        leading_order_by=leading_order_by,
    )


# --- Execution ---


class SQLiteFts:
    """Run FTS5 statements for any scope in one database.

    Holds the one piece of live schema state compilation needs: the entity table's
    columns, read once per instance so generated frontmatter columns are used when the
    database has them.
    """

    def __init__(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self._session_maker = session_maker
        self._entity_columns: frozenset[str] | None = None

    async def _entity_column_names(self) -> frozenset[str]:
        if self._entity_columns is None:
            async with db.scoped_session(self._session_maker) as session:
                # table_info omits generated columns; table_xinfo lists them.
                result = await session.execute(text("PRAGMA table_xinfo(entity)"))
                self._entity_columns = frozenset(row[1] for row in result.fetchall())
        return self._entity_columns

    async def search(
        self,
        scope: ProjectScope,
        query: PreparedSearchQuery,
        *,
        limit: int,
        offset: int,
        allow_relaxed: bool = False,
        session: AsyncSession | None = None,
        candidate_keys: Sequence[SearchIndexKey] | None = None,
        trace: SearchTraceCollector | None = None,
        with_text: bool = True,
        rank_relaxed_by_coverage: bool = False,
    ) -> list[SearchIndexRow]:
        """Run one FTS5 page.

        ``allow_relaxed=True`` retries a zero-result strict multi-word query with
        OR-joined content terms. Only the hybrid path opts in: its FTS branch otherwise
        contributes nothing for question-form queries. Service-level FTS searches keep
        their own conservative fallback.
        """
        search_text = query.search_text
        # Generated frontmatter columns are read only when a metadata filter needs them.
        entity_columns = (
            await self._entity_column_names() if query.metadata_filters else frozenset()
        )
        compiled = compile_fts_filter(
            scope, query, entity_columns=entity_columns, candidate_keys=candidate_keys
        )
        params = compiled.params
        params["limit"] = limit
        params["offset"] = offset
        text_columns = (
            capped_snippet_columns("search_index")
            if with_text
            else snippet_length_columns("search_index")
        )
        relaxed_search_text = search_text
        if search_text and "script_text" in params:
            relaxed_search_text = analyze_script_query(search_text.strip()).word_text

        # The id tie-break makes equal-score rows keep one order at every LIMIT, as
        # Postgres does: a page, or a fixed rerank prefix read from a larger window,
        # is then the same rows a smaller query returns.
        def page_statement(*, by_coverage: bool) -> str:
            order = "score * relaxed_coverage" if by_coverage else "score"
            return f"""{RELAXED_MATCHES_CTE if by_coverage else ""}
            SELECT{RELAXED_COVERAGE_COLUMN if by_coverage else ""}{_result_columns(text_columns)},
                {compiled.score_expression} as score
            FROM {compiled.from_clause}
            WHERE {compiled.where_clause}
            ORDER BY {compiled.leading_order_by}{order} ASC {compiled.order_by_clause},
                search_index.id ASC
            LIMIT :limit
            OFFSET :offset
        """

        sql = page_statement(by_coverage=False)
        logger.trace(f"Search {sql} params: {params}")
        fts_started_at = time.perf_counter() if trace is not None else None

        async def run_search(active_session: AsyncSession):
            result = await active_session.execute(text(sql), params)
            rows = result.fetchall()
            relaxed_fallback_used = False
            # Trigger: multi-word natural-language query matched nothing under the
            # default all-terms-AND semantics.
            # Why: questions ("when did X do Y") rarely have every word in one
            # document; without relaxation the FTS half of hybrid search contributes
            # zero candidates and ranking degrades to vector-only. Script text has no
            # word boundaries, so only tokens the user separated with whitespace relax.
            # Outcome: one retry with OR-joined prefix terms and OR-joined script token
            # groups; bm25 still ranks multi-term matches first.
            retry = allow_relaxed and not rows
            relaxed = (
                relaxed_fts_text(relaxed_search_text) if retry and params.get("text") else None
            )
            relaxed_script = relaxed_script_fts_text(search_text) if retry and search_text else None
            if relaxed or relaxed_script:
                relaxed_fallback_used = True
                if relaxed:
                    params["text"] = (
                        f"{SQLITE_WORD_COLUMNS}: ({relaxed})"
                        if "script_text" in params
                        else relaxed
                    )
                if relaxed_script:
                    params["script_text"] = relaxed_script
                if rank_relaxed_by_coverage:
                    word_terms = relaxed_fts_terms(relaxed_search_text) if relaxed else []
                    script_grams = relaxed_script_grams(search_text) if relaxed_script else []
                    params["relaxed_terms"] = json.dumps(
                        [f"{SQLITE_WORD_COLUMNS}: ({term})" for term in word_terms]
                        + [f'script_ngrams: "{gram}"' for gram in script_grams]
                    )
                logger.debug(
                    "Strict SQLite FTS returned 0 results; retrying relaxed FTS query "
                    f"strict='{search_text}' relaxed='{relaxed}' relaxed_script='{relaxed_script}'"
                )
                with logfire.span(
                    "search.relaxed_fts_retry",
                    backend="sqlite",
                    token_count=len(relaxed_query_words(search_text) or ()),
                    limit=limit,
                    offset=offset,
                ):
                    result = await active_session.execute(
                        text(page_statement(by_coverage=rank_relaxed_by_coverage)), params
                    )
                    rows = result.fetchall()
            return rows, relaxed_fallback_used

        try:
            if session is not None:
                rows, relaxed_fallback_used = await run_search(session)
            else:
                async with db.scoped_session(self._session_maker) as owned_session:
                    rows, relaxed_fallback_used = await run_search(owned_session)
        except Exception as e:
            # An FTS5 syntax error answers with no rows rather than failing the request.
            if is_fts5_syntax_error(e):  # pragma: no cover
                logger.warning(f"FTS5 syntax error for search term: {search_text}, error: {e}")
                if trace is not None:
                    trace.fts = build_fts_page_stage(
                        [],
                        relaxed_fallback_used=False,
                        fts_ms=(
                            (time.perf_counter() - fts_started_at) * 1000
                            if fts_started_at is not None
                            else None
                        ),
                    )
                return []
            logger.error(f"Database error during search: {e}")
            raise

        results = [SearchIndexRow.from_mapping(row._asdict()) for row in rows]
        if trace is not None:
            trace.fts = build_fts_page_stage(
                [((row.type, row.id), row.score or 0.0) for row in results],
                relaxed_fallback_used=relaxed_fallback_used,
                fts_ms=(
                    (time.perf_counter() - fts_started_at) * 1000
                    if fts_started_at is not None
                    else None
                ),
            )

        logger.trace(f"Found {len(results)} search results")
        for r in results:
            logger.trace(
                f"Search result: project_id: {r.project_id} type:{r.type} title: {r.title} permalink: {r.permalink} score: {r.score}"
            )
        return results

    async def row_filter(
        self, scope: ProjectScope, query: PreparedSearchQuery
    ) -> tuple[str, dict[str, Any]]:
        """Return the query's structured filters as a subquery over search rows."""
        if query.search_text:
            raise ValueError("A row filter applies structured filters only; it takes no text.")
        entity_columns = (
            await self._entity_column_names() if query.metadata_filters else frozenset()
        )
        compiled = compile_fts_filter(scope, query, entity_columns=entity_columns)
        sql = (
            "SELECT search_index.project_id, search_index.type, search_index.id "
            f"FROM {compiled.from_clause} WHERE {compiled.where_clause}"
        )
        return sql, compiled.params

    async def admitted_keys(
        self,
        scope: ProjectScope,
        query: PreparedSearchQuery,
        candidate_keys: Sequence[SearchIndexKey],
    ) -> set[SearchIndexKey]:
        """Return which of ``candidate_keys`` the query admits, reading keys only."""
        entity_columns = (
            await self._entity_column_names() if query.metadata_filters else frozenset()
        )
        compiled = compile_fts_filter(
            scope, query, entity_columns=entity_columns, candidate_keys=candidate_keys
        )
        sql = (
            "SELECT search_index.type, search_index.id "
            f"FROM {compiled.from_clause} WHERE {compiled.where_clause}"
        )
        async with db.scoped_session(self._session_maker) as session:
            result = await session.execute(text(sql), compiled.params)
            return {(row.type, row.id) for row in result.fetchall()}
