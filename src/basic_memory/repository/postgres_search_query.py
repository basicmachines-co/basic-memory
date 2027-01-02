"""PostgreSQL tsquery preparation and execution.

Term preparation and filter compilation are pure functions over a ``ProjectScope`` and
a ``PreparedSearchQuery``. ``PostgresFts`` runs the compiled statement and owns
tsquery's failure semantics. Nothing here initializes or mutates an index.
"""

import json
import re
import time
from collections.abc import Sequence
from typing import Any

import logfire
from loguru import logger
from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from basic_memory import db
from basic_memory.repository.metadata_filters import parse_metadata_filters
from basic_memory.repository.script_ngrams import (
    ScriptExpression,
    ScriptExpressionOperator,
    ScriptExpressionPart,
    ScriptPhrase,
    WordOperand,
    analyze_script_query,
)
from basic_memory.repository.search_filters import (
    AFTER_DATE_ORDER_BY,
    POSTGRES_FILTER_DIALECT,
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
    relaxation_word_tokens,
    relaxed_query_words,
    relaxed_script_token_groups,
)
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.search_trace import SearchTraceCollector, build_fts_page_stage

_TSQUERY_OPERAND_PATTERN = re.compile(r"'(?:''|[^'])*'(?::\*)?|[^\s&|!()]+")
_TSQUERY_WORD_PATTERN = re.compile(r"[^\W_]+(?:'[^\W_]+)?", re.UNICODE)
_QUOTED_QUERY_PATTERN = re.compile(r'"([^"]*)"')
_MAX_INDEXED_OPERANDS = 128
_BOOLEAN_WORDS = frozenset({"AND", "OR", "NOT"})
_TSQUERY_METACHARACTERS = frozenset("&|!:<>")
# tsquery special characters that must not reach the parser as text.
_TSQUERY_SPECIAL_CHARS = ("&", "|", "!", "(", ")", ":")
# A frontmatter value written as a number: the literals SQLite's numeric affinity
# accepts, so a numeric metadata filter admits the same notes on both backends.
# Interpolated into SQL, so it must stay free of quotes and colons.
NUMERIC_TEXT_PATTERN = r"^\s*[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?\s*$"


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


# to_tsquery('english', ...) eliminates the stopwords of PostgreSQL's compiled-in Snowball
# english stop list. The per-operand split of a mixed script expression needs the same list
# to predict which word operands vanish. Mirrored from tsearch_data/english.stop.
_ENGLISH_STOPWORDS: frozenset[str] = frozenset(
    (
        "i me my myself we our ours ourselves you your yours yourself yourselves "
        "he him his himself she her hers herself it its itself they them their theirs "
        "themselves what which who whom this that these those am is are was were be been "
        "being have has had having do does did doing a an the and but if or because as "
        "until while of at by for with about against between into through during before "
        "after above below to from up down in out on off over under again further then "
        "once here there when where why how all any both each few more most other some "
        "such no nor not only own same so than too very s t can will just don should now"
    ).split()
)


def _tsquery_vanishes(tsquery: str) -> bool:
    """True when to_tsquery('english', tsquery) eliminates every lexeme.

    An operand whose lexemes are all stopwords reduces to an empty tsquery, which @@
    never matches. Detection mirrors the fixed english stop list rather than probing
    the database, because compilation only builds SQL text.
    """
    operands = _tsquery_operands(tsquery)
    # to_tsquery lexes "the." as the stopword "the" and eliminates it, but the
    # representative keeps the sentence punctuation and would miss the stop list.
    # Strip edge punctuation the way prepare_single_term does so the check sees the
    # same lexeme; an interior-punctuation compound such as "the-of" keeps its own
    # lexemes and never vanishes.
    return bool(operands) and all(
        representative.strip("?!.,;").lower() in _ENGLISH_STOPWORDS
        for _operand, representative in operands
    )


def _tsquery_operands(processed_text: str) -> list[tuple[str, str]]:
    """Return unique (query operand, representative text) pairs in source order."""
    operands: dict[str, str] = {}
    for operand in _TSQUERY_OPERAND_PATTERN.findall(processed_text):
        representative = operand.removesuffix(":*")
        if representative.startswith("'") and representative.endswith("'"):
            representative = representative[1:-1].replace("''", "'")
            operands.setdefault(operand, representative)
            continue

        # An unquoted apostrophe is invalid tsquery syntax. Keep the literal word for
        # the synthetic document, but quote and escape its probe so a strict syntax
        # failure can proceed to the relaxed retry.
        if "'" in representative:
            escaped = "'{}'".format(representative.replace("'", "''"))
            safe_operand = f"{escaped}:*" if operand.endswith(":*") else escaped
            operands.setdefault(safe_operand, representative)
            continue

        # PostgreSQL legitimately parses punctuation inside operands such as
        # ``v0.13.0b2:*`` and ``auth-service:*``. Preserve those bytes so the
        # synthetic document is tokenized the same way as the original note.
        if "<" not in representative and ">" not in representative:
            operands.setdefault(operand, representative)
            continue

        # A malformed strict operand (for example ``foo<bar:*``) must not poison the
        # later relaxed retry. Split punctuation into the same safe word pieces that
        # PostgreSQL will lex, while the original full tsquery still determines
        # whether the strict attempt raises and falls back.
        is_prefix = operand.endswith(":*")
        words = _TSQUERY_WORD_PATTERN.findall(representative)
        for word in words or [representative]:
            escaped_word = "'{}'".format(word.replace("'", "''")) if "'" in word else word
            safe_operand = f"{escaped_word}:*" if is_prefix else escaped_word
            operands.setdefault(safe_operand, word)
    return list(operands.items())


def _render_tsquery_words(
    text_value: str,
    *,
    operator: str,
    is_prefix: bool,
    drop_boolean_words: bool = False,
) -> str:
    """Render user text as complete, individually escaped tsquery operands."""
    words = relaxation_word_tokens(text_value)
    if drop_boolean_words:
        words = [word for word in words if word.upper() not in _BOOLEAN_WORDS]
    if not words:
        return "NOSPECIALCHARS:*"

    operands: list[str] = []
    for word in words:
        escaped_word = "'{}'".format(word.replace("'", "''")) if "'" in word else word
        operands.append(f"{escaped_word}:*" if is_prefix else escaped_word)
    return operator.join(operands)


def _render_boolean_operand(operand: str) -> str:
    """Preserve safe structured text while escaping tsquery syntax bytes."""
    if "'" not in operand and not any(char in _TSQUERY_METACHARACTERS for char in operand):
        return operand
    return _render_tsquery_words(operand, operator=" & ", is_prefix=False)


def _has_valid_boolean_shape(expression: str) -> bool:
    """Reject incomplete operator structure before it reaches strict ``to_tsquery``."""
    depth = 0
    for char in expression:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return False
    if depth:
        return False

    stripped = expression.strip()
    if not stripped or stripped[0] in "&|" or stripped[-1] in "&|!":
        return False
    return not any(
        re.search(pattern, stripped)
        for pattern in (
            r"[&|]\s*[&|]",
            r"!\s*[&|)]",
            r"\(\s*[&|)]",
            r"[&|!(]\s*\)",
        )
    )


