"""What a v2 resolve reads from the database (#7009).

``/knowledge/resolve`` and ``/knowledge/links/resolve`` answer with scalar identity: the
external id, the numeric id, the permalink, the file path and the title. A caller that
wants the note reads it next, and that read hydrates observations and relations. These
tests index real linked notes and count the SQL a resolve runs, so eager loading the note
graph onto an identity answer fails a test instead of quietly repeating a read.

The control case reads the same note through ``GET /knowledge/entities/{uuid}`` and shows
the graph and the accepted checksum are still there, so the work moved off the resolve
rather than disappearing. The benchmark prints statements and bytes per call for both
endpoints and for the ``resolve_entity`` + ``get_entity`` pair ``bm_read`` runs; set
``BASIC_MEMORY_BENCHMARK_OUTPUT`` to append JSONL results.
"""

from dataclasses import dataclass
from pathlib import Path
import json
import os
import re
import time

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

from basic_memory import db
from basic_memory.mcp.clients import KnowledgeClient, ProjectClient
from basic_memory.models import Entity, Observation, Project, Relation
from basic_memory.repository.entity_repository import EntityRepository
from statement_traffic import TrafficLog, record_traffic

# --- Fixture notes ---

ALPHA_NOTE = """---
title: Alpha
type: note
---

# Alpha

Alpha is the note a resolve returns.

- [fact] Resolve answers from identity columns only.
- [decision] Reading a note hydrates its observation and relation graph.

## Relations

- relates_to [[Beta]]
"""

BETA_NOTE = """---
title: Beta
type: note
---

# Beta

- [fact] Beta is the relation target.
"""

ALPHA_BODY = "Alpha is the note a resolve returns."

# A statement that loads a note's graph: the observation and relation tables are read
# only by hydration, never by an identity lookup.
GRAPH_TABLE_READ = re.compile(r'\b(?:from|join)\s+"?(?:observation|relation)"?\b', re.IGNORECASE)


def graph_reads(log: TrafficLog) -> list[str]:
    """The statements that read a note's observations or relations."""
    return [
        statement.label for statement in log.statements if GRAPH_TABLE_READ.search(statement.sql)
    ]


# --- Measurement ---


@dataclass(frozen=True, slots=True)
class ResolveTraffic:
    """One resolve call and the statements it ran."""

    case: str
    status: int
    elapsed_ms: float
    log: TrafficLog


def resolve_url(project: Project) -> str:
    return f"/v2/projects/{project.external_id}/knowledge"


async def measure_resolve(
    engine: AsyncEngine,
    client: AsyncClient,
    project: Project,
    case: str,
    endpoint: str,
    payload: dict[str, object],
) -> ResolveTraffic:
    """Resolve through the HTTP route and record every statement it ran."""
    started = time.perf_counter()
    with record_traffic(engine) as log:
        response = await client.request("QUERY", f"{resolve_url(project)}/{endpoint}", json=payload)
    return ResolveTraffic(
        case=case,
        status=response.status_code,
        elapsed_ms=(time.perf_counter() - started) * 1000,
        log=log,
    )


def report(traffic: list[ResolveTraffic], backend: str) -> None:
    """Print statements, bytes and time per call."""
    print(f"\n=== resolve traffic: {backend} ===")
    for run in traffic:
        print(
            f"{run.case:>26}: {len(run.log.statements):3.1f} statements  "
            f"{run.log.rows:4.0f} rows  {run.log.bytes / 1024:7.1f} KiB  "
            f"{run.elapsed_ms:6.1f} ms"
        )

    output = os.environ.get("BASIC_MEMORY_BENCHMARK_OUTPUT")
    if output:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for run in traffic:
                record = {
                    "benchmark": "resolve_traffic",
                    "backend": backend,
                    "case": run.case,
                    "elapsed_ms": run.elapsed_ms,
                    "bytes": run.log.bytes,
                    "rows": run.log.rows,
                    "statements": len(run.log.statements),
                }
                handle.write(json.dumps(record) + "\n")


# --- Seeding ---


async def seed_linked_notes(client: AsyncClient, engine_factory, project: Project) -> Entity:
    """Write, index and verify two real notes: one with observations and a relation."""
    _, session_maker = engine_factory
    home = Path(project.path)
    (home / "alpha.md").write_text(ALPHA_NOTE, encoding="utf-8")
    (home / "beta.md").write_text(BETA_NOTE, encoding="utf-8")
    await ProjectClient(client).index(
        project.external_id, force_full=False, run_in_background=False
    )

    async with db.scoped_session(session_maker) as session:
        alpha = await EntityRepository(project_id=project.id).get_by_file_path(session, "alpha.md")
        if alpha is None:  # pragma: no cover - the index pass above wrote it
            raise AssertionError("alpha.md was not indexed")
        observations = await session.scalar(
            select(func.count()).select_from(Observation).where(Observation.entity_id == alpha.id)
        )
        relations = await session.scalar(
            select(func.count()).select_from(Relation).where(Relation.from_id == alpha.id)
        )
        beta = await EntityRepository(project_id=project.id).get_by_file_path(session, "beta.md")
        if beta is None:  # pragma: no cover - the index pass above wrote it
            raise AssertionError("beta.md was not indexed")
        assert observations == 2
        assert relations == 1
        # Detaching is fine: the caller only reads scalar columns, and a lazy load would
        # raise MissingGreenlet rather than silently answering with an empty graph.
        session.expunge(alpha)
    return alpha


