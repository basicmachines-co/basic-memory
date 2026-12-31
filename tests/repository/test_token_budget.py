"""Tests for chunk budgets measured by the embedding model's tokenizer."""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any, override

import pytest
from fastembed.text.onnx_text_model import OnnxTextModel
from sqlalchemy import text
from tokenizers import Tokenizer
from tokenizers.models import Unigram, WordLevel
from tokenizers.normalizers import NFKC, BertNormalizer, Sequence
from tokenizers.pre_tokenizers import BertPreTokenizer, Metaspace
from tokenizers.processors import TemplateProcessing

from basic_memory import db
from basic_memory.repository.embedding_provider import EmbeddingProvider
from basic_memory.repository.fastembed_provider import FastEmbedEmbeddingProvider
from basic_memory.repository.prefixing_provider import PrefixingEmbeddingProvider
from basic_memory.repository.search_index_row import SearchIndexRow
from basic_memory.repository.semantic_chunking import split_text_into_chunks
from basic_memory.repository.semantic_vector_index_factory import build_vector_index_scope
from basic_memory.repository.sqlite_search_repository import SQLiteSearchRepository
from basic_memory.repository.sqlite_vec_index import SQLiteVecIndex
from basic_memory.repository.token_budget import TokenBudget, token_budget_from_truncating
from basic_memory.services.retrieval_inspect import inspect_entity_chunks


def _tokenizer(max_tokens: int) -> Tokenizer:
    """One token per word, punctuation mark, or CJK character, plus [CLS] and [SEP]."""
    tokenizer = Tokenizer(WordLevel({"[UNK]": 0, "[CLS]": 1, "[SEP]": 2}, unk_token="[UNK]"))
    tokenizer.normalizer = BertNormalizer(strip_accents=False, lowercase=False)
    tokenizer.pre_tokenizer = BertPreTokenizer()
    tokenizer.post_processor = TemplateProcessing(
        single="[CLS] $A [SEP]", special_tokens=[("[CLS]", 1), ("[SEP]", 2)]
    )
    tokenizer.enable_truncation(max_length=max_tokens)
    return tokenizer


def _budget(max_tokens: int = 34) -> TokenBudget:
    return token_budget_from_truncating(_tokenizer(max_tokens))


def _words(count: int, stem: str = "word") -> str:
    return " ".join(f"{stem}{index}" for index in range(count))


def test_budget_measures_what_the_runtime_would_truncate():
    budget = _budget(34)

    assert budget.max_tokens == 34
    assert budget.fits(_words(32))  # 32 words + [CLS] + [SEP]
    assert not budget.fits(_words(33))


def test_budget_requires_a_declared_input_limit():
    with pytest.raises(ValueError, match="does not declare an input limit"):
        token_budget_from_truncating(Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]")))


def test_budget_requires_special_tokens_to_measure_against():
    """Without them, a text cut at the limit has the same length as one that just fits."""
    tokenizer = Tokenizer(WordLevel({"[UNK]": 0}, unk_token="[UNK]"))
    tokenizer.enable_truncation(max_length=34)

    with pytest.raises(ValueError, match="adds no special tokens"):
        token_budget_from_truncating(tokenizer)


def test_chunks_that_fit_keep_their_exact_text():
    """Their key hashes the text, so any difference would re-embed them."""
    short = f"# Short\n\n{_words(10)}"
    long = f"# Long\n\n{_words(90)}"
    note = f"{short}\n\n{'x' * 890}\n\n{long}"

    before = split_text_into_chunks(note)
    after = split_text_into_chunks(note, _budget())

    fitting = [chunk for chunk in before if _budget().fits(chunk)]
    assert fitting
    assert len(fitting) < len(before)
    assert [chunk for chunk in after if chunk in fitting] == fitting


def test_truncated_chunk_splits_at_headings_before_lines():
    """Packed short sections separate again, each with its own heading."""
    sections = [f"## Topic {index}\n{_words(20, f'topic{index}x')}" for index in range(4)]
    note = "\n\n".join(sections)
    assert split_text_into_chunks(note) == [note]

    assert split_text_into_chunks(note, _budget()) == sections


def test_resplit_list_repeats_one_whole_line_between_chunks():
    items = [f"    - nested item {index} about [[Note {index}]]" for index in range(12)]
    note = "\n".join(["- parent", *items])

    chunks = split_text_into_chunks(note, _budget())

    assert all(_budget().fits(chunk) for chunk in chunks)
    rebuilt = chunks[0].splitlines()
    for chunk in chunks[1:]:
        repeated, *new_lines = chunk.splitlines()
        assert repeated == rebuilt[-1]
        assert new_lines
        rebuilt += new_lines
    assert "\n".join(rebuilt) == note


def test_paragraphs_overlap_across_the_blank_line_between_them():
    paragraphs = [_words(12, f"p{index}x") for index in range(3)]

    chunks = split_text_into_chunks("\n\n".join(paragraphs), _budget())

    assert chunks == ["\n\n".join(paragraphs[:2]), "\n\n".join(paragraphs[1:])]