def exact_tsquery_text(tsquery_text: str) -> str:
    """The same tsquery with every prefix marker removed, for ranking only.

    ts_rank scores a multi-term AND query by the distance between operands, but for a
    prefix operand it keeps only the last lexeme the operand matched. A note holding
    a longer word that starts with a query term (project-tracker for ``project:*``)
    then scores as if the term occurred once, far from the others (#1981). Ranking the
    exact form too gives such notes the proximity score of the words actually typed;
    matching still uses the prefix query.
    """
    return tsquery_text.replace(":*", "")


def prepare_single_term(term: str, is_prefix: bool = True) -> str:
    """Prepare one search term with no Boolean operators.

    Multi-word queries become ``word1 & word2``; ``is_prefix`` adds the ``:*``
    suffix; tsquery special characters are removed.
    """
    if not term or not term.strip():
        return term

    term = term.strip()

    # A wildcard on a single token converts to the tsquery prefix operator. A
    # multi-word query handles each word's wildcard below: converting the whole
    # string would leave words without a "&" between them ("foo cache:*"), which
    # to_tsquery rejects, so the search silently returned nothing.
    if "*" in term and not any(c.isspace() for c in term):
        return term.replace("*", ":*")

    cleaned_term = term
    for char in _TSQUERY_SPECIAL_CHARS:
        cleaned_term = cleaned_term.replace(char, " ")

    if " " in cleaned_term:
        # Strip sentence punctuation from word edges so question-form queries
        # produce clean lexemes (parity with SQLite FTS5 prep). The tsquery tokenizer
        # ignores this punctuation anyway; leaving it only risks syntax errors.
        words = [w.strip("?!.,;") for w in cleaned_term.split()]
        # A trailing "*" asks for a prefix match on that word; a "*" anywhere else is
        # not tsquery syntax and is dropped.
        prepared_words = []
        for word in words:
            wildcard = word.endswith("*")
            word = word.replace("*", "")
            if not word:
                continue
            prepared_words.append(f"{word}:*" if is_prefix or wildcard else word)
        if not prepared_words:
            # Only special characters remained; emit a term that cannot error.
            return "NOSPECIALCHARS:*"
        return " & ".join(prepared_words)

    # Single word: strip edge punctuation and guard the now-empty case so a bare
    # ":*" never reaches tsquery.
    cleaned_term = cleaned_term.strip().strip("?!.,;")
    if not cleaned_term:
        return "NOSPECIALCHARS:*"
    if is_prefix:
        return f"{cleaned_term}:*"
    return cleaned_term


def prepare_boolean_query(query: str) -> str:
    """Convert a Boolean query to tsquery operators (``&``, ``|``, ``!``).

    Examples: ``coffee AND brewing`` -> ``coffee & brewing``;
    ``(pour OR french) AND press`` -> ``(pour | french) & press``;
    ``coffee NOT decaf`` -> ``coffee & !decaf``.
    """
    # PostgreSQL's strict to_tsquery grammar does not accept web-style double quotes.
    # Convert complete quoted groups first so operator-looking words inside them
    # remain text and every word becomes a complete operand.
    quoted_phrases: dict[str, str] = {}

    def replace_quoted_phrase(match: re.Match[str]) -> str:
        phrase = _render_tsquery_words(match.group(1), operator=" & ", is_prefix=False)
        placeholder = f"BMQUOTEDPHRASE{len(quoted_phrases)}"
        while placeholder in query:
            placeholder += "X"
        quoted_phrases[placeholder] = f"({phrase})"
        # Surround the placeholder so quotes adjacent to plain text become explicit
        # operands instead of restoring into ``word(group)``.
        return f" {placeholder} "

    result = _QUOTED_QUERY_PATTERN.sub(replace_quoted_phrase, query)
    if '"' in result:
        # An unmatched quote is user text, not a reason to abort the database
        # transaction. Boolean-looking words lose their operator role here.
        return _render_tsquery_words(query, operator=" & ", is_prefix=True, drop_boolean_words=True)

    # Boolean syntax is the only structure retained from user input. A
    # whitespace-delimited operand still needs explicit conjunctions, but PostgreSQL
    # must tokenize structured single operands such as ``auth-service`` and
    # ``config.json`` exactly as it did before quoted query normalization.
    normalized_parts: list[str] = []
    operator_pattern = r"((?<![^\s()])(?:AND|OR|NOT)(?![^\s()])|[()])"
    for part in re.split(operator_pattern, result):
        stripped_part = part.strip()
        if not stripped_part:
            continue
        if stripped_part in _BOOLEAN_WORDS or stripped_part in {"(", ")"}:
            normalized_parts.append(stripped_part)
            continue
        if stripped_part in quoted_phrases:
            normalized_parts.append(stripped_part)
            continue
        if any(character.isspace() for character in stripped_part):
            normalized_parts.append(
                _render_tsquery_words(stripped_part, operator=" & ", is_prefix=False)
            )
            continue
        normalized_parts.append(_render_boolean_operand(stripped_part))

    # Convert operators from the parsed sequence so ``A NOT B`` does not depend on
    # the final character of A. Structured operands such as C++ may end in
    # punctuation but still require the conjunction before NOT.
    tsquery_parts: list[str] = []
    for part in normalized_parts:
        if part == "AND":
            tsquery_parts.append("&")
            continue
        if part == "OR":
            tsquery_parts.append("|")
            continue
        if part == "NOT":
            if tsquery_parts and tsquery_parts[-1] not in {"&", "|", "!", "("}:
                tsquery_parts.append("&")
            tsquery_parts.append("!")
            continue
        # Quotes are replaced before parentheses are tokenized, so adjacent groups
        # can arrive as separate operands without an explicit AND. PostgreSQL
        # requires that conjunction between an operand or closed group and the next
        # operand or opening group.
        if part != ")" and tsquery_parts and tsquery_parts[-1] not in {"&", "|", "!", "("}:
            tsquery_parts.append("&")
        tsquery_parts.append(part)
    result = " ".join(tsquery_parts)

    # Attach negation to its operand after structural conversion.
    result = re.sub(r"!\s+", "!", result)
    result = re.sub(r"\(\s+", "(", result)
    result = re.sub(r"\s+\)", ")", result)

    if not _has_valid_boolean_shape(result):
        # Keep the searchable words from malformed Boolean input while removing the
        # operators that made its structure incomplete.
        return _render_tsquery_words(query, operator=" & ", is_prefix=True, drop_boolean_words=True)

    # A multi-digit placeholder contains shorter numeric placeholders as prefixes,
    # so restore longest names first to keep each token atomic.
    for placeholder in sorted(quoted_phrases, key=len, reverse=True):
        result = result.replace(placeholder, quoted_phrases[placeholder])

    return result


