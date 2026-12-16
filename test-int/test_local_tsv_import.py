"""A local TSV import reuses the bounded CSV preview under its own TSV provenance."""

from pathlib import Path

import pytest
from httpx import AsyncClient

from basic_memory.document_ingestion.local_runtime import (
    ApiDocumentSourceEntityResolver,
    LocalDocumentSourceReader,
    LocalRawDocumentWriter,
    default_document_extractors,
)
from basic_memory.document_ingestion.raw_document import RawDocumentRuntime
from basic_memory.markdown import EntityParser, MarkdownProcessor
from basic_memory.mcp.clients import KnowledgeClient, ProjectClient
from basic_memory.models import Project
from basic_memory.schemas.document import (
    parse_document_ingestion_run_markdown,
    parse_document_markdown,
)
from basic_memory.services.file_service import FileService


@pytest.mark.asyncio
async def test_local_tsv_import_round_trips_without_duplicate_previews(
    client: AsyncClient,
    test_project: Project,
) -> None:
    home = Path(test_project.path)
    (home / "riders.tsv").write_bytes(b'team\tname\tnotes\nAST\tLee, Kim\t"two\tcells"\n')
    await ProjectClient(client).index(
        test_project.external_id, force_full=False, run_in_background=False
    )
    knowledge = KnowledgeClient(client, test_project.external_id)
    files = FileService(home, MarkdownProcessor(EntityParser(home)))
    runtime = RawDocumentRuntime(
        source_resolver=ApiDocumentSourceEntityResolver(knowledge),
        source_reader=LocalDocumentSourceReader(home),
        extractors=default_document_extractors(),
        writer=LocalRawDocumentWriter(files, knowledge),
    )

    result = await runtime.ingest(file_path="riders.tsv", observed_etag=None)
    sidecar = parse_document_markdown(await files.read_file_content(result.document_file_path))
    run = parse_document_ingestion_run_markdown(await files.read_file_content(result.run_file_path))

    assert result.document_file_path == "riders.tsv.md"
    assert sidecar.frontmatter.source.media_type == "text/tab-separated-values"
    assert sidecar.frontmatter.document is not None
    assert sidecar.frontmatter.document.kind == "tsv"
    assert run.frontmatter.ingestion is not None
    assert run.frontmatter.ingestion.pipeline_version == "tsv-raw-v1"
    # The comma stays inside its own cell and the quoted tab stays in one cell.
    assert "| AST | Lee, Kim | two\tcells |" in sidecar.body

    sidecar_before = (home / result.document_file_path).read_bytes()
    run_before = (home / result.run_file_path).read_bytes()
    reused = await runtime.ingest(file_path="riders.tsv", observed_etag=None)

    assert reused.document_created is False
    assert reused.run_created is False
    assert (home / result.document_file_path).read_bytes() == sidecar_before
    assert (home / result.run_file_path).read_bytes() == run_before