def test_no_overlap_when_the_next_line_would_not_fit_beside_it():
    """A chunk holding only the repeated line would add a vector without adding text."""
    lines = [_words(count, f"l{index}x") for index, count in enumerate((5, 20, 20))]

    chunks = split_text_into_chunks("\n".join(lines), _budget())

    assert chunks == ["\n".join(lines[:2]), lines[2]]


@pytest.mark.parametrize(
    "line",
    [_words(100), "備" * 100, "a" + "́" * 5 + " " + _words(80)],
    ids=["words", "no-spaces", "combining-marks"],
)
def test_unbroken_line_becomes_overlapping_windows(line):
    windows = _budget().windows(line)

    assert len(windows) > 1
    assert all(_budget().fits(window) for window in windows)
    assert line.startswith(windows[0])
    assert line.endswith(windows[-1])
    # Every window starts inside the previous one, so no text falls between two windows.
    position = 0
    for previous, window in zip(windows, windows[1:]):
        end_of_previous = line.index(previous, position) + len(previous)
        start = line.index(window, position + 1)
        assert start < end_of_previous
        position = start


def test_text_after_a_windowed_line_starts_a_clean_chunk():
    chunks = split_text_into_chunks(f"{_words(100)}\n\n{_words(20, 'next')}", _budget())

    assert chunks[-1] == _words(20, "next")


def test_heading_opens_the_first_window_of_a_long_paragraph():
    """A chunk holding only a heading matches queries without holding any answer."""
    chunks = split_text_into_chunks(f"# Backups\n\n{_words(90)}", _budget())

    assert chunks[0].startswith("# Backups\n\nword0 ")
    assert all(_budget().fits(chunk) for chunk in chunks)


def test_heading_stays_with_a_paragraph_that_only_fits_alone():
    chunks = split_text_into_chunks(f"# Backups\n\n{_words(31)}\n\n{_words(40, 'next')}", _budget())

    assert chunks[0].startswith("# Backups\n\nword0 ")
    assert "# Backups" not in chunks


def test_default_chunks_keep_a_heading_apart_from_an_oversized_line():
    """Joining them would change the keys of notes that are already embedded."""
    assert split_text_into_chunks(f"# Title\n\n{'x' * 901}")[0] == "# Title"


def test_long_list_is_measured_a_few_times_per_chunk(monkeypatch):
    measured: list[str] = []
    fits = TokenBudget.fits

    def counting_fits(self: TokenBudget, text: str) -> bool:
        measured.append(text)
        return fits(self, text)

    monkeypatch.setattr(TokenBudget, "fits", counting_fits)
    lines = [f"w{index}" for index in range(200)]

    chunks = split_text_into_chunks("\n".join(lines), _budget(102))

    assert [chunk.splitlines()[0] for chunk in chunks] == ["w0", "w99", "w198"]
    assert len(measured) < len(lines) / 4


def test_windows_keep_words_whole():
    """Real tokenizers split words into pieces, so a token boundary can fall inside a word."""
    letters = "abcdefghijklmnopqrstuvwxyz"
    tokenizer = Tokenizer(Unigram([("<unk>", 0.0), ("▁", -1.0), *((c, -1.0) for c in letters)], 0))
    tokenizer.pre_tokenizer = Metaspace()
    words = [letters[index : index + 7] for index in range(19)] * 3

    windows = TokenBudget(tokenizer, max_tokens=64).windows(" ".join(words))

    assert {word for window in windows for word in window.split()} == set(words)


def test_window_shrinks_when_a_character_becomes_several_tokens():
    """NFKC turns this one character into four, and a window cannot hold part of them."""
    tokenizer = _tokenizer(33)
    tokenizer.normalizer = Sequence([NFKC(), tokenizer.normalizer])
    budget = token_budget_from_truncating(tokenizer)
    line = "㍿" * 50

    windows = budget.windows(line)

    assert all(budget.fits(window) for window in windows)
    assert len(windows[0]) == 7  # 28 tokens; an eighth character would need 32 of the 31.
    assert sum(len(window) for window in windows) >= len(line)


def test_document_prefix_spends_the_same_budget():
    budget = TokenBudget(_budget().tokenizer, max_tokens=34, document_prefix="passage : ")

    assert budget.fits(_words(30))
    assert not budget.fits(_words(31))
    assert all(budget.fits(window) for window in budget.windows(_words(100)))


@pytest.mark.parametrize("prefix_words", [30, 32, 50])
def test_prefix_that_leaves_no_room_is_rejected(prefix_words):
    prefix = f"{_words(prefix_words)} "
    budget = TokenBudget(_budget().tokenizer, max_tokens=34, document_prefix=prefix)

    with pytest.raises(ValueError, match="Shorten semantic_embedding_document_prefix"):
        budget.windows(_words(100))