def prepare_search_term(term: str, is_prefix: bool = True) -> str:
    """Prepare user text as a tsquery.

    Boolean operators convert to tsquery form, prefix matching uses ``:*``, and
    terms are sanitized so they cannot raise tsquery syntax errors.
    """
    if '"' in term or any(op in f" {term} " for op in (" AND ", " OR ", " NOT ")):
        return prepare_boolean_query(term)
    return prepare_single_term(term, is_prefix)


def _relaxed_tsquery_term(word: str) -> str:
    """Render one relaxed word as a tsquery-safe prefix expression.

    Mirrors the SQLite renderer: a word token can contain an apostrophe, and tsquery
    reads that as lexeme-quoting syntax rather than text. Quoting the lexeme and
    doubling any interior quote keeps it literal.
    """
    if "'" in word:
        return "'{}':*".format(word.replace("'", "''"))
    return f"{word}:*"


def relaxed_tsquery_text(search_text: str | None) -> str | None:
    """OR-relaxed tsquery expression for a failed strict query, or None."""
    words = relaxed_query_words(search_text)
    if not words:
        return None
    return " | ".join(_relaxed_tsquery_term(word) for word in words)


def is_tsquery_syntax_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return (
        "syntax error in tsquery" in msg
        or "invalid input syntax for type tsquery" in msg
        or "no operand in tsquery" in msg
        or "no operator in tsquery" in msg
    )


# --- Filter compilation ---


def document_fts_vector_sql(
    processed_texts: Sequence[str], params: dict[str, Any], *, indexed_operands: bool = False
) -> str:
    """Build a query-sized vector representing lexemes found anywhere in one item."""
    operands: dict[str, str] = {}
    for processed_text in processed_texts:
        for operand, representative in _tsquery_operands(processed_text):
            operands.setdefault(operand, representative)

    present_lexemes: list[str] = []
    for index, (operand, representative) in enumerate(operands.items()):
        operand_param = f"text_operand_{index}"
        representative_param = f"text_representative_{index}"
        params[operand_param] = operand
        params[representative_param] = representative
        if indexed_operands:
            present_lexemes.append(
                f"CASE WHEN fts_candidate.operand_{index} THEN :{representative_param} ELSE '' END"
            )
            continue
        present_lexemes.append(
            "CASE WHEN (search_index.textsearchable_index_col "
            f"@@ to_tsquery('english', :{operand_param}) OR EXISTS ("
            "SELECT 1 FROM search_index_fts_chunks AS operand_chunk "
            "WHERE operand_chunk.project_id = search_index.project_id "
            "AND operand_chunk.search_index_id = search_index.id "
            "AND operand_chunk.search_index_type = search_index.type "
            "AND operand_chunk.textsearchable_index_col "
            f"@@ to_tsquery('english', :{operand_param}))) "
            f"THEN :{representative_param} ELSE '' END"
        )

    if not present_lexemes:
        return "search_index.textsearchable_index_col"

    # The synthesized text contains at most the query operands, never the note body.
    # This preserves document-wide Boolean semantics without recreating an
    # unbounded vector.
    lexeme_array = f"ARRAY[{', '.join(present_lexemes)}]"
    return f"to_tsvector('english', array_to_string({lexeme_array}, ' '))"


def _word_operand_from_clause(
    scope: ProjectScope, params: dict[str, Any], operands: Sequence[str]
) -> str:
    """Find document-wide operand presence through GIN, without detoasting each candidate.

    Each operand contributes document keys from the parent and chunk indexes. Grouping
    those keys preserves cross-chunk AND/NOT semantics and operand order for ranking.
    Unindexable negation additionally admits every scoped row, including documents with
    none of the operands, just like the ordinary candidate path.
    """
    scans: list[str] = []
    presence: list[str] = []
    for index, operand in enumerate(operands):
        params[f"text_operand_{index}"] = operand
        for table, id_column, type_column in (
            ("search_index", "id", "type"),
            ("search_index_fts_chunks", "search_index_id", "search_index_type"),
        ):
            scans.append(
                f"SELECT project_id, {id_column} AS id, {type_column} AS type, "
                f"{index} AS operand FROM {table} "
                f"WHERE {scope.predicate('project_id', params)} "
                f"AND textsearchable_index_col @@ to_tsquery('english', :text_operand_{index})"
            )
        presence.append(f"bool_or(operand = {index}) AS operand_{index}")
    scans.append(
        "SELECT project_id, id, type, -1 AS operand FROM search_index "
        f"WHERE {scope.predicate('project_id', params)} "
        "AND querytree(to_tsquery('english', :text)) = 'T'"
    )
    return (
        "search_index JOIN (SELECT project_id, id, type, "
        f"{', '.join(presence)} FROM ({' UNION ALL '.join(scans)}) AS operand_matches "
        "GROUP BY project_id, id, type) AS fts_candidate "
        "ON fts_candidate.project_id = search_index.project_id "
        "AND fts_candidate.id = search_index.id AND fts_candidate.type = search_index.type"
    )


def _word_candidate_from_clause(scope: ProjectScope, params: dict[str, Any]) -> str:
    """Join search rows to the GIN-indexed candidates for the word channel.

    Trigger: PostgreSQL can extract a required-positive query tree.
    Why: OR-ing its operands is a safe indexed superset even when terms live in
    different chunks. Pure or optional negation returns ``T`` and must retain all
    scoped rows for correct semantics.
    Outcome: ordinary and required-positive NOT queries use both GIN indexes; only
    genuinely unindexable negation scans the scope.
    """
    parent_scope = scope.predicate("candidate_parent.project_id", params)
    chunk_scope = scope.predicate("candidate_chunk.project_id", params)
    all_scope = scope.predicate("candidate_all.project_id", params)
    return f"""
        search_index JOIN (
            SELECT
                candidate_parent.project_id,
                candidate_parent.id,
                candidate_parent.type
            FROM search_index AS candidate_parent
            WHERE {parent_scope}
              AND querytree(to_tsquery('english', :text)) <> 'T'
              AND candidate_parent.textsearchable_index_col
                  @@ to_tsquery('english', :text_candidate)
            UNION
            SELECT
                candidate_chunk.project_id,
                candidate_chunk.search_index_id AS id,
                candidate_chunk.search_index_type AS type
            FROM search_index_fts_chunks AS candidate_chunk
            WHERE {chunk_scope}
              AND querytree(to_tsquery('english', :text)) <> 'T'
              AND candidate_chunk.textsearchable_index_col
                  @@ to_tsquery('english', :text_candidate)
            UNION
            SELECT
                candidate_all.project_id,
                candidate_all.id,
                candidate_all.type
            FROM search_index AS candidate_all
            WHERE {all_scope}
              AND querytree(to_tsquery('english', :text)) = 'T'
        ) AS fts_candidate
          ON fts_candidate.project_id = search_index.project_id
         AND fts_candidate.id = search_index.id
         AND fts_candidate.type = search_index.type
    """


