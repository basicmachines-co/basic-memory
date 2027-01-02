"""Application-owned lexical analysis for scripts without reliable word boundaries."""

import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum


_SCRIPT_BOUNDARY = "bm_script_boundary"

# Ordered grams of one script run, matched as an adjacent phrase.
type ScriptPhrase = tuple[str, ...]
# The phrases of one whitespace-delimited query token. Punctuation inside a token splits
# it into several runs, and all of them stay required together.
type ScriptTokenGroup = tuple[ScriptPhrase, ...]


class ScriptExpressionOperator(StrEnum):
    """One operator of a parsed script Boolean query."""

    AND = "AND"
    OR = "OR"
    NOT = "NOT"
    LPAREN = "("
    RPAREN = ")"


@dataclass(frozen=True, slots=True)
class WordOperand:
    """One operand of a script Boolean query that holds no script text, such as ``OpenAI``.

    The backends match it with their own word syntax, the way a Boolean query of only such
    words already matches it.
    """

    text: str


# A parsed script expression in source order: operand phrases, word operands, and the
# operators that join them. Both backends read NOT above AND above OR, so the order carries
# the grouping.
type ScriptExpressionPart = ScriptPhrase | WordOperand | ScriptExpressionOperator
type ScriptExpression = tuple[ScriptExpressionPart, ...]


@dataclass(frozen=True, slots=True)
class ScriptQuery:
    """The word-oriented and script-oriented parts of one user query."""

    word_text: str | None
    gram_phrases: tuple[ScriptPhrase, ...]
    # Set only when the whole query parsed as script and word operands joined by Boolean
    # operators, with at least one script operand.
    expression: ScriptExpression | None = None


# Inclusive codepoint ranges for scripts that are written without reliable word boundaries.
_SCRIPT_SEARCH_RANGES: tuple[tuple[int, int], ...] = (
    (0x1100, 0x11FF),  # Hangul Jamo
    (0x0E00, 0x0EFF),  # Thai and Lao
    (0x0F00, 0x0FFF),  # Tibetan
    (0x1000, 0x109F),  # Myanmar
    (0x1780, 0x17FF),  # Khmer
    (0x19E0, 0x19FF),  # Khmer symbols
    (0x3005, 0x3007),  # Ideographic iteration, closing, and zero marks
    (0x3021, 0x3029),  # Hangzhou numerals
    (0x3031, 0x3035),  # Vertical kana repeat marks
    (0x3038, 0x303B),  # Hangzhou tens and vertical iteration mark
    (0x3040, 0x30FF),  # Hiragana and Katakana
    (0x3100, 0x318F),  # Bopomofo and Hangul compatibility Jamo
    (0x31A0, 0x31BF),  # Bopomofo extended
    (0x31F0, 0x31FF),  # Katakana phonetic extensions
    (0x3400, 0x4DBF),  # CJK unified ideographs extension A
    (0x4E00, 0x9FFF),  # CJK unified ideographs
    (0xA960, 0xA97F),  # Hangul Jamo extended A
    (0xA9E0, 0xA9FF),  # Myanmar extended B
    (0xAA60, 0xAA7F),  # Myanmar extended A
    (0xAC00, 0xD7AF),  # Hangul syllables
    (0xD7B0, 0xD7FF),  # Hangul Jamo extended B
    (0xF900, 0xFAFF),  # CJK compatibility ideographs
    (0x1AFF0, 0x1AFFF),  # Katakana extended B
    (0x1B000, 0x1B16F),  # Kana supplements and extensions
    (0x20000, 0x2FFFF),  # Supplementary CJK ideographs
    (0x30000, 0x323AF),  # CJK unified ideographs extensions G-H
)

# Constraint: indexing runs on the event loop for every note edit, so classifying text one
# Python character at a time stalls every other request in the process on large notes.
# A compiled character class lets the regex engine skip non-script text in C.
_SCRIPT_CHARACTER_CLASS = "".join(
    f"\\U{lower:08x}-\\U{upper:08x}" for lower, upper in _SCRIPT_SEARCH_RANGES
)
_SCRIPT_CHARACTER = re.compile(f"[{_SCRIPT_CHARACTER_CLASS}]")
# Join controls shape neighboring script characters without introducing a searchable unit.
_JOIN_CONTROLS = "\u200c\u200d"
_SCRIPT_RUN_BODY = re.compile(f"[{_SCRIPT_CHARACTER_CLASS}{_JOIN_CONTROLS}]+")
_COMBINING_MARK_CATEGORIES = frozenset({"Mn", "Mc", "Me"})

