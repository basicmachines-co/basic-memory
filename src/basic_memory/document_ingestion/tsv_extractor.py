"""In-process TSV to Markdown preview extraction.

A tab-separated file needs no parser of its own: it runs through the same stdlib
reader, strict UTF-8 decoding, and source/field/output bounds as CSV. The only
difference is the delimiter, and this module passes it explicitly. A tab is never
guessed from the file's content, so a comma inside a cell stays inside that cell
and a tab export cannot silently import as three columns.

The ``CsvLimits`` and ``Csv*Error`` names from :mod:`csv_extractor` are reused on
purpose: the bounds and the failure modes are the same contract, and a TSV-only
copy would have to be kept in step by hand for no extra information.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from basic_memory.document_ingestion.csv_extractor import CsvLimits, extract_table_document
from basic_memory.document_ingestion.raw_document import ExtractedDocument

TSV_ENGINE = "basic-memory/tsv"
TSV_MEDIA_TYPE = "text/tab-separated-values"
TSV_RAW_PIPELINE_VERSION = "tsv-raw-v1"
TSV_EXTRACTION_PROFILE = "tsv-preview-v1"


@dataclass(frozen=True, slots=True)
class TsvExtractor:
    """Render a bounded Markdown preview of one tab-separated file."""

    limits: CsvLimits = field(default_factory=CsvLimits)

    async def extract(self, content: bytes, *, file_name: str) -> ExtractedDocument:
        return await extract_table_document(
            content,
            limits=self.limits,
            delimiter="\t",
            format_name="TSV",
            engine=TSV_ENGINE,
            profile=TSV_EXTRACTION_PROFILE,
            kind="tsv",
            pipeline_version=TSV_RAW_PIPELINE_VERSION,
        )