def _script_candidate_from_clause(
    scope: ProjectScope,
    params: dict[str, Any],
    *,
    word_operand_candidates: bool = False,
    unindexable_negation: bool = False,
) -> str:
    """Join search rows to the GIN-indexed candidates for the script channel.

    Trigger: a query contains script grams, with or without word terms.
    Why: a candidate has to hold at least one queried phrase, while an English word
    clause can reduce to an empty tsquery after dictionary processing.
    Outcome: start from the parent and child script GIN indexes, then apply every
    word and script predicate.

    ``word_operand_candidates`` also admits rows holding any lexeme of any word operand
    of a parsed expression (``:word_candidate_text`` is their OR). Its NOT is binary, so
    every matching row holds at least one positive operand from one of the two channels.
    The candidates scan lexemes individually because an operand's conjunction can span
    chunks: requiring it whole in one parent or chunk vector would drop the row before
    the document-wide predicate can establish the match.

    ``unindexable_negation`` additionally admits every scoped row: a negation left
    without a positive operand by stopword elimination matches rows holding none of
    the operands, which no GIN scan can enumerate (the ordinary word path reads the
    same shape from ``querytree``).
    """
    parent_scope = scope.predicate("script_parent.project_id", params)
    chunk_scope = scope.predicate("script_candidate.project_id", params)
    word_candidates = ""
    if word_operand_candidates:
        word_parent_scope = scope.predicate("word_parent.project_id", params)
        word_chunk_scope = scope.predicate("word_candidate.project_id", params)
        word_candidates = f"""
            UNION
            SELECT
                word_parent.project_id,
                word_parent.id,
                word_parent.type
            FROM search_index AS word_parent
            WHERE {word_parent_scope}
              AND word_parent.textsearchable_index_col
                  @@ to_tsquery('english', :word_candidate_text)
            UNION
            SELECT
                word_candidate.project_id,
                word_candidate.search_index_id AS id,
                word_candidate.search_index_type AS type
            FROM search_index_fts_chunks AS word_candidate
            WHERE {word_chunk_scope}
              AND word_candidate.textsearchable_index_col
                  @@ to_tsquery('english', :word_candidate_text)"""
    negation_candidates = ""
    if unindexable_negation:
        all_scope = scope.predicate("negation_all.project_id", params)
        negation_candidates = f"""
            UNION
            SELECT
                negation_all.project_id,
                negation_all.id,
                negation_all.type
            FROM search_index AS negation_all
            WHERE {all_scope}"""
    return f"""
        search_index JOIN (
            SELECT
                script_parent.project_id,
                script_parent.id,
                script_parent.type
            FROM search_index AS script_parent
            WHERE {parent_scope}
              AND script_parent.script_ngrams_index_col
                  @@ to_tsquery('simple', :script_candidate_text)
            UNION
            SELECT
                script_candidate.project_id,
                script_candidate.search_index_id AS id,
                script_candidate.search_index_type AS type
            FROM search_index_fts_chunks AS script_candidate
            WHERE {chunk_scope}
              AND script_candidate.script_ngrams_index_col
                  @@ to_tsquery('simple', :script_candidate_text){word_candidates}{negation_candidates}
        ) AS fts_candidate
          ON fts_candidate.project_id = search_index.project_id
         AND fts_candidate.id = search_index.id
         AND fts_candidate.type = search_index.type
    """


# SQL renders the parsed operators of a script expression.
_SCRIPT_EXPRESSION_SQL_TOKENS: dict[ScriptExpressionOperator, str] = {
    ScriptExpressionOperator.AND: "AND",
    ScriptExpressionOperator.OR: "OR",
    # The parser only accepts binary NOT, and FTS5's NOT already means "and not", so
    # the conjunction is part of this operator's spelling rather than a separate token.
    ScriptExpressionOperator.NOT: "AND NOT",
    ScriptExpressionOperator.LPAREN: "(",
    ScriptExpressionOperator.RPAREN: ")",
}


def _has_unary_not(expression: ScriptExpression) -> bool:
    """True when stopword elimination left a NOT without a left operand.

    A unary NOT matches rows holding no positive operand, which no GIN candidate scan
    can enumerate, so the candidate set must admit every scoped row.
    """
    follows_operand = False
    for part in expression:
        if isinstance(part, ScriptExpressionOperator):
            if part is ScriptExpressionOperator.NOT and not follows_operand:
                return True
            follows_operand = part is ScriptExpressionOperator.RPAREN
        else:
            follows_operand = True
    return False


def _drop_vanished_word_operands(
    expression: ScriptExpression, vanished: set[WordOperand]
) -> ScriptExpression:
    """Drop word operands whose tsquery eliminates to nothing.

    to_tsquery removes a stopword operand from the Boolean structure: ``fat & the``
    parses as ``fat``, ``the | fat`` as ``fat``, and ``the NOT fat`` as ``!fat``.
    Mirror that elimination before the per-operand conditions are composed, or the
    operand's always-false empty tsquery would suppress the whole expression.
    """
    return tuple(_simplify_level(list(expression), vanished))


def _simplify_level(
    tokens: list[ScriptExpressionPart], vanished: set[WordOperand]
) -> list[ScriptExpressionPart]:
    # Resolve nested groups first; an empty group acts as a vanished operand.
    units: list[ScriptExpressionPart | list[ScriptExpressionPart] | None] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token is ScriptExpressionOperator.LPAREN:
            depth = 1
            end = index + 1
            while depth:
                if tokens[end] is ScriptExpressionOperator.LPAREN:
                    depth += 1
                elif tokens[end] is ScriptExpressionOperator.RPAREN:
                    depth -= 1
                end += 1
            group = _simplify_level(tokens[index + 1 : end - 1], vanished)
            if not group:
                units.append(None)
            elif len(group) == 1:
                units.append(group[0])
            else:
                units.append(group)
            index = end
        elif isinstance(token, ScriptExpressionOperator):
            units.append(token)
            index += 1
        else:
            units.append(None if token in vanished else token)
            index += 1
    # Split into OR clauses and simplify each chain on its own: to_tsquery binds &
    # tighter than |, so elimination never crosses an OR.
    clauses: list[list[ScriptExpressionPart | list[ScriptExpressionPart] | None]] = [[]]
    for unit in units:
        if unit is ScriptExpressionOperator.OR:
            clauses.append([])
        else:
            clauses[-1].append(unit)
    result: list[ScriptExpressionPart] = []
    for clause in clauses:
        simplified = _simplify_clause(clause)
        if not simplified:
            continue
        if result:
            result.append(ScriptExpressionOperator.OR)
        for unit in simplified:
            if isinstance(unit, list):
                result.append(ScriptExpressionOperator.LPAREN)
                result.extend(unit)
                result.append(ScriptExpressionOperator.RPAREN)
            else:
                result.append(unit)
    return result


