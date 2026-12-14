"""Tests for the one-shot pdf-inspector worker process."""

from __future__ import annotations

import io
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import pytest

from basic_memory.document_ingestion import pdf_inspector_worker, worker_limits
from basic_memory.document_ingestion.pdf_inspector import PDF_INSPECTOR_ENGINE, PdfInspectorOutput
from basic_memory.document_ingestion.pdf_inspector import PdfInspectorLimits
from basic_memory.document_ingestion.raw_document import (
    DocumentSourceEntity,
    DocumentSourceSnapshot,
    build_raw_document_artifacts,
    build_raw_ingestion_run_markdown,
)
from basic_memory.schemas.document import (
    DocumentExtractionSummaryV1,
    parse_document_markdown,
    parse_document_ingestion_run_markdown,
)


@dataclass(frozen=True)
class FakePage:
    page: int
    needs_ocr: bool
    markdown: str


def fake_engine(
    *,
    classified_pages: int = 2,
    processed_pages: int = 2,
    pages: tuple[FakePage, ...] | None = None,
    pages_needing_ocr: tuple[int, ...] = (2,),
    pages_with_tables: tuple[int, ...] = (),
    pages_with_columns: tuple[int, ...] = (),
    title: str = "Doc",
    text_items: tuple[Any, ...] = (),
) -> SimpleNamespace:
    """Script the four pdf_inspector calls the worker makes."""
    if pages is None:
        pages = (FakePage(0, False, "# Page one\n"), FakePage(1, True, ""))
    return SimpleNamespace(
        classify_pdf_bytes=lambda data: SimpleNamespace(page_count=classified_pages),
        process_pdf_bytes=lambda data: SimpleNamespace(
            page_count=processed_pages,
            pdf_type="mixed",
            title=title,
            confidence=0.9,
            processing_time_ms=5,
            has_encoding_issues=False,
        ),
        extract_pages_markdown_bytes=lambda data: SimpleNamespace(
            pages=list(pages),
            pages_needing_ocr=list(pages_needing_ocr),
            is_complex=False,
            pages_with_tables=list(pages_with_tables),
            pages_with_columns=list(pages_with_columns),
        ),
        extract_text_with_positions_bytes=lambda data: list(text_items),
    )


def test_inspect_pdf_bytes_maps_native_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pdf_inspector_worker, "pdf_inspector", fake_engine())

    result = pdf_inspector_worker.inspect_pdf_bytes(
        b"%PDF-test", max_pages=10, max_output_bytes=10_000
    )

    assert result.engine == PDF_INSPECTOR_ENGINE
    assert result.pdf_type == "mixed"
    assert result.title == "Doc"
    assert result.page_count == 2
    assert result.extracted_page_count == 1
    assert result.pages_needing_ocr == (2,)
    assert result.markdown == "<!-- Page 1 -->\n\n# Page one\n\n<!-- Page 2: OCR required -->"


def test_page_map_lives_on_the_run_note_and_resolves_the_sidecar_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = fake_engine(pages=(FakePage(0, False, "é🙂\r\nQuote"), FakePage(1, True, "")))
    monkeypatch.setattr(pdf_inspector_worker, "pdf_inspector", engine)
    extracted = pdf_inspector_worker.inspect_pdf_bytes(
        b"%PDF-test", max_pages=10, max_output_bytes=10_000
    )
    now = datetime.now(UTC)
    artifacts = build_raw_document_artifacts(
        DocumentSourceSnapshot(
            entity=DocumentSourceEntity(
                entity_id=1,
                external_id=UUID("11111111-1111-1111-1111-111111111111"),
                file_path="report.pdf",
                media_type="application/pdf",
            ),
            content=b"%PDF-test",
            checksum="sha256:" + "a" * 64,
            size_bytes=9,
            storage_etag="source-version",
        ),
        extracted,
        limits=PdfInspectorLimits(),
        started_at=now,
        extracted_at=now,
    )
    document = parse_document_markdown(artifacts.document_markdown)
    assert document.frontmatter.extraction.profile == "pdf-inspector-v2"
    # The sidecar keeps the summary only; the run note is the page map's home.
    assert isinstance(document.frontmatter.extraction, DocumentExtractionSummaryV1)
    assert "page_map" not in artifacts.document_markdown
    run = parse_document_ingestion_run_markdown(
        build_raw_ingestion_run_markdown(
            artifacts, raw_checksum="sha256:" + "b" * 64, raw_created_at=now
        )
    )
    run_extraction = run.frontmatter.extraction
    assert run_extraction is not None
    assert run_extraction.summary() == document.frontmatter.extraction
    page_map = run_extraction.page_map
    assert page_map is not None
    assert page_map == extracted.page_map
    # Offsets address the raw sidecar body, so the run's map resolves spans in it.
    start = document.body.index("é🙂")
    assert page_map.resolve_span(document.body, start=start, end=start + 2) == (1,)
    start = document.body.index("OCR required")
    assert page_map.resolve_span(document.body, start=start, end=start + 3) == (2,)
    with pytest.raises(ValueError, match="every physical page"):
        PdfInspectorOutput.model_validate({**extracted.model_dump(), "page_count": 3})
    with pytest.raises(ValueError, match="every physical page"):
        type(run_extraction).model_validate({**run_extraction.model_dump(), "page_count": 3})