# Scripts the English-only default reranker cannot read. The script-search ranges above
# already cover CJK, Hangul, Thai, Lao, Tibetan, Myanmar, and Khmer; these add the
# alphabetic and abjad scripts that tokenize normally but still read as foreign text.
_NON_LATIN_RANGES: tuple[tuple[int, int], ...] = (
    *_SCRIPT_SEARCH_RANGES,
    (0x0370, 0x03FF),  # Greek
    (0x1F00, 0x1FFF),  # Greek extended
    (0x0400, 0x04FF),  # Cyrillic
    (0x0500, 0x052F),  # Cyrillic supplement
    (0x0530, 0x058F),  # Armenian
    (0x0590, 0x05FF),  # Hebrew
    (0x0600, 0x06FF),  # Arabic
    (0x0750, 0x077F),  # Arabic supplement
    (0x08A0, 0x08FF),  # Arabic extended-A
    (0x0900, 0x097F),  # Devanagari
    (0x0980, 0x09FF),  # Bengali
    (0x0A00, 0x0A7F),  # Gurmukhi
    (0x0A80, 0x0AFF),  # Gujarati
    (0x0B00, 0x0B7F),  # Oriya
    (0x0B80, 0x0BFF),  # Tamil
    (0x0C00, 0x0C7F),  # Telugu
    (0x0C80, 0x0CFF),  # Kannada
    (0x0D00, 0x0D7F),  # Malayalam
)
_NON_LATIN_CHARACTER = re.compile(
    "[{}]".format("".join(f"\\U{lower:08x}-\\U{upper:08x}" for lower, upper in _NON_LATIN_RANGES))
)


def is_script_search_character(character: str) -> bool:
    return _SCRIPT_CHARACTER.match(character) is not None


def contains_non_latin_text(text: str) -> bool:
    """Whether text holds a character from a script outside Latin.

    Named for the reranker guard (#8970 §5): the default cross-encoder is English-only,
    so it must not reorder the candidates of a Cyrillic, CJK, or Arabic query. Accented
    Latin stays Latin on purpose — ``café`` and ``ñ`` are English-model vocabulary, and
    reranking them is still useful.
    """
    return _NON_LATIN_CHARACTER.search(text) is not None


def script_runs(text: str) -> tuple[tuple[str, ...], ...]:
    """Return normalized script runs as grapheme-like searchable units."""
    normalized = unicodedata.normalize("NFKC", text)
    text_length = len(normalized)
    runs: list[tuple[str, ...]] = []

    # Characters outside a run never contribute a unit, so jump straight to each run start.
    run_start = _SCRIPT_CHARACTER.search(normalized)
    while run_start is not None:
        current: list[str] = []
        position = run_start.start()
        while position < text_length:
            # Consume script characters and join controls in one regex step. A combining mark
            # inside that span still attaches to the previous unit, as it does after the span.
            body = _SCRIPT_RUN_BODY.match(normalized, position)
            if body is not None:
                for character in body.group():
                    if character in _JOIN_CONTROLS:
                        continue
                    if current and unicodedata.category(character) in _COMBINING_MARK_CATEGORIES:
                        current[-1] += character
                    else:
                        current.append(character)
                position = body.end()
                continue

            # A combining mark outside the script ranges extends the run, for example a Latin
            # accent after a Thai consonant. Any other character closes the run.
            if unicodedata.category(normalized[position]) not in _COMBINING_MARK_CATEGORIES:
                break
            current[-1] += normalized[position]
            position += 1

        runs.append(tuple(current))
        run_start = _SCRIPT_CHARACTER.search(normalized, position)
    return tuple(runs)


def script_run_grams(run: tuple[str, ...]) -> tuple[str, ...]:
    """Use bigrams for context and retain a searchable single-character run."""
    if len(run) == 1:
        return run
    return tuple(first + second for first, second in zip(run, run[1:], strict=False))


def build_script_ngrams(*texts: str | None) -> str:
    """Build portable index text without depending on a database tokenizer."""
    gram_runs: list[str] = []
    for text in texts:
        if not text:
            continue
        for run in script_runs(text):
            # Unigrams make a single-character query searchable inside a longer run. Keeping
            # bigrams together after them preserves ordered phrase matching for longer queries.
            index_terms = run if len(run) == 1 else (*run, *script_run_grams(run))
            gram_runs.append(" ".join(index_terms))
    return f" {_SCRIPT_BOUNDARY} ".join(gram_runs)