def _simplify_clause(
    clause: list[ScriptExpressionPart | list[ScriptExpressionPart] | None],
) -> list[ScriptExpressionPart | list[ScriptExpressionPart]]:
    """Drop vanished operands from one AND/NOT chain.

    A vanished operand takes its operator with it, except as the leftmost operand of
    NOT: ``the NOT x`` keeps the negation on x, matching to_tsquery's ``!x``.
    """
    head_index = next(
        (index for index in range(0, len(clause), 2) if clause[index] is not None), None
    )
    if head_index is None:
        return []
    head = clause[head_index]
    assert head is not None
    result: list[ScriptExpressionPart | list[ScriptExpressionPart]] = []
    if head_index and clause[head_index - 1] is ScriptExpressionOperator.NOT:
        result.append(ScriptExpressionOperator.NOT)
    result.append(head)
    index = head_index + 1
    while index < len(clause):
        operator, operand = clause[index], clause[index + 1]
        if operand is not None:
            assert operator is not None
            result.extend((operator, operand))
        index += 2
    return result


def _script_expression_condition(
    expression: ScriptExpression, condition_by_operand: dict[ScriptPhrase | WordOperand, str]
) -> str:
    """Combine the per-operand presence conditions into one Boolean predicate.

    Trigger: the whole query parsed as script and word operands joined by operators.
    Why: each operand is tested against the note's parent and chunk indexes, so a
      negation applies to the whole note. One tsquery tested against a single row would
      read an excluded run that only lives in a later chunk as absent.
    Outcome: SQL AND/OR/NOT over the same presence tests the plain script path uses.
      A NOT left without a left operand by stopword elimination renders as SQL's
      unary NOT, which binds tighter than AND just like the binary spelling.
    """
    rendered: list[str] = []
    follows_operand = False
    for part in expression:
        if isinstance(part, ScriptExpressionOperator):
            if part is ScriptExpressionOperator.NOT and not follows_operand:
                rendered.append("NOT")
            else:
                rendered.append(_SCRIPT_EXPRESSION_SQL_TOKENS[part])
            follows_operand = part is ScriptExpressionOperator.RPAREN
        else:
            rendered.append(condition_by_operand[part])
            follows_operand = True
    return " ".join(rendered)