@pytest.mark.parametrize(
    ("engine_kwargs", "limits", "error", "message"),
    [
        ({"classified_pages": 3, "processed_pages": 3}, {"max_pages": 2}, ValueError, "page limit"),
        ({"processed_pages": 3}, {}, RuntimeError, "page counts differ"),
        ({"pages": (FakePage(0, False, "only"),)}, {}, RuntimeError, "do not cover"),
        (
            {"pages": (FakePage(0, False, "a"), FakePage(0, True, ""))},
            {},
            RuntimeError,
            "do not cover",
        ),
        (
            {"pages": (FakePage(1, True, ""), FakePage(0, False, "a"))},
            {},
            RuntimeError,
            "do not cover",
        ),
        ({}, {"max_output_bytes": 5}, ValueError, "output byte limit"),
        ({"pages_needing_ocr": (5,)}, {}, ValueError, "outside the document"),
        ({"pages_needing_ocr": ()}, {}, RuntimeError, "disagree"),
        (
            {"pages": (FakePage(0, False, "a"), FakePage(1, False, "b"))},
            {},
            RuntimeError,
            "disagree",
        ),
    ],
)
def test_inspect_pdf_bytes_rejects_inconsistent_native_output(
    monkeypatch: pytest.MonkeyPatch,
    engine_kwargs: dict[str, Any],
    limits: dict[str, int],
    error: type[Exception],
    message: str,
) -> None:
    monkeypatch.setattr(pdf_inspector_worker, "pdf_inspector", fake_engine(**engine_kwargs))

    with pytest.raises(error, match=message):
        pdf_inspector_worker.inspect_pdf_bytes(
            b"%PDF-test",
            max_pages=limits.get("max_pages", 10),
            max_output_bytes=limits.get("max_output_bytes", 10_000),
        )


def fake_posix_resource() -> SimpleNamespace:
    """Stand in for the POSIX ``resource`` module so limit tests run on every OS."""
    return SimpleNamespace(setrlimit=Mock(), RLIMIT_AS="RLIMIT_AS", RLIMIT_CPU="RLIMIT_CPU")


def test_worker_bounds_linux_address_space(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = fake_posix_resource()
    monkeypatch.setattr(worker_limits.sys, "platform", "linux")
    monkeypatch.setattr(worker_limits, "resource", resource)

    worker_limits.apply_memory_limit(512 * 1024 * 1024)

    resource.setrlimit.assert_called_once_with("RLIMIT_AS", (512 * 1024 * 1024, 512 * 1024 * 1024))


def test_worker_skips_address_space_limit_off_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = fake_posix_resource()
    monkeypatch.setattr(worker_limits.sys, "platform", "darwin")
    monkeypatch.setattr(worker_limits, "resource", resource)

    worker_limits.apply_memory_limit(512 * 1024 * 1024)

    resource.setrlimit.assert_not_called()


def test_worker_bounds_cpu_time(monkeypatch: pytest.MonkeyPatch) -> None:
    resource = fake_posix_resource()
    monkeypatch.setattr(worker_limits, "resource", resource)

    worker_limits.apply_cpu_limit(25)

    resource.setrlimit.assert_called_once_with("RLIMIT_CPU", (25, 26))


def test_worker_skips_rlimits_without_posix_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows has no rlimits; the parent's deadline is the only ceiling there."""
    monkeypatch.setattr(worker_limits, "resource", None)
    monkeypatch.setattr(worker_limits.sys, "platform", "linux")

    worker_limits.apply_cpu_limit(25)
    worker_limits.apply_memory_limit(1024)


def run_worker_main(
    monkeypatch: pytest.MonkeyPatch, engine: SimpleNamespace
) -> list[tuple[str, int]]:
    applied: list[tuple[str, int]] = []
    monkeypatch.setattr(pdf_inspector_worker, "pdf_inspector", engine)
    monkeypatch.setattr(
        pdf_inspector_worker, "apply_memory_limit", lambda n: applied.append(("memory", n))
    )
    monkeypatch.setattr(
        pdf_inspector_worker, "apply_cpu_limit", lambda n: applied.append(("cpu", n))
    )
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(b"%PDF-test")))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pdf_inspector_worker",
            "--max-pages",
            "10",
            "--max-output-bytes",
            "10000",
            "--max-memory-bytes",
            "1000",
            "--cpu-seconds",
            "5",
        ],
    )
    pdf_inspector_worker.main()
    return applied


def test_worker_main_writes_one_json_result(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    applied = run_worker_main(monkeypatch, fake_engine())

    result = PdfInspectorOutput.model_validate_json(capsys.readouterr().out, strict=True)
    assert result.page_count == 2
    assert applied == [("memory", 1000), ("cpu", 5)]


def test_worker_main_bounds_the_whole_result_envelope(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A small body with a huge untrusted title must not cross the pipe."""
    with pytest.raises(ValueError, match="result exceeds"):
        run_worker_main(monkeypatch, fake_engine(title="t" * 20_000))

    assert capsys.readouterr().out == ""