def script_ngram_inputs(
    title: str | None,
    content_stems: str | None,
    content_snippet: str | None = None,
) -> tuple[str | None, ...]:
    """Select row fields for script_ngrams without double-indexing content_snippet.

    SQLite passes ``content_snippet`` alongside ``content_stems`` so CJK text beyond
    the 6,000-character ``content_stems`` cap remains searchable. When ``content_snippet``
    is already contained in ``content_stems``, omit the duplicate. When ``content_stems``
    ends with a truncated prefix of ``content_snippet`` starting at a whitespace or start
    boundary, retain only the non-overlapping prefix of ``content_stems`` plus the full
    ``content_snippet`` so runs spanning the truncation boundary remain intact and no
    script run in ``content_stems`` is ever split mid-run.
    """
    if not content_snippet:
        return (title, content_stems)
    if not content_stems:
        return (title, content_snippet)
    if content_snippet in content_stems:
        return (title, content_stems)
    if content_stems in content_snippet:
        return (title, content_snippet)

    first_char = content_snippet[0]
    last_char = content_stems[-1]
    stems_len = len(content_stems)
    pos = max(0, stems_len - len(content_snippet))
    overlap_start = content_stems.find(first_char, pos)
    while overlap_start != -1:
        if (
            (overlap_start == 0 or content_stems[overlap_start - 1].isspace())
            and content_snippet[stems_len - overlap_start - 1] == last_char
            and content_snippet.startswith(content_stems[overlap_start:])
        ):
            return (title, content_stems[:overlap_start], content_snippet)
        overlap_start = content_stems.find(first_char, overlap_start + 1)

    return (title, content_stems, content_snippet)


_EXPRESSION_OPERATORS: dict[str, ScriptExpressionOperator] = {
    "AND": ScriptExpressionOperator.AND,
    "OR": ScriptExpressionOperator.OR,
    "NOT": ScriptExpressionOperator.NOT,
}


def _expression_tokens(text: str) -> list[str]:
    """Split an expression into parentheses and whitespace-delimited operands."""
    tokens: list[str] = []
    position = 0
    text_length = len(text)
    while position < text_length:
        character = text[position]
        if character.isspace():
            position += 1
        elif character in "()":
            tokens.append(character)
            position += 1
        else:
            end = position
            while end < text_length and not text[end].isspace() and text[end] not in "()":
                end += 1
            tokens.append(text[position:end])
            position = end
    return tokens


def _expression_operand(token: str) -> ScriptPhrase | WordOperand | None:
    """The ordered grams of a one-run script operand, a word operand, or None.

    Quoting exists to keep a script phrase on the substring path, so it must wrap one
    unspaced run. An unquoted operand with no script text and at least one letter or digit
    is a word operand. Anything else keeps the established word path for the whole query:
    a token holding both Latin and script text, punctuation-split runs, wildcards on script
    text, quoted word text, and operands carrying join controls, whose normalized form is
    not the text the index stores.
    """
    if '"' not in token and not _SCRIPT_CHARACTER.search(unicodedata.normalize("NFKC", token)):
        return WordOperand(token) if any(character.isalnum() for character in token) else None
    if '"' in token:
        if token.count('"') != 2 or not token.startswith('"') or not token.endswith('"'):
            return None
        token = token[1:-1]
        if not token:
            return None
    normalized = unicodedata.normalize("NFKC", token)
    if any(control in normalized for control in _JOIN_CONTROLS):
        return None
    runs = script_runs(normalized)
    if len(runs) != 1 or "".join(runs[0]) != normalized:
        return None
    return script_run_grams(runs[0])


def _expression_phrases(expression: ScriptExpression) -> tuple[ScriptPhrase, ...]:
    """The distinct script operand phrases of an expression, in source order."""
    return tuple(dict.fromkeys(part for part in expression if isinstance(part, tuple)))