def compile_fts_filter(
    scope: ProjectScope,
    query: PreparedSearchQuery,
    *,
    allow_relaxed: bool = False,
    relaxed_script: bool = False,
    candidate_keys: Sequence[SearchIndexKey] | None = None,
) -> CompiledFilter:
    """Compile Postgres FTS FROM/WHERE/score shared by search and count.

    ``allow_relaxed`` widens the indexed candidate set to the relaxed query's
    operands too, so the strict statement and its relaxed retry read the same rows.
    ``relaxed_script`` compiles the retry's script predicate: OR between the query's
    whitespace-delimited script tokens instead of AND across every script phrase.
    """
    script_token_groups = relaxed_script_token_groups(query.search_text) if relaxed_script else None
    if relaxed_script and script_token_groups is None:
        raise ValueError(
            f"Query {query.search_text!r} has no script tokens eligible for relaxed matching."
        )
    params: dict[str, Any] = {}
    shared_conditions = shared_filter_conditions(
        scope, params, dialect=POSTGRES_FILTER_DIALECT, query=query, candidate_keys=candidate_keys
    )
    conditions: list[str] = []
    from_clause = "search_index"
    document_vector: str | None = None
    indexed_document_vector: str | None = None
    script_tsqueries: list[str] = []
    search_text = query.search_text

    # Wildcard-only and blank text add no text condition: every row matches.
    if search_text and search_text.strip() not in ("", "*"):
        script_query = analyze_script_query(search_text.strip())
        word_operands = (
            tuple(
                dict.fromkeys(
                    part for part in script_query.expression if isinstance(part, WordOperand)
                )
            )
            if script_query.expression is not None
            else ()
        )
        condition_by_word: dict[WordOperand, str] = {}
        vanished_words: set[WordOperand] = set()
        if word_operands:
            # Trigger: a parsed expression names Latin words next to script operands.
            # Why: each word operand needs its own document-wide presence test, so OR and
            #   NOT combine it with the script operands instead of with one word clause.
            # Outcome: ``:text`` is the OR of the word operands, which builds the
            #   query-sized document vector and ranks the word channel; the expression
            #   below tests each operand against that vector.
            word_tsqueries = [prepare_boolean_query(operand.text) for operand in word_operands]
            processed_text = " | ".join(f"({tsquery})" for tsquery in word_tsqueries)
            params["text"] = processed_text
            params["text_exact"] = exact_tsquery_text(processed_text)
            document_vector = document_fts_vector_sql([processed_text], params)
            for index, (operand, tsquery) in enumerate(
                zip(word_operands, word_tsqueries, strict=True)
            ):
                params[f"word_text_{index}"] = tsquery
                condition_by_word[operand] = (
                    f"({document_vector} @@ to_tsquery('english', :word_text_{index}))"
                )
            # Trigger: an operand is all stopwords, so to_tsquery eliminates it.
            # Why: tested on its own, its empty tsquery is always false and would
            #   suppress the whole expression; to_tsquery drops it from the structure.
            # Outcome: the expression condition skips the operand like one tsquery
            #   would; candidates still admit rows holding any remaining lexeme.
            vanished_words = {
                operand
                for operand, tsquery in zip(word_operands, word_tsqueries, strict=True)
                if _tsquery_vanishes(tsquery)
            }
            # Candidates scan lexemes individually, the way the word-only path builds
            # its superset: an operand's conjunction can span chunks, so requiring it
            # whole in one vector would drop rows the document-wide predicate matches.
            params["word_candidate_text"] = " | ".join(
                dict.fromkeys(
                    candidate
                    for tsquery in word_tsqueries
                    for candidate, _representative in _tsquery_operands(tsquery)
                )
            )
        if script_query.word_text:
            processed_text = prepare_search_term(script_query.word_text)
            params["text"] = processed_text
            params["text_exact"] = exact_tsquery_text(processed_text)
            probe_texts = [processed_text]
            if allow_relaxed:
                relaxed_text = relaxed_tsquery_text(script_query.word_text)
                if relaxed_text:
                    probe_texts.append(relaxed_text)

            candidate_operands: dict[str, None] = {}
            for probe_text in probe_texts:
                for operand, _representative in _tsquery_operands(probe_text):
                    candidate_operands.setdefault(operand, None)
            if candidate_operands:
                params["text_candidate"] = " | ".join(candidate_operands)
                from_clause = _word_candidate_from_clause(scope, params)
            # Trigger: a word query with 1 to 128 operands and no script grams.
            # Why: the single-vector path tests each candidate with a correlated
            #   EXISTS into the chunk table per operand, and repeats that expression
            #   in the filter and twice in the score. Even a one-word query paid for
            #   three chunk probes per candidate row, and for planning them.
            # Outcome: operand presence comes from GIN scans of the parent and chunk
            #   indexes, and the query-sized vector is built once per row inside the
            #   fenced subquery. It tests the same columns with the same operands, so
            #   matches and scores are unchanged.
            # Each indexed operand adds a projected column and two UNION branches.
            # Bound query width well below PostgreSQL's 1664-column limit; longer
            # pasted queries and mixed-script queries keep the single-vector path.
            if (
                1 <= len(candidate_operands) <= _MAX_INDEXED_OPERANDS
                and not script_query.gram_phrases
            ):
                from_clause = _word_operand_from_clause(scope, params, list(candidate_operands))
                indexed_document_vector = document_fts_vector_sql(
                    probe_texts, params, indexed_operands=True
                )
                document_vector = "search_index.document_fts_vector"
            else:
                document_vector = document_fts_vector_sql(probe_texts, params)
            word_condition = f"{document_vector} @@ to_tsquery('english', :text)"
            if script_query.gram_phrases:
                # Trigger: PostgreSQL's English dictionary removes every word term.
                # Why: an empty word query must not suppress a required script match.
                # Outcome: only mixed queries treat the empty word channel as neutral;
                # word-only stopword queries retain their established empty result.
                word_condition = f"(numnode(to_tsquery('english', :text)) = 0 OR {word_condition})"
            conditions.append(word_condition)

        if script_query.gram_phrases:
            script_tsqueries = [
                " <-> ".join(f"'{gram}'" for gram in phrase) for phrase in script_query.gram_phrases
            ]
            for index, script_tsquery in enumerate(script_tsqueries):
                params[f"script_text_{index}"] = script_tsquery
            params["script_candidate_text"] = " | ".join(
                f"({script_tsquery})" for script_tsquery in script_tsqueries
            )
            expression = script_query.expression
            if expression is not None and vanished_words:
                expression = _drop_vanished_word_operands(expression, vanished_words)
            from_clause = _script_candidate_from_clause(
                scope,
                params,
                word_operand_candidates=bool(word_operands),
                unindexable_negation=expression is not None and _has_unary_not(expression),
            )
            script_conditions = [
                "(search_index.script_ngrams_index_col "
                f"@@ to_tsquery('simple', :script_text_{index}) OR EXISTS ("
                "SELECT 1 FROM search_index_fts_chunks AS script_chunk "
                "WHERE script_chunk.project_id = search_index.project_id "
                "AND script_chunk.search_index_id = search_index.id "
                "AND script_chunk.search_index_type = search_index.type "
                "AND script_chunk.script_ngrams_index_col "
                f"@@ to_tsquery('simple', :script_text_{index})))"
                for index in range(len(script_tsqueries))
            ]
            condition_by_phrase = dict(
                zip(script_query.gram_phrases, script_conditions, strict=True)
            )
            # Trigger: the hybrid retry after a strict miss (``relaxed_script``).
            # Why: script text has no word boundaries, so only tokens the user separated
            #   with whitespace may widen recall. Runs split by punctuation inside one
            #   token stay required together.
            # Outcome: OR between token groups and AND within each group. The strict
            #   statement keeps its AND across every phrase.
            if script_token_groups is not None:
                group_conditions = [
                    " AND ".join(condition_by_phrase[phrase] for phrase in group)
                    for group in script_token_groups
                ]
                conditions.append(
                    f"({' OR '.join(f'({condition})' for condition in group_conditions)})"
                )
            elif expression is not None:
                # Trigger: the whole query parsed as script and word operands joined by
                #   operators.
                # Why: the token-group AND would require every operand, so an OR or NOT
                #   would silently narrow to the wrong row set.
                # Outcome: the expression keeps its own structure over per-operand
                #   presence tests; ranking still reads each phrase's ``script_text_i``.
                condition_by_operand: dict[ScriptPhrase | WordOperand, str] = {
                    **condition_by_phrase,
                    **condition_by_word,
                }
                conditions.append(
                    f"({_script_expression_condition(expression, condition_by_operand)})"
                )
            else:
                conditions.extend(script_conditions)

    # --- Fence the text candidates (#1791) ---
    # Trigger: a GIN candidate join narrows the rows text conditions must check.
    # Why: the planner estimates one row from the candidate UNION, so it applied the
    #   text conditions, a per-operand EXISTS into the chunk table, to every row in
    #   scope before joining the candidates. On an 8k-note project that was about
    #   17k chunk probes and 700k buffer touches per query.
    # Outcome: OFFSET 0 keeps the joined candidates, already narrowed by the cheap
    #   scope, type and key filters, as their own subquery, so the text conditions
    #   run only on the candidates. The alias keeps every later reference to
    #   ``search_index`` unchanged.
    candidate_join = from_clause != "search_index"
    if candidate_join:
        projection = "search_index.*"
        if indexed_document_vector is not None:
            projection += f", {indexed_document_vector} AS document_fts_vector"
        from_clause = (
            f"(SELECT {projection} FROM {from_clause} "
            f"WHERE {' AND '.join(shared_conditions)} OFFSET 0) AS search_index"
        )
    else:
        conditions = [*shared_conditions, *conditions]

    leading_order_by = ""
    if query.title:
        params["title_text"] = prepare_search_term(query.title.strip(), is_prefix=False)
        conditions.append(
            "to_tsvector('english', search_index.title) @@ to_tsquery('english', :title_text)"
        )
        # A title-only search has no rank, so without this key matching notes come
        # back in id order; an exact title match sorts first, as on SQLite (#1956).
        params["title_exact"] = query.title.strip()
        leading_order_by = "(lower(search_index.title) = lower(:title_exact)) DESC, "

    if isinstance(query.permalink_match, list):
        alternatives = []
        for index, pattern in enumerate(query.permalink_match):
            name = f"permalink_pattern_{index}"
            permalink_text = pattern.lower().strip()
            if "*" in pattern:
                params[name] = permalink_text.replace("*", "%")
                alternatives.append(f"search_index.permalink LIKE :{name}")
            else:
                params[name] = permalink_text
                alternatives.append(f"search_index.permalink = :{name}")
        conditions.append(f"({' OR '.join(alternatives)})")
    elif query.permalink_match:
        permalink_text = query.permalink_match.lower().strip()
        if "*" in query.permalink_match:
            # ``*`` becomes the LIKE wildcard.
            params["permalink"] = permalink_text.replace("*", "%")
            conditions.append("search_index.permalink LIKE :permalink")
        else:
            params["permalink"] = permalink_text
            conditions.append("search_index.permalink = :permalink")

    # Structured metadata filters use jsonb_extract_path_text() / jsonb_extract_path()
    # with parameterized path parts instead of #>> / #> with interpolated paths.
    if query.metadata_filters:
        parsed_filters = parse_metadata_filters(query.metadata_filters)
        from_clause = f"{from_clause} JOIN entity ON search_index.entity_id = entity.id"
        # Frontmatter filters answer for notes only; see
        # metadata_filter_content_type_condition for why every regular file would
        # otherwise satisfy a null predicate.
        conditions.append(metadata_filter_content_type_condition(params))
        metadata_expr = "entity.entity_metadata::jsonb"

        for idx, filt in enumerate(parsed_filters):
            path_param_names: list[str] = []
            for j, part in enumerate(filt.path_parts):
                path_param = f"meta_path_{idx}_{j}"
                params[path_param] = part
                path_param_names.append(f":{path_param}")
            path_args = ", ".join(path_param_names)
            text_expr = f"jsonb_extract_path_text({metadata_expr}, {path_args})"
            json_expr = f"jsonb_extract_path({metadata_expr}, {path_args})"

            # jsonb_extract_path_text returns SQL NULL both for a missing key and for
            # an explicit JSON null, the same two cases SQLite's json_extract
            # collapses, so the dialects answer ``{"owner": None}`` row for row.
            # ``= NULL`` is never true.
            if filt.op == "is_null":
                conditions.append(f"{text_expr} IS NULL")
                continue

            if filt.op == "is_not_null":
                conditions.append(f"{text_expr} IS NOT NULL")
                continue

            if filt.op == "eq":
                value_param = f"meta_val_{idx}"
                params[value_param] = filt.value
                conditions.append(f"{text_expr} = :{value_param}")
                continue

            if filt.op == "in":
                placeholders: list[str] = []
                for j, val in enumerate(filt.value):
                    value_param = f"meta_val_{idx}_{j}"
                    params[value_param] = val
                    placeholders.append(f":{value_param}")
                conditions.append(f"{text_expr} IN ({', '.join(placeholders)})")
                continue

            if filt.op == "contains":
                base_param = f"meta_val_{idx}"
                tag_conditions: list[str] = []
                # Every requested value must be present.
                for j, val in enumerate(filt.value):
                    tag_param = f"{base_param}_{j}"
                    params[tag_param] = json.dumps([val])
                    # The exact JSONB containment test is the primary path; the
                    # substring patterns only reach values stored as array text.
                    like_condition = metadata_contains_like_condition(
                        text_expr,
                        val,
                        param_prefix=tag_param,
                        params=params,
                    )
                    tag_conditions.append(
                        f"({json_expr} @> CAST(:{tag_param} AS jsonb) OR {like_condition})"
                    )
                conditions.append(" AND ".join(tag_conditions))
                continue

            if filt.op in {"gt", "gte", "lt", "lte", "between"}:
                # Trigger: a numeric bound against a value that is not a number
                #          (frontmatter `version: v13` under `$between [1, 2]`).
                # Why: a bare ::double precision cast raises on the first such note
                #      and fails the whole query.
                # Outcome: only values written as a number are cast; anything else
                #          compares as NULL and drops out, as on SQLite.
                compare_expr = (
                    f"CASE WHEN {text_expr} ~ '{NUMERIC_TEXT_PATTERN}' "
                    f"THEN ({text_expr})::double precision END"
                    if filt.comparison == "numeric"
                    else text_expr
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

    # ts_rank per channel. With no text search there is no rank, so the score is 0.
    # Each channel ranks the prefix query and its exact form and keeps the better one;
    # see exact_tsquery_text.
    score_parts: list[str] = []
    if document_vector is not None:
        score_parts.append(
            "GREATEST("
            f"ts_rank({document_vector}, to_tsquery('english', :text)), "
            f"ts_rank({document_vector}, to_tsquery('english', :text_exact)), "
            "ts_rank(search_index.textsearchable_index_col, to_tsquery('english', :text)), "
            "ts_rank(search_index.textsearchable_index_col, "
            "to_tsquery('english', :text_exact)), "
            "COALESCE((SELECT MAX(GREATEST("
            "ts_rank(fts_chunk.textsearchable_index_col, to_tsquery('english', :text)), "
            "ts_rank(fts_chunk.textsearchable_index_col, to_tsquery('english', :text_exact)))) "
            "FROM search_index_fts_chunks AS fts_chunk "
            "WHERE fts_chunk.project_id = search_index.project_id "
            "AND fts_chunk.search_index_id = search_index.id "
            "AND fts_chunk.search_index_type = search_index.type "
            "AND fts_chunk.textsearchable_index_col "
            "@@ to_tsquery('english', :text)), 0))"
        )
    score_parts.extend(
        "GREATEST("
        "ts_rank(search_index.script_ngrams_index_col, "
        f"to_tsquery('simple', :script_text_{index})), "
        "COALESCE((SELECT MAX(ts_rank(script_rank.script_ngrams_index_col, "
        f"to_tsquery('simple', :script_text_{index}))) "
        "FROM search_index_fts_chunks AS script_rank "
        "WHERE script_rank.project_id = search_index.project_id "
        "AND script_rank.search_index_id = search_index.id "
        "AND script_rank.search_index_type = search_index.type "
        "AND script_rank.script_ngrams_index_col "
        f"@@ to_tsquery('simple', :script_text_{index})), 0))"
        for index in range(len(script_tsqueries))
    )
    # Trigger: the search names a title.
    # Why: a title-only search had no rank and reported 0.000 for every hit, which an
    #      agent can read as "no real match"; SQLite ranks titles with bm25 (#1983).
    # Outcome: the title match is ranked like any other channel; the exact title still
    #          sorts first through leading_order_by.
    if query.title:
        score_parts.append(
            "ts_rank(to_tsvector('english', search_index.title), "
            "to_tsquery('english', :title_text))"
        )
    # Each condition above is required, so every query component contributes to
    # relevance. Taking only the strongest rank would make additional script runs
    # invisible.
    score_expression = " + ".join(score_parts) if score_parts else "0"

    return CompiledFilter(
        from_clause=from_clause,
        where_clause=" AND ".join(conditions),
        params=params,
        order_by_clause=AFTER_DATE_ORDER_BY if query.after_date else "",
        score_expression=score_expression,
        leading_order_by=leading_order_by,
        prefer_index_scans=candidate_join,
    )


# --- Execution ---


async def execute_fts_statement(
    session: AsyncSession,
    statement: str,
    params: dict[str, Any],
    *,
    prefer_index_scans: bool,
    use_savepoint: bool,
    restore_planner_setting: bool,
) -> Sequence[Row[Any]]:
    """Run one FTS statement and fetch its rows, steering text candidates to GIN (#1791).

    Trigger: the statement joins GIN text candidates (``prefer_index_scans``).
    Why: chunk ``tsvector``s live in TOAST, which the planner does not cost. It priced
      a sequential scan of ``search_index_fts_chunks`` at the heap's size and chose it
      over the GIN index, then detoasted every chunk to test it: 375 MB per query on
      a 95k-chunk project. A GIN bitmap reads only matching rows and never detoasts;
      it won at every selectivity measured, even with all chunks matching (921
      buffers against 481k).
    Outcome: sequential scans are off for this statement only. On a caller's session
      (``restore_planner_setting``) the prior value is read first and restored after the
      statement, before any savepoint is released, so the caller's later statements plan
      normally; a rolled-back savepoint reverts the setting on its own. On a session FTS
      opened for this search nothing runs after the statement, so the read and the
      restore are skipped and the setting ends with that session's transaction.
    """

    async def run() -> Sequence[Row[Any]]:
        if not prefer_index_scans:
            return (await session.execute(text(statement), params)).fetchall()
        previous = None
        if restore_planner_setting:
            previous = (
                await session.execute(text("SELECT current_setting('enable_seqscan')"))
            ).scalar_one()
        await session.execute(text("SELECT set_config('enable_seqscan', 'off', true)"))
        rows = (await session.execute(text(statement), params)).fetchall()
        if not restore_planner_setting:
            return rows
        await session.execute(
            text("SELECT set_config('enable_seqscan', :previous, true)"),
            {"previous": previous},
        )
        return rows

    if use_savepoint:
        async with session.begin_nested():
            return await run()
    return await run()


class PostgresFts:
    """Run tsquery statements for any scope in one database."""

    def __init__(self, session_maker: async_sessionmaker[AsyncSession]) -> None:
        self._session_maker = session_maker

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
    ) -> list[SearchIndexRow]:
        """Run one tsquery page, retrying a malformed or empty strict query relaxed."""
        search_text = query.search_text
        compiled = compile_fts_filter(
            scope, query, allow_relaxed=allow_relaxed, candidate_keys=candidate_keys
        )
        params = compiled.params
        params["limit"] = limit
        params["offset"] = offset
        text_columns = (
            capped_snippet_columns("search_index")
            if with_text
            else snippet_length_columns("search_index")
        )

        def page_statement(fts_filter: CompiledFilter) -> str:
            # Trigger: rows tie on score, for example every row of a negated query.
            # Why: an entity, an observation and a relation can share one numeric id, and
            #   rows from two projects can share an id and type, so id alone left their
            #   order to the plan. A different plan could reorder them, and OFFSET pages
            #   could repeat or skip a row.
            # Outcome: the full search_index key (id, type, project_id) ends the sort,
            #   so tied rows always come back in one order.
            return f"""
            SELECT{_result_columns(text_columns)},
                {fts_filter.score_expression} as score
            FROM {fts_filter.from_clause}
            WHERE {fts_filter.where_clause}
            ORDER BY {fts_filter.leading_order_by}score DESC {fts_filter.order_by_clause},
                search_index.id ASC, search_index.type ASC, search_index.project_id ASC
            LIMIT :limit
            OFFSET :offset
        """

        sql = page_statement(compiled)
        logger.trace(f"Search {sql} params: {params}")
        fts_started_at = time.perf_counter() if trace is not None else None

        use_savepoint = session is not None or allow_relaxed

        async def execute_rows(
            active_session: AsyncSession, fts_filter: CompiledFilter, query_params: dict[str, Any]
        ) -> Sequence[Row[Any]]:
            # PostgreSQL leaves a transaction unusable after invalid tsquery syntax.
            # Scope retryable or caller-owned attempts to a savepoint so a relaxed
            # retry, and any caller continuing to use its session, starts healthy.
            return await execute_fts_statement(
                active_session,
                page_statement(fts_filter),
                query_params,
                prefer_index_scans=fts_filter.prefer_index_scans,
                use_savepoint=use_savepoint,
                restore_planner_setting=session is not None,
            )

        async def run_search(active_session: AsyncSession):
            relaxed_search_text = (
                analyze_script_query(search_text.strip()).word_text
                if search_text and "script_text_0" in params
                else search_text
            )
            relaxed = (
                relaxed_tsquery_text(relaxed_search_text)
                if allow_relaxed and params.get("text")
                else None
            )
            relaxed_script = allow_relaxed and relaxed_script_token_groups(search_text) is not None
            strict_syntax_error = False
            relaxed_fallback_used = False
            try:
                rows = await execute_rows(active_session, compiled, params)
            except Exception as exc:
                # A syntax error comes from the strict word text. Only a relaxed word
                # query replaces that text, so without one a retry would fail the same way.
                if not (is_tsquery_syntax_error(exc) and relaxed):
                    raise
                strict_syntax_error = True
                rows = []

            # Trigger: multi-word natural-language query matched nothing under the
            # default all-terms-AND tsquery semantics, or its punctuation produced
            # invalid strict tsquery syntax.
            # Why: questions rarely have every word in one document; without
            # relaxation the FTS half of hybrid search contributes zero candidates.
            # The relaxed renderer also tokenizes punctuation safely. Script text has
            # no word boundaries, so only tokens the user separated with whitespace relax.
            # Outcome: one retry with OR-joined prefix lexemes and, for script tokens,
            # a recompiled OR-of-groups predicate; ts_rank still ranks multi-term
            # matches first. The strict statement itself is unchanged.
            if (relaxed or relaxed_script) and not rows:
                relaxed_fallback_used = True
                retry_reason = "invalid syntax" if strict_syntax_error else "0 results"
                logger.debug(
                    f"Strict Postgres FTS returned {retry_reason}; retrying relaxed FTS query "
                    f"strict='{search_text}' relaxed='{relaxed}' relaxed_script='{relaxed_script}'"
                )
                with logfire.span(
                    "search.relaxed_fts_retry",
                    backend="postgres",
                    reason="syntax_error" if strict_syntax_error else "empty_result",
                    token_count=len(relaxed_query_words(search_text) or ()),
                    limit=limit,
                    offset=offset,
                ):
                    retry_filter = (
                        compile_fts_filter(
                            scope,
                            query,
                            allow_relaxed=True,
                            relaxed_script=True,
                            candidate_keys=candidate_keys,
                        )
                        if relaxed_script
                        else compiled
                    )
                    retry_params = {**retry_filter.params, "limit": limit, "offset": offset}
                    if relaxed:
                        retry_params["text"] = relaxed
                        retry_params["text_exact"] = exact_tsquery_text(relaxed)
                    rows = await execute_rows(active_session, retry_filter, retry_params)
            return rows, relaxed_fallback_used

        try:
            if session is not None:
                rows, relaxed_fallback_used = await run_search(session)
            else:
                async with db.scoped_session(self._session_maker) as owned_session:
                    rows, relaxed_fallback_used = await run_search(owned_session)
        except Exception as e:
            if is_tsquery_syntax_error(e):
                logger.warning(f"tsquery syntax error for search term: {search_text}, error: {e}")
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
        compiled = compile_fts_filter(scope, query)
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
        compiled = compile_fts_filter(scope, query, candidate_keys=candidate_keys)
        sql = (
            "SELECT search_index.type, search_index.id "
            f"FROM {compiled.from_clause} WHERE {compiled.where_clause}"
        )
        async with db.scoped_session(self._session_maker) as session:
            result = await session.execute(text(sql), compiled.params)
            return {(row.type, row.id) for row in result.fetchall()}
