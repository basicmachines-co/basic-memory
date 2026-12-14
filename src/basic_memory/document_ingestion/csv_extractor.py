"""In-process CSV to Markdown preview extraction.

CSV needs no third-party parser: the stdlib reader is pure Python over bytes the
runtime has already bounded, so it runs in a worker thread rather than a child
process. Decoding is strict UTF-8 (BOM tolerated). A guessed charset is how
markitdown produced mojibake on a valid UTF-8 export, so a non-UTF-8 file fails
the extraction instead of being silently mangled.

The Markdown is a preview, not a dump: header, the first ``max_rows`` rows, and
the total row count. A 7,000-row export rendered in full is search noise, not
knowledge; the source file stays in the project for anyone who needs every row.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field

from basic_memory import __version__ as basic_memory_version
from basic_memory.document_ingestion.raw_document import (
    ExtractedDocument,
    extraction_options_checksum,
)
from basic_memory.schemas.document import DocumentExtractionStatus, DocumentExtractionV1

CSV_ENGINE = "basic-memory/csv"
CSV_MEDIA_TYPE = "text/csv"
CSV_RAW_PIPELINE_VERSION = "csv-raw-v1"
CSV_EXTRACTION_PROFILE = "csv-preview-v1"


class CsvLimits(BaseModel):
    """Bounds on one CSV preview extraction."""

    model_config = ConfigDict(frozen=True, strict=True)

    max_source_bytes: int = Field(default=25 * 1024 * 1024, gt=0)
    max_rows: int = Field(default=200, gt=0)
    max_output_bytes: int = Field(default=5 * 1024 * 1024, gt=0)
    # The stdlib parser rejects any field over its own limit (128 KiB by default),
    # which is far below the source ceiling; exported text or JSON columns hit it.
    max_field_bytes: int = Field(default=25 * 1024 * 1024, gt=0)


_DEFAULT_LIMITS = CsvLimits()
_LINE_BREAKS = re.compile(r"\r\n|\r|\n")


class CsvExtractionError(RuntimeError):
    """A CSV preview extraction failed."""


class CsvSourceTooLargeError(CsvExtractionError):
    """Raised before parsing when the source exceeds the configured byte limit."""


class CsvDecodeError(CsvExtractionError):
    """Raised when the source is not UTF-8."""


@dataclass(frozen=True, slots=True)
class CsvPreview:
    """Rendered preview plus the counts that describe what it left out."""

    markdown: str
    row_count: int
    shown_rows: int


@dataclass(frozen=True, slots=True)
class CsvExtractor:
    """Render a bounded Markdown preview of one CSV file."""

    limits: CsvLimits = field(default_factory=CsvLimits)

    async def extract(self, content: bytes, *, file_name: str) -> ExtractedDocument:
        return await extract_table_document(
            content,
            limits=self.limits,
            delimiter=",",
            format_name="CSV",
            engine=CSV_ENGINE,
            profile=CSV_EXTRACTION_PROFILE,
            kind="csv",
            pipeline_version=CSV_RAW_PIPELINE_VERSION,
        )


async def extract_table_document(
    content: bytes,
    *,
    limits: CsvLimits,
    delimiter: str,
    format_name: str,
    engine: str,
    profile: str,
    kind: str,
    pipeline_version: str,
) -> ExtractedDocument:
    """Run one delimited-text extraction under the shared bounds and contract.

    CSV and TSV differ only in their delimiter and their provenance values, so the
    bounded parse, the output check, and the neutral extraction record live here
    once: two copies of this flow would drift on the next limit change.
    """
    if len(content) > limits.max_source_bytes:
        raise CsvSourceTooLargeError(
            f"{format_name} source exceeds the configured extraction byte limit"
        )
    started = time.perf_counter()
    preview = await asyncio.to_thread(
        render_csv_preview,
        content,
        max_rows=limits.max_rows,
        max_field_bytes=limits.max_field_bytes,
        max_output_bytes=limits.max_output_bytes,
        delimiter=delimiter,
        format_name=format_name,
    )
    if len(preview.markdown.encode("utf-8")) > limits.max_output_bytes:
        raise CsvExtractionError(f"{format_name} preview exceeds the configured output byte limit")
    extraction = DocumentExtractionV1(
        engine=engine,
        engine_version=basic_memory_version,
        profile=profile,
        options_hash=extraction_options_checksum(limits),
        classification=kind,
        status=DocumentExtractionStatus.complete,
        extracted_at=datetime.now(tz=UTC),
        duration_ms=int((time.perf_counter() - started) * 1000),
        page_count=0,
        extracted_page_count=0,
        requires_ocr=False,
        ocr_page_count=0,
        has_tables=preview.shown_rows > 0,
    )
    return ExtractedDocument(
        extraction=extraction,
        markdown=preview.markdown,
        kind=kind,
        pipeline_version=pipeline_version,
    )


def render_csv_preview(
    content: bytes,
    *,
    max_rows: int,
    max_field_bytes: int = _DEFAULT_LIMITS.max_field_bytes,
    max_output_bytes: int = _DEFAULT_LIMITS.max_output_bytes,
    delimiter: str = ",",
    format_name: str = "CSV",
) -> CsvPreview:
    """Render the header, the first ``max_rows`` rows, and the total row count."""
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise CsvDecodeError(f"{format_name} source is not UTF-8 encoded") from error

    # ``csv.field_size_limit`` is process-wide and has no per-reader form. Only
    # ever raise it: a higher ceiling cannot break another caller, and a source
    # already bounded by ``max_source_bytes`` must not fail on one long column.
    if csv.field_size_limit() < max_field_bytes:
        csv.field_size_limit(max_field_bytes)

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
    shown: list[Sequence[str]] = []
    row_count = 0
    try:
        header = next((row for row in reader if row), None)
        if header is None:
            empty_preview = f"_Empty {format_name} file._\n"
            if len(empty_preview) > max_output_bytes:
                raise CsvExtractionError(
                    f"{format_name} preview exceeds the configured output byte limit"
                )
            return CsvPreview(markdown=empty_preview, row_count=0, shown_rows=0)
        require_csv_field_bound(header, max_field_bytes)
        for row in reader:
            require_csv_field_bound(row, max_field_bytes)
            row_count += 1
            if len(shown) < max_rows:
                shown.append(row)
    except csv.Error as error:
        raise CsvExtractionError(f"{format_name} source could not be parsed: {error}") from error

    width = len(header)
    summary = (
        f"_Showing {len(shown)} of {row_count} rows._"
        if row_count > len(shown)
        else f"_{row_count} rows._"
    )
    # Count separators, padded cells, escaped text, and line endings before
    # rendering. A wide header can otherwise multiply hundreds of short rows
    # into a huge table even when the CSV source is tiny.
    projected_bytes = (3 * width + 2) * (len(shown) + 1) + (6 * width + 2)
    projected_bytes += len(summary.encode("utf-8")) + 2
    projected_bytes += sum(
        len(cell.encode("utf-8")) - cell.count("\r\n") + cell.count("\\") + cell.count("|")
        for row in (header, *shown)
        for cell in row[:width]
    )
    if projected_bytes > max_output_bytes:
        raise CsvExtractionError(f"{format_name} preview exceeds the configured output byte limit")
    lines = [
        _table_row(header, width),
        "| " + " | ".join("---" for _ in range(width)) + " |",
        *(_table_row(row, width) for row in shown),
        "",
    ]
    lines.append(summary)
    return CsvPreview(markdown="\n".join(lines) + "\n", row_count=row_count, shown_rows=len(shown))


def require_csv_field_bound(cells: Sequence[str], max_field_bytes: int) -> None:
    """Enforce this import's byte bound independently of the global character ceiling."""
    if any(len(cell.encode("utf-8")) > max_field_bytes for cell in cells):
        raise CsvExtractionError("CSV field exceeds the configured field byte limit")


def _table_row(cells: Sequence[str], width: int) -> str:
    # Ragged rows are common in hand-edited exports: pad short rows and drop
    # cells past the header width so every line stays a valid table row.
    padded = [*cells[:width], *([""] * (width - len(cells)))]
    # Every line-break form is flattened, CRLF included: canonical note assembly
    # turns a stray carriage return into a newline, which would split the row.
    # Backslashes are escaped before pipes: a literal `\` before a `|` would
    # otherwise turn the pipe escape into an escaped backslash and a live separator.
    escaped = (
        _LINE_BREAKS.sub(" ", cell).replace("\\", "\\\\").replace("|", "\\|") for cell in padded
    )
    return "| " + " | ".join(escaped) + " |"
