"""Tests for the in-process TSV preview extractor."""

from __future__ import annotations

from uuid import UUID

import pytest

from basic_memory import __version__ as basic_memory_version
from basic_memory.document_ingestion.csv_extractor import (
    CsvExtractor,
    CsvLimits,
    CsvSourceTooLargeError,
    CsvDecodeError,
    CsvExtractionError,
    render_csv_preview,
)
from basic_memory.document_ingestion.raw_document import ExtractedDocument
from basic_memory.document_ingestion.tsv_extractor import (
    TSV_ENGINE,
    TSV_EXTRACTION_PROFILE,
    TSV_RAW_PIPELINE_VERSION,
    TsvExtractor,
)
from basic_memory.schemas.document import DocumentExtractionStatus, derive_document_ingestion_run_id


def test_render_tsv_preview_keeps_a_comma_inside_its_cell() -> None:
    preview = render_csv_preview(
        b"team\tname\nAST\tLee, Kim\n", max_rows=200, delimiter="\t", format_name="TSV"
    )

    assert preview.markdown == ("| team | name |\n| --- | --- |\n| AST | Lee, Kim |\n\n_1 rows._\n")


def test_render_tsv_preview_keeps_a_quoted_tab_inside_one_cell() -> None:
    preview = render_csv_preview(
        b'name\tnotes\nAna\t"two\tcells"\n', max_rows=200, delimiter="\t", format_name="TSV"
    )

    row = next(line for line in preview.markdown.splitlines() if line.startswith("| Ana |"))
    assert row == "| Ana | two\tcells |"
    assert len(row.split(" | ")) == 2


def test_render_tsv_preview_does_not_guess_the_delimiter() -> None:
    preview = render_csv_preview(b"a,b\n1,2\n", max_rows=200, delimiter="\t", format_name="TSV")

    assert preview.markdown == "| a,b |\n| --- |\n| 1,2 |\n\n_1 rows._\n"


def test_render_tsv_preview_truncates_to_max_rows_but_counts_every_row() -> None:
    preview = render_csv_preview(b"n\n1\n2\n3\n", max_rows=2, delimiter="\t", format_name="TSV")

    assert preview.row_count == 3
    assert preview.shown_rows == 2
    assert preview.markdown.endswith("_Showing 2 of 3 rows._\n")


def test_render_tsv_preview_rejects_non_utf8_instead_of_guessing() -> None:
    with pytest.raises(CsvDecodeError, match="TSV source is not UTF-8"):
        render_csv_preview(b"name\tJos\xe9\n", max_rows=200, delimiter="\t", format_name="TSV")


@pytest.mark.asyncio
async def test_tsv_extractor_fills_the_neutral_extraction_contract() -> None:
    extractor = TsvExtractor(limits=CsvLimits(max_rows=5))

    extracted = await extractor.extract(b"team\tname\nAST\tAna\n", file_name="riders.tsv")

    assert extracted.kind == "tsv"
    assert extracted.pipeline_version == TSV_RAW_PIPELINE_VERSION
    assert extracted.markdown.startswith("| team | name |\n")
    extraction = extracted.extraction
    assert extraction.engine == TSV_ENGINE
    assert extraction.engine_version == basic_memory_version
    assert extraction.profile == TSV_EXTRACTION_PROFILE
    assert extraction.status is DocumentExtractionStatus.complete
    assert extraction.page_count == 0
    assert extraction.has_tables is True
    assert extraction.classification == "tsv"


@pytest.mark.asyncio
async def test_tsv_extractor_names_an_empty_file() -> None:
    extracted = await TsvExtractor().extract(b"", file_name="empty.tsv")

    assert extracted.markdown == "_Empty TSV file._\n"
    assert extracted.extraction.has_tables is False


@pytest.mark.asyncio
async def test_tsv_extractor_rejects_an_oversized_source_before_parsing() -> None:
    extractor = TsvExtractor(limits=CsvLimits(max_source_bytes=4))

    with pytest.raises(CsvSourceTooLargeError, match="TSV source"):
        await extractor.extract(b"a\tb\tc\n", file_name="x.tsv")


@pytest.mark.asyncio
async def test_tsv_extractor_rejects_a_field_over_the_field_limit() -> None:
    extractor = TsvExtractor(limits=CsvLimits(max_field_bytes=3))

    with pytest.raises(CsvExtractionError, match="field byte limit"):
        await extractor.extract(b"header\tvalue\n", file_name="x.tsv")


@pytest.mark.asyncio
async def test_tsv_extractor_rejects_a_preview_over_the_output_limit() -> None:
    extractor = TsvExtractor(limits=CsvLimits(max_output_bytes=8))

    with pytest.raises(CsvExtractionError, match="TSV preview exceeds the configured output"):
        await extractor.extract(b"a\tb\n1\t2\n", file_name="x.tsv")


def run_id_for(extracted: ExtractedDocument) -> str:
    """Derive the run identity the artifacts builder would use for one extraction."""
    return derive_document_ingestion_run_id(
        source_entity_external_id=UUID(int=1),
        source_checksum="sha256:" + "a" * 64,
        pipeline_version=extracted.pipeline_version,
        extractor_engine=extracted.extraction.engine,
        extractor_version=extracted.extraction.engine_version,
        extraction_profile=extracted.extraction.profile,
        extraction_options_hash=extracted.extraction.options_hash,
        prompt_version=None,
    )


@pytest.mark.asyncio
async def test_tsv_run_identity_differs_from_csv_for_identical_bytes() -> None:
    # Both extractors share CsvLimits, so the options hash alone cannot separate
    # them. Engine, profile, and pipeline version must, or a TSV import would
    # reuse a CSV run note for the same source bytes.
    content = b"a\tb\n1\t2\n"
    tsv = await TsvExtractor().extract(content, file_name="x.tsv")
    csv = await CsvExtractor().extract(content, file_name="x.tsv")

    assert tsv.extraction.options_hash == csv.extraction.options_hash
    assert tsv.extraction.engine != csv.extraction.engine
    assert tsv.extraction.profile != csv.extraction.profile
    assert tsv.pipeline_version != csv.pipeline_version
    assert run_id_for(tsv) != run_id_for(csv)