def parse_script_expression(text: str) -> ScriptExpression | None:
    """Parse a script Boolean expression, or None when it is not unambiguous.

    Accepted: whitespace-delimited ``AND``, ``OR``, binary ``NOT``, parentheses, operands
    that are exactly one script run, optionally quoted, and word operands such as
    ``OpenAI``, as long as at least one operand is script text. Everything else stays on
    the existing word path, where the backend's own Boolean parser owns it: expressions
    of only word operands, tokens holding both Latin and script text, adjacent operands
    without an operator, unary or trailing operators, unbalanced grouping, and operands
    spanning more than one unspaced run.
    """
    parts: list[ScriptExpressionPart] = []
    depth = 0
    expects_operand = True
    for token in _expression_tokens(text):
        if token in _EXPRESSION_OPERATORS:
            operator = _EXPRESSION_OPERATORS[token]
            # Trigger: an operator where an operand belongs.
            # Why: a parsed expression is always AND/OR/binary-NOT, and FTS5
            #   rejects its binary "AND NOT" spelling as a syntax error.
            # Outcome: "A AND NOT B" becomes the binary "A NOT B"; a leading NOT or any
            #   other misplaced operator rejects the expression.
            if expects_operand:
                if operator is not ScriptExpressionOperator.NOT or (
                    not parts or parts[-1] is not ScriptExpressionOperator.AND
                ):
                    return None
                parts.pop()
            parts.append(operator)
            expects_operand = True
            continue
        if token == "(":
            if not expects_operand:
                return None
            depth += 1
            parts.append(ScriptExpressionOperator.LPAREN)
            continue
        if token == ")":
            # A closed group needs an operand before it and an open group to close.
            if expects_operand or not depth:
                return None
            depth -= 1
            parts.append(ScriptExpressionOperator.RPAREN)
            expects_operand = False
            continue
        if not expects_operand:
            return None
        phrase = _expression_operand(token)
        if phrase is None:
            return None
        parts.append(phrase)
        expects_operand = False
    if expects_operand or depth:
        return None
    # Trigger: every operand is a word operand.
    # Why: a word-only Boolean query has no script channel to add, and the backend's own
    #   Boolean parser already owns it.
    # Outcome: the query keeps the established word path unchanged.
    if not any(isinstance(part, tuple) for part in parts):
        return None
    return tuple(parts)


def analyze_script_query(text: str) -> ScriptQuery:
    """Split a natural-language query into word text and ordered script grams."""
    normalized = unicodedata.normalize("NFKC", text)
    # Explicit Boolean expressions keep the existing backend parser unless every operand
    # is one unspaced script run or a word operand, with at least one script run. The
    # backends then render each operand against its own channel inside one expression, so
    # OR and NOT keep their meaning across the two channels.
    # Compatibility forms are natural-language text because neither backend parses
    # their normalized equivalents as operators.
    padded_text = f" {text} "
    if '"' in text or any(f" {operator} " in padded_text for operator in ("AND", "OR", "NOT")):
        expression = parse_script_expression(text)
        if expression is None:
            return ScriptQuery(word_text=text, gram_phrases=())
        return ScriptQuery(
            word_text=None,
            gram_phrases=_expression_phrases(expression),
            expression=expression,
        )

    word_tokens: list[str] = []
    for token in text.split():
        normalized_token = unicodedata.normalize("NFKC", token)
        # Keep mixed-script tokens on the established word-search path. The auxiliary channel
        # adds script substring recall without inventing new cross-script token semantics.
        has_word_character = any(
            character.isalnum() and not is_script_search_character(character)
            for character in normalized_token
        )
        if has_word_character:
            word_tokens.append(token.lower() if token in {"AND", "OR", "NOT"} else token)

    gram_phrases = tuple(script_run_grams(run) for run in script_runs(normalized))
    # Preserve punctuation-only input as an explicit backend query. Dropping it would make
    # the repositories confuse user text with the intentional no-predicate wildcard path.
    word_text = " ".join(word_tokens) or (text if not gram_phrases else None)
    return ScriptQuery(
        word_text=word_text,
        gram_phrases=gram_phrases,
    )


def script_query_token_groups(text: str) -> tuple[ScriptTokenGroup, ...]:
    """Group a query's script phrases by the whitespace-delimited token they came from.

    Splitting the NFKC form, as analyze_script_query does, keeps every phrase identical to
    one of that query's ``gram_phrases``. Repeated tokens collapse to one group. A parsed
    Boolean expression has no token groups: its operands belong to the expression, not to
    a token a relaxed retry may OR with the others.
    """
    query = analyze_script_query(text)
    if not query.gram_phrases or query.expression is not None:
        return ()

    groups: dict[ScriptTokenGroup, None] = {}
    for token in unicodedata.normalize("NFKC", text).split():
        group = tuple(script_run_grams(run) for run in script_runs(token))
        if group:
            groups.setdefault(group, None)
    return tuple(groups)