class _ShortWindowProvider(EmbeddingProvider):
    """Embeds what a 34-token model reads and records whether anything was cut."""

    model_name = "short-window"
    dimensions = 4

    def __init__(self, budget: TokenBudget | None) -> None:
        self.budget = budget
        self.embedded: list[str] = []

    async def chunk_token_budget(self) -> TokenBudget | None:
        return self.budget

    @override
    async def embed_query(self, text: str) -> list[float]:
        return [1.0, 0.0, 0.0, 0.0]

    @override
    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.embedded.extend(texts)
        return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    @override
    def runtime_log_attrs(self) -> dict[str, Any]:
        return {}


@pytest.mark.asyncio
async def test_prefixing_provider_charges_its_prefix_to_the_budget():
    inner = _ShortWindowProvider(_budget())

    plain = await PrefixingEmbeddingProvider(inner).chunk_token_budget()
    prefixed = await PrefixingEmbeddingProvider(
        inner, document_prefix="passage: "
    ).chunk_token_budget()

    assert plain is inner.budget
    assert prefixed is not None
    assert prefixed.document_prefix == "passage: "


@pytest.mark.asyncio
async def test_prefixing_provider_has_no_budget_when_the_model_has_none():
    without_limit = PrefixingEmbeddingProvider(_ShortWindowProvider(None), document_prefix="p: ")
    unlimited: Any = SimpleNamespace(model_name="hosted", dimensions=4)

    assert await without_limit.chunk_token_budget() is None
    assert await PrefixingEmbeddingProvider(unlimited).chunk_token_budget() is None


@pytest.mark.asyncio
async def test_fastembed_loads_a_model_for_its_budget_only_when_its_window_is_short(monkeypatch):
    loads: list[str] = []
    tokenizer_loaded = True

    def create_model(provider: FastEmbedEmbeddingProvider) -> SimpleNamespace:
        loads.append(provider.model_name)
        onnx_model = OnnxTextModel()
        onnx_model.tokenizer = _tokenizer(128) if tokenizer_loaded else None
        return SimpleNamespace(model=onnx_model)

    monkeypatch.setattr(FastEmbedEmbeddingProvider, "_create_model", create_model)
    default = FastEmbedEmbeddingProvider()
    minilm = FastEmbedEmbeddingProvider(
        "Sentence-Transformers/paraphrase-multilingual-MiniLM-L12-v2"
    )

    assert await default.chunk_token_budget() is None
    budget = await minilm.chunk_token_budget()

    assert budget is not None
    assert budget.max_tokens == 128
    assert await minilm.chunk_token_budget() == budget
    assert loads == [minilm.model_name]

    tokenizer_loaded = False
    with pytest.raises(RuntimeError, match="no tokenizer"):
        await FastEmbedEmbeddingProvider(minilm.model_name).chunk_token_budget()


@pytest.mark.asyncio
async def test_upgrade_reembeds_only_truncated_chunks(
    search_repository, sample_entity, file_service
):
    """An index built before the budget existed is repaired by the next ordinary sync."""
    if not isinstance(search_repository, SQLiteSearchRepository):
        pytest.skip("The planner is shared; one real vector store is enough here.")

    now = datetime(2026, 12, 31, tzinfo=timezone.utc)

    def row(row_id: int, kind: str, content: str) -> SearchIndexRow:
        return SearchIndexRow(
            project_id=search_repository.project_id,
            id=row_id,
            type=kind,
            file_path=sample_entity.file_path,
            created_at=now,
            updated_at=now,
            title="Trip",
            permalink=f"trip/{row_id}",
            entity_id=sample_entity.id,
            category="fact" if kind == "observation" else None,
            content_snippet=content,
        )

    provider = _ShortWindowProvider(budget=None)
    search_repository._semantic_enabled = True
    search_repository._embedding_provider = provider
    search_repository._vector_dimensions = provider.dimensions
    search_repository._semantic_vector_index = SQLiteVecIndex(
        search_repository.session_maker,
        build_vector_index_scope(search_repository._app_config, provider),
    )
    search_repository._vector_tables_initialized = False
    await search_repository.init_search_index()
    await search_repository.bulk_index_items(
        [
            row(sample_entity.id, "entity", _words(90)),
            row(sample_entity.id + 1, "observation", "The ferry leaves at nine"),
        ]
    )
    await search_repository.sync_entity_vectors(sample_entity.id)
    assert len(provider.embedded) == 2
    provider.embedded.clear()

    provider.budget = _budget()
    result = await search_repository.sync_entity_vectors(sample_entity.id)

    assert result.chunks_skipped == 1
    assert len(provider.embedded) > 1
    assert all(provider.budget.fits(chunk) for chunk in provider.embedded)
    assert not any("ferry" in chunk for chunk in provider.embedded)
    async with db.scoped_session(search_repository.session_maker) as session:
        stored = await session.execute(text("SELECT chunk_text FROM search_vector_chunks"))
        assert all(provider.budget.fits(chunk) for chunk in stored.scalars())

    # The API builds a repository per request, so inspection must load the budget itself.
    search_repository._chunk_token_budget = None
    inspection = await inspect_entity_chunks(search_repository, sample_entity, file_service)
    assert inspection.entity_fingerprint_indexed == inspection.entity_fingerprint_current