# --- Tests ---


@pytest.mark.asyncio
async def test_resolve_returns_identity_without_reading_the_note_graph(
    client: AsyncClient,
    engine_factory,
    test_project: Project,
) -> None:
    """Every resolve path answers from identity columns, on both endpoints."""
    alpha = await seed_linked_notes(client, engine_factory, test_project)
    engine, _ = engine_factory

    cases: tuple[tuple[str, str, dict[str, object]], ...] = (
        ("resolve-external-id", "resolve", {"identifier": alpha.external_id, "strict": True}),
        ("resolve-permalink", "resolve", {"identifier": alpha.permalink, "strict": True}),
        ("resolve-title", "resolve", {"identifier": "Alpha", "strict": True}),
        ("resolve-path", "resolve", {"identifier": "alpha.md", "strict": True}),
        ("resolve-literal-path", "resolve", {"identifier": "alpha.md", "literal_path": True}),
        ("link-external-id", "links/resolve", {"identifier": alpha.external_id, "strict": True}),
        ("link-permalink", "links/resolve", {"identifier": alpha.permalink, "strict": True}),
        ("link-title", "links/resolve", {"identifier": "Alpha", "strict": True}),
        (
            "link-source-relative",
            "links/resolve",
            {"identifier": "./alpha.md", "source_path": "beta.md", "strict": True},
        ),
    )
    for case, endpoint, payload in cases:
        run = await measure_resolve(engine, client, test_project, case, endpoint, payload)
        assert run.status == 200, (case, run.status)
        # A cache hit would make the SQL assertion vacuous, so the resolve must have run
        # statements of its own.
        assert run.log.statements, f"{case}: the resolve read nothing from the database"
        assert not graph_reads(run.log), (case, graph_reads(run.log))


@pytest.mark.asyncio
async def test_reading_the_note_still_returns_content_and_graph(
    client: AsyncClient,
    engine_factory,
    test_project: Project,
) -> None:
    """The read that follows a resolve still hydrates the note, unchanged."""
    alpha = await seed_linked_notes(client, engine_factory, test_project)
    engine, _ = engine_factory
    knowledge = KnowledgeClient(client, test_project.external_id)

    with record_traffic(engine) as log:
        first = await knowledge.get_entity(alpha.external_id)
    second = await knowledge.get_entity(alpha.external_id)

    # The note comes back whole: accepted body, its graph lines and one revision.
    assert first.content is not None
    assert ALPHA_BODY in first.content
    assert "Resolve answers from identity columns only." in first.content
    assert "relates_to [[Beta]]" in first.content
    assert first.db_checksum
    assert first.db_checksum == second.db_checksum
    assert first.content == second.content
    # The read, unlike the resolve, does load the note's graph rows.
    assert graph_reads(log), "the read must still hydrate the note it returns"


@pytest.mark.asyncio
@pytest.mark.benchmark
async def test_benchmark_resolve_traffic(
    client: AsyncClient,
    engine_factory,
    test_project: Project,
    app_config,
) -> None:
    """Report what each resolve and the bm_read pair read, for before/after evidence."""
    alpha = await seed_linked_notes(client, engine_factory, test_project)
    engine, _ = engine_factory
    knowledge = KnowledgeClient(client, test_project.external_id)
    permalink = alpha.permalink
    assert permalink is not None

    traffic = [
        await measure_resolve(
            engine,
            client,
            test_project,
            "resolve-permalink",
            "resolve",
            {"identifier": permalink, "strict": True},
        ),
        await measure_resolve(
            engine,
            client,
            test_project,
            "link-permalink",
            "links/resolve",
            {"identifier": permalink, "strict": True},
        ),
    ]

    started = time.perf_counter()
    with record_traffic(engine) as read_log:
        resolved_id = await knowledge.resolve_entity(permalink, strict=True)
        read = await knowledge.get_entity(resolved_id)
    assert resolved_id == alpha.external_id
    assert read.content is not None
    traffic.append(
        ResolveTraffic(
            case="bm-read-resolve+get",
            status=200,
            elapsed_ms=(time.perf_counter() - started) * 1000,
            log=read_log,
        )
    )

    report(traffic, app_config.database_backend.value)

    # The resolve half must stay identity-only; the read half carries the graph.
    assert not graph_reads(traffic[0].log)
    assert not graph_reads(traffic[1].log)
    assert graph_reads(read_log), "bm_read must still hydrate the note it returns"
