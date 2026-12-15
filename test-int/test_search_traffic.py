"""How much a search reads from the database (#1746).

Basic Memory Cloud pays for, and bills, every byte Postgres sends to the application,
and search was most of that traffic: production searches moved megabytes because they
carried whole notes through ranking. These tests run real searches through the HTTP
route over notes the size of large production notes and count what came back.

The budget test runs in the ordinary suite. Two benchmarks seed larger projects:
``test_benchmark_search_traffic`` sweeps every retrieval mode at production note sizes on
``BASIC_MEMORY_SEARCH_TRAFFIC_NOTES`` notes, and
``test_benchmark_search_traffic_by_metadata_and_corpus`` sweeps corpus sizes with
production-sized frontmatter. Both print per-phase totals and the statements that returned
the most bytes.

``test_frontmatter_metadata_rides_the_page_and_not_the_candidate_pool`` answers the
follow-up question (#1746): with production-sized frontmatter, do deep pages and wide
candidate pools drag that frontmatter into reads that never return it? Every figure is
attributed to a search phase (see ``PHASE_FRAGMENTS``) so a byte can be traced to the
read that paid for it.
"""

import json
import os
import random
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncEngine

from basic_memory import db
from basic_memory.mcp.clients.search import SearchClient
from basic_memory.models import Entity
from basic_memory.models.project import Project
from basic_memory.repository.search_reader import TOP_CHUNKS_PER_RESULT
from basic_memory.schemas.search import (
    SearchItemType,
    SearchQuery,
    SearchResponse,
    SearchRetrievalMode,
)
from basic_memory.services.search_service import SearchService
from statement_traffic import StatementTraffic, TrafficLog, record_traffic

# --- Fixture notes ---

# Production's large project averaged 41,522 characters of note text (#1746).
NOTE_CHARS = 40_000
OBSERVATIONS_PER_NOTE = 20
PAGE_SIZE = 10
# The wide page a deep page must agree with: same page size, fetched in one request.
WIDE_PAGE_SIZE = 3 * PAGE_SIZE
# The sweep corpus: short enough to seed hundreds of notes with vectors inside a
# benchmark's timeout, long enough that a note still owns a handful of chunks.
SWEEP_NOTE_CHARS = 3_000
SWEEP_NOTE_COUNT = 60
# Production notes carry written frontmatter -- a summary, tags, a status -- not the
# two short keys a traffic fixture used to seed. A kilobyte is the reported size.
METADATA_BYTES = 1024
VOCABULARY = (
    "search index vector chunk embedding ranking fusion query note project memory graph "
    "relation observation schema migration postgres sqlite token session context agent "
    "retrieval latency transfer bytes budget excerpt snippet window filter predicate"
).split()
QUERIES = (
    "vector chunk ranking",
    "how does the agent keep session context",
    "postgres migration budget",
)


def note_content(index: int, chars: int = NOTE_CHARS) -> str:
    """A note of about ``chars`` characters with observations and a relation."""
    words = random.Random(index)
    observations = "\n".join(
        f"- [fact] {' '.join(words.choices(VOCABULARY, k=12))}"
        for _ in range(OBSERVATIONS_PER_NOTE)
    )
    sections: list[str] = []
    length = 0
    while length < chars:
        paragraph = " ".join(words.choices(VOCABULARY, k=120)) + "."
        sections.append(f"## Section {len(sections)}\n\n{paragraph}")
        length += len(paragraph)
    body = "\n\n".join(sections)
    return (
        f"# Traffic Note {index}\n\n{body}\n\n## Observations\n{observations}\n\n"
        f"## Relations\n- relates_to [[Traffic Note {(index + 1) % 1000}]]\n"
    )


def note_metadata(index: int, *, minimum_bytes: int = METADATA_BYTES) -> dict[str, object]:
    """Frontmatter of at least ``minimum_bytes`` serialized bytes, shaped like a note's.

    A note's frontmatter is stored on the entity row (``entity.entity_metadata``); the
    search index row carries only its note type and tags. The summary repeats until the
    value clears the floor, so the bytes a page hydration reads are the ones measured.
    """
    words = random.Random(index).choices(VOCABULARY, k=12)
    sentence = f"Note {index} covers {', '.join(words)}."
    summary = sentence
    metadata: dict[str, object] = {
        "tags": ["traffic", "frontmatter"],
        "status": "active",
        "summary": summary,
    }
    while len(json.dumps(metadata)) < minimum_bytes:
        summary = f"{summary} {sentence}"
        metadata["summary"] = summary
    return metadata


def note_permalink(index: int) -> str:
    """The permalink ``seed_notes`` gives the note at ``index``."""
    return f"traffic/note-{index:05d}"


async def seed_notes(
    search_service: SearchService,
    count: int,
    *,
    start: int = 0,
    chars: int = NOTE_CHARS,
    metadata_bytes: int = 0,
) -> list[Entity]:
    """Index ``count`` notes with vectors, from ``start``, the way a sync would.

    ``metadata_bytes`` seeds production-sized frontmatter on each entity row, which is
    where a note's frontmatter lives. Returns the created entities so a test can rewrite
    their metadata and measure the difference.
    """
    entities: list[Entity] = []
    for index in range(start, start + count):
        permalink = note_permalink(index)
        async with db.scoped_session(search_service.session_maker) as session:
            entity = await search_service.entity_repository.create(
                session,
                {
                    "title": f"Traffic Note {index}",
                    "note_type": "note",
                    "entity_metadata": (
                        note_metadata(index, minimum_bytes=metadata_bytes)
                        if metadata_bytes
                        else {"tags": ["traffic"], "status": "active"}
                    ),
                    "content_type": "text/markdown",
                    "permalink": permalink,
                    "file_path": f"{permalink}.md",
                },
            )
        await search_service.index_entity_data(entity, content=note_content(index, chars))
        await search_service.sync_entity_vectors(entity.id)
        entities.append(entity)
    return entities


# --- Measuring a search ---


@dataclass(frozen=True, slots=True)
class SearchTraffic:
    case: str
    results: int
    has_more: bool
    permalinks: tuple[str, ...]
    elapsed_ms: float
    log: TrafficLog


async def measure_search(
    engine: AsyncEngine,
    client: AsyncClient,
    project: Project,
    mode: SearchRetrievalMode,
    text: str,
    *,
    filtered: bool = True,
    page: int = 1,
    page_size: int = PAGE_SIZE,
) -> SearchTraffic:
    """Run one search through the HTTP route and record every statement it ran."""
    # The MCP tool sends entity_types=["entity"] when the caller names no types, which
    # makes every default search a filtered one; ``filtered=False`` is a direct API
    # call with no filters. min_similarity=0 keeps every vector match: the test
    # embedder is a hash, and a threshold would hide the vector leg.
    query = SearchQuery(
        text=text,
        retrieval_mode=mode,
        entity_types=[SearchItemType.ENTITY] if filtered else None,
        min_similarity=0.0,
    )
    started = time.perf_counter()
    with record_traffic(engine) as log:
        response = await SearchClient(client, project.external_id).search(
            query.model_dump(mode="json", exclude_none=True), page=page, page_size=page_size
        )
    case = f"{mode.value} p{page}/n{page_size}"
    return SearchTraffic(
        case=case if filtered else f"{case} unfiltered",
        results=len(response.results),
        has_more=response.has_more,
        permalinks=_permalinks(response),
        elapsed_ms=(time.perf_counter() - started) * 1000,
        log=log,
    )


def _permalinks(response: SearchResponse) -> tuple[str, ...]:
    """Each result's permalink, in ranked order; the route always sets one."""
    permalinks: list[str] = []
    for result in response.results:
        assert result.permalink is not None, f"{result.type} result has no permalink"
        permalinks.append(result.permalink)
    return tuple(permalinks)


def _one_line(statement: StatementTraffic) -> str:
    """A statement's SQL on one line, so a fragment can match across a line break."""
    return " ".join(statement.sql.split())


# First match wins. A statement is filed under the earliest phase whose fragment it
# contains, which is why the text reads come before the index reads they also mention.
PHASE_FRAGMENTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # The page's own note text: capped snippets and matched chunk passages.
    ("page_text", ("chunk_text FROM search_vector_chunks", "substr(")),
    # Nearest-neighbour retrieval: sqlite-vec's MATCH or pgvector's <=> operator.
    ("retrieval", ("embedding MATCH", "<=>")),
    # Candidate-pool rows: every search_index read that ranks or filters.
    ("candidate_rows", ("FROM search_index",)),
    # Hydrating the returned rows into the response: entity rows and their graph.
    (
        "page_hydration",
        ("entity.entity_metadata", "FROM observation", "FROM relation", "FROM project"),
    ),
    # How current the semantic index is, read once per response.
    (
        "index_state",
        ("max(entity.updated_at)", "min(entity.updated_at)", "FROM search_vector_chunks"),
    ),
)

PHASES: tuple[str, ...] = tuple(phase for phase, _ in PHASE_FRAGMENTS) + ("other",)


def phase_of(statement: StatementTraffic) -> str:
    """The phase that ran one statement: the first ``PHASE_FRAGMENTS`` entry it matches."""
    sql = _one_line(statement)
    for phase, fragments in PHASE_FRAGMENTS:
        if any(fragment in sql for fragment in fragments):
            return phase
    return "other"


def phase_totals(log: TrafficLog) -> dict[str, tuple[int, int]]:
    """Bytes and rows per phase, every phase listed; unmatched statements are ``other``.

    ``other`` is printed rather than dropped: a fragment that stops matching would
    otherwise move bytes out of the report silently.
    """
    bytes_by_phase: Counter[str] = Counter()
    rows_by_phase: Counter[str] = Counter()
    for statement in log.statements:
        phase = phase_of(statement)
        bytes_by_phase[phase] += statement.bytes
        rows_by_phase[phase] += statement.rows
    return {phase: (bytes_by_phase[phase], rows_by_phase[phase]) for phase in PHASES}


def statements_containing(log: TrafficLog, *fragments: str) -> list[StatementTraffic]:
    """The recorded statements whose one-line SQL contains every fragment."""
    return [
        statement
        for statement in log.statements
        if all(fragment in _one_line(statement) for fragment in fragments)
    ]


def report(
    traffic: list[SearchTraffic],
    note_count: int,
    backend: str,
    *,
    note_chars: int = NOTE_CHARS,
    metadata_bytes: int = 0,
) -> None:
    """Print per-case phase totals and the statements that moved the most bytes.

    ``bytes`` are decoded Python value sizes. On Postgres ``wire≈`` adds the asyncpg
    DataRow framing; SQLite is in process, so it has no network egress to estimate.
    """
    print(
        f"\n=== search traffic: {backend}, {note_count} notes x {note_chars} chars, "
        f"{metadata_bytes} B frontmatter ==="
    )
    for case in dict.fromkeys(run.case for run in traffic):
        runs = [run for run in traffic if run.case == case]
        mean_bytes = sum(run.log.bytes for run in runs) / len(runs)
        mean_rows = sum(run.log.rows for run in runs) / len(runs)
        mean_statements = sum(len(run.log.statements) for run in runs) / len(runs)
        mean_ms = sum(run.elapsed_ms for run in runs) / len(runs)
        print(
            f"{case:>17}: {mean_bytes / 1024:8.1f} KiB  {mean_rows:6.0f} rows  "
            f"{mean_statements:5.1f} statements  {mean_ms:7.1f} ms per search"
        )
        for phase, (phase_bytes, phase_rows) in phase_totals(runs[-1].log).items():
            print(f"         {phase:>16} {phase_bytes / 1024:9.1f} KiB  {phase_rows:6d} rows")
        # A fragment that stops matching would file those bytes under "other"; name
        # them, so the table is checked on every run instead of silently drifting.
        unmatched = list(
            dict.fromkeys(
                _one_line(statement)
                for statement in runs[-1].log.statements
                if phase_of(statement) == "other"
            )
        )
        for sql in unmatched[:3]:
            print(f"         {'unmatched':>16} {sql[:120]}")
        if len(unmatched) > 3:
            print(f"         {'':>16} ... and {len(unmatched) - 3} more")
        if backend == "postgres":
            mean_wire = sum(run.log.wire_bytes for run in runs) / len(runs)
            print(
                f"         {'wire≈':>16} {mean_wire / 1024:9.1f} KiB  "
                "asyncpg DataRow estimate, a lower bound"
            )
        else:
            print(f"         {'wire≈':>16} {'in-process driver, no network egress':>9}")
        for label, size in runs[-1].log.largest(5):
            print(f"         {size / 1024:10.1f} KiB  {label}")

    output = os.environ.get("BASIC_MEMORY_BENCHMARK_OUTPUT")
    if output:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            for run in traffic:
                record = {
                    "benchmark": "search_traffic",
                    "backend": backend,
                    "notes": note_count,
                    "note_chars": note_chars,
                    "metadata_bytes": metadata_bytes,
                    "case": run.case,
                    "elapsed_ms": run.elapsed_ms,
                    "bytes": run.log.bytes,
                    # SQLite is in process: it has no network egress to estimate, so the
                    # artifact says null rather than repeating the decoded size as egress.
                    "wire_bytes": run.log.wire_bytes if backend == "postgres" else None,
                    "rows": run.log.rows,
                    "statements": len(run.log.statements),
                }
                handle.write(json.dumps(record) + "\n")


# --- Tests ---


@pytest.mark.asyncio
# Each note is cut into over a hundred chunks; Postgres takes seconds to seed one.
@pytest.mark.timeout(600)
async def test_search_reads_bounded_text_per_page(
    engine_factory, client: AsyncClient, test_project: Project, search_service, app_config
):
    """A page of results reads about a page of text, not the notes it ranked."""
    # Two more notes than a page, so every page is full.
    note_count = PAGE_SIZE + 2
    await seed_notes(search_service, note_count)
    engine, _ = engine_factory

    traffic = [
        await measure_search(engine, client, test_project, mode, QUERIES[0])
        for mode in SearchRetrievalMode
    ]
    report(traffic, note_count, app_config.database_backend.value)

    corpus_bytes = note_count * NOTE_CHARS
    for run in traffic:
        assert run.results == PAGE_SIZE
        # Every note in the project matches; a search that ranked by note text would
        # read most of the corpus. A page of capped snippets and excerpts is far less.
        assert run.log.bytes < corpus_bytes / 4, (run.case, run.log.largest())
        # Notes here hold dozens of chunks each. The vector index ranks the window's
        # rows once and the page's excerpts once; a widening window would read again.
        # Nearest-neighbour queries: sqlite-vec's MATCH or pgvector's <=> operator.
        vector_reads = [
            statement
            for statement in run.log.statements
            if "embedding MATCH" in statement.sql or "<=>" in statement.sql
        ]
        assert len(vector_reads) <= 2, (run.case, [s.label for s in vector_reads])


@pytest.mark.asyncio
# Each note is cut into over a hundred chunks; Postgres takes seconds to seed one.
@pytest.mark.timeout(600)
async def test_a_page_reads_text_for_its_rows_and_not_its_probe_row(
    engine_factory, client: AsyncClient, test_project: Project, search_service, app_config
):
    """A page ranks one row past itself but hydrates only the rows it returns (#1746).

    has_more costs a probe row: retrieval reads limit = page_size + 1. Before the
    display limit, the route also hydrated that row -- a capped snippet plus up to
    TOP_CHUNKS_PER_RESULT chunk texts, read and then sliced away. The page and its
    counts are unchanged; only the discarded row's text reads are gone.
    """
    # Two more notes than a page, so every page is full and has a probe row behind it.
    note_count = PAGE_SIZE + 2
    await seed_notes(search_service, note_count)
    engine, _ = engine_factory

    runs: list[tuple[SearchRetrievalMode, int, int, SearchTraffic]] = []
    for mode in (SearchRetrievalMode.VECTOR, SearchRetrievalMode.HYBRID):
        for page_size in (1, PAGE_SIZE):
            for page in (1, 2) if page_size == 1 else (1,):
                runs.append(
                    (
                        mode,
                        page_size,
                        page,
                        await measure_search(
                            engine,
                            client,
                            test_project,
                            mode,
                            QUERIES[0],
                            page=page,
                            page_size=page_size,
                        ),
                    )
                )
    report([run for *_, run in runs], note_count, app_config.database_backend.value)

    for mode, page_size, page, run in runs:
        assert len(run.permalinks) == page_size, (run.case, run.permalinks)
        # Twelve notes match, so every page here has more behind it.
        assert run.has_more is True, run.case
        # One snippet per returned row: the page, never the probe row behind it.
        snippet_reads = [
            statement
            for statement in run.log.statements
            if "substr(" in statement.sql and "id IN (" in statement.sql
        ]
        assert sum(statement.rows for statement in snippet_reads) == page_size, (
            run.case,
            [statement.label for statement in snippet_reads],
        )
        # At most one excerpt per returned row, and none for the probe row.
        chunk_reads = [
            statement
            for statement in run.log.statements
            if "chunk_text FROM search_vector_chunks" in statement.sql
        ]
        assert sum(statement.rows for statement in chunk_reads) <= (
            page_size * TOP_CHUNKS_PER_RESULT
        ), (run.case, [statement.label for statement in chunk_reads])

    # Page 1 plus page 2 at page size 1 are the leading rows of a page of ten: the
    # display limit changed what a row carries, never which rows rank where.
    for mode in (SearchRetrievalMode.VECTOR, SearchRetrievalMode.HYBRID):
        singles = [
            run for run_mode, page_size, _, run in runs if run_mode is mode and page_size == 1
        ]
        [wide] = [
            run
            for run_mode, page_size, _, run in runs
            if run_mode is mode and page_size == PAGE_SIZE
        ]
        assert singles[0].permalinks + singles[1].permalinks == wide.permalinks[:2], mode


@pytest.mark.asyncio
@pytest.mark.timeout(600)
async def test_frontmatter_metadata_rides_the_page_and_not_the_candidate_pool(
    engine_factory, client: AsyncClient, test_project: Project, search_service, app_config
):
    """A note's frontmatter costs the page that returns it, never a candidate read.

    A note's frontmatter is stored on its entity row, and a note's search_index row
    carries only its note type and tags. Ranking reads ids, scores and stored lengths,
    so a kilobyte of frontmatter per note must not enter a candidate pool -- and a deep
    page must rank the same rows as a wide page at the same size, for the same cost.
    """
    entities = await seed_notes(search_service, SWEEP_NOTE_COUNT, chars=SWEEP_NOTE_CHARS)
    engine, _ = engine_factory
    backend = app_config.database_backend.value

    async def search(page: int, page_size: int) -> SearchTraffic:
        return await measure_search(
            engine,
            client,
            test_project,
            SearchRetrievalMode.HYBRID,
            QUERIES[0],
            page=page,
            page_size=page_size,
        )

    page1 = await search(1, PAGE_SIZE)
    page3 = await search(3, PAGE_SIZE)
    wide = await search(1, WIDE_PAGE_SIZE)
    # The seeded notes carry the small frontmatter a fixture used to seed; the A/B
    # below gives them production-sized frontmatter and measures the same page again.
    report([page1, page3, wide], SWEEP_NOTE_COUNT, backend, note_chars=SWEEP_NOTE_CHARS)

    for run, expected in ((page1, PAGE_SIZE), (page3, PAGE_SIZE), (wide, WIDE_PAGE_SIZE)):
        assert len(run.permalinks) == expected, (run.case, run.permalinks)
        # All 60 notes match, so every page here has more behind it.
        assert run.has_more is True, run.case
    # A deep page at one page size is a slice of the wide page: same ranking, no drift.
    assert page1.permalinks == wide.permalinks[:PAGE_SIZE], (page1.case, wide.case)
    assert page3.permalinks == wide.permalinks[2 * PAGE_SIZE : 3 * PAGE_SIZE], (
        page3.case,
        wide.case,
    )
    assert len(set(page1.permalinks + page3.permalinks)) == 2 * PAGE_SIZE

    # Every candidate read projects the search row itself, and none of them carries
    # note text: a row read that mentions content_snippet selects it as NULL. The page's
    # own snippet read touches the same table and is measured separately below.
    candidate_reads = [
        statement
        for statement in statements_containing(page1.log, "FROM search_index")
        if "substr(" not in _one_line(statement)
    ]
    assert candidate_reads, page1.log.largest(5)
    for statement in candidate_reads:
        sql = _one_line(statement)
        if "content_snippet" in sql:
            assert "NULL AS content_snippet" in sql, statement.label
        assert "entity_metadata" not in sql, statement.label
    # A candidate row carries the search row's own metadata (note type, tags), never
    # the entity's frontmatter, which is the kilobyte this test seeds.
    assert any("metadata" in _one_line(statement) for statement in candidate_reads), [
        statement.label for statement in candidate_reads
    ]
    # The pool is the corpus, not a page: ranking considered every note here.
    assert max(statement.rows for statement in candidate_reads) > PAGE_SIZE, [
        (statement.rows, statement.label) for statement in candidate_reads
    ]

    for run in (page1, page3):
        # One snippet per returned row, never one for the probe row behind it.
        snippet_reads = statements_containing(run.log, "substr(", "id IN (")
        assert sum(statement.rows for statement in snippet_reads) == PAGE_SIZE, (
            run.case,
            [statement.label for statement in snippet_reads],
        )
        # At most one excerpt per returned row, on a deep page of a large pool too.
        chunk_reads = statements_containing(run.log, "chunk_text FROM search_vector_chunks")
        assert sum(statement.rows for statement in chunk_reads) <= (
            PAGE_SIZE * TOP_CHUNKS_PER_RESULT
        ), (run.case, [statement.label for statement in chunk_reads])
        vector_reads = statements_containing(run.log, "embedding MATCH") + statements_containing(
            run.log, "<=>"
        )
        assert len(vector_reads) <= 2, (run.case, [s.label for s in vector_reads])

    # The page's entity rows are hydrated once, and only for the rows returned.
    metadata_reads = statements_containing(page1.log, "entity.entity_metadata")
    assert sum(statement.rows for statement in metadata_reads) == PAGE_SIZE, [
        (statement.rows, statement.label) for statement in metadata_reads
    ]

    # Trigger: the same page, with 1 KiB of frontmatter on every seeded entity.
    # Why: only the derived entity row changes here; the canonical markdown is
    #      untouched, because the bytes measured are the row's own column.
    # Outcome: the page hydration reads exactly the difference for the rows it returned.
    baseline_bytes = {
        note_permalink(index): len(json.dumps(entity.entity_metadata))
        for index, entity in enumerate(entities)
    }
    saturated_bytes: dict[str, int] = {}
    async with db.scoped_session(search_service.session_maker) as session:
        for index, entity in enumerate(entities):
            frontmatter = note_metadata(index, minimum_bytes=METADATA_BYTES)
            saturated_bytes[note_permalink(index)] = len(json.dumps(frontmatter))
            await search_service.entity_repository.update(
                session, entity.id, {"entity_metadata": frontmatter}
            )
    # The fixture floor is the serialized value, keys included; the seeded notes were
    # smaller, so expected growth is the difference, never the raw floor.
    assert min(saturated_bytes.values()) >= METADATA_BYTES, min(saturated_bytes.values())
    after = await search(1, PAGE_SIZE)
    report(
        [after],
        SWEEP_NOTE_COUNT,
        backend,
        note_chars=SWEEP_NOTE_CHARS,
        metadata_bytes=METADATA_BYTES,
    )

    assert after.permalinks == page1.permalinks, after.case
    # Equality is the point: frontmatter never enters a candidate read or a text read.
    assert phase_totals(after.log)["candidate_rows"] == phase_totals(page1.log)["candidate_rows"]
    assert phase_totals(after.log)["page_text"] == phase_totals(page1.log)["page_text"]
    assert phase_totals(after.log)["retrieval"] == phase_totals(page1.log)["retrieval"]
    grew = sum(
        statement.bytes for statement in statements_containing(after.log, "entity.entity_metadata")
    ) - sum(
        statement.bytes for statement in statements_containing(page1.log, "entity.entity_metadata")
    )
    # Tied to the notes this page returned, so a different page-1 ranking cannot make
    # the bound stricter than the frontmatter it hydrates.
    expected_growth = sum(
        saturated_bytes[permalink] - baseline_bytes[permalink] for permalink in page1.permalinks
    )
    assert grew >= expected_growth, (grew, expected_growth)


@pytest.mark.asyncio
@pytest.mark.benchmark
# Seeding hundreds of notes with vectors outlasts the suite's 120 s default.
@pytest.mark.timeout(1800)
async def test_benchmark_search_traffic_by_metadata_and_corpus(
    engine_factory, client: AsyncClient, test_project: Project, search_service, app_config
):
    """Report search transfer as the corpus and the frontmatter grow (#1746).

    Candidate pools are corpus-capped: each retrieval leg asks for ``(limit + offset) * 10``
    rows, and hybrid runs two legs, so the ``candidate_rows`` phase reports twice that --
    220 rows at page 1 of 300 notes and 600 at page 3. Both legs stop at the corpus size, so
    page 1 of 60 notes already reads 120 rows, and a pool larger than the corpus needs more
    seeded notes than 300.

    ``BASIC_MEMORY_SEARCH_TRAFFIC_CORPORA`` sets the sizes ("60,300" by default) and
    ``BASIC_MEMORY_SEARCH_TRAFFIC_METADATA_BYTES`` the frontmatter size. Nothing is
    asserted about time: elapsed is reported, never gated.
    """
    corpora = sorted(
        {
            int(size)
            for size in os.environ.get("BASIC_MEMORY_SEARCH_TRAFFIC_CORPORA", "60,300").split(",")
        }
    )
    for size in corpora:
        assert size >= PAGE_SIZE + 2, f"corpus of {size} notes cannot fill a page plus a probe row"
    metadata_bytes = int(
        os.environ.get("BASIC_MEMORY_SEARCH_TRAFFIC_METADATA_BYTES", str(METADATA_BYTES))
    )
    engine, _ = engine_factory
    backend = app_config.database_backend.value

    seeded = 0
    for size in corpora:
        await seed_notes(
            search_service,
            size - seeded,
            start=seeded,
            chars=SWEEP_NOTE_CHARS,
            metadata_bytes=metadata_bytes,
        )
        seeded = size
        traffic = [
            await measure_search(
                engine,
                client,
                test_project,
                SearchRetrievalMode.HYBRID,
                QUERIES[0],
                page=page,
                page_size=PAGE_SIZE,
            )
            for page in (1, 3)
        ]
        report(
            traffic,
            size,
            backend,
            note_chars=SWEEP_NOTE_CHARS,
            metadata_bytes=metadata_bytes,
        )


@pytest.mark.asyncio
@pytest.mark.benchmark
# Seeding a few hundred 40 KB notes with vectors outlasts the suite's 120 s default.
@pytest.mark.timeout(1800)
async def test_benchmark_search_traffic(
    engine_factory, client: AsyncClient, test_project: Project, search_service, app_config
):
    """Report the bytes each retrieval mode reads on a large project."""
    note_count = int(os.environ.get("BASIC_MEMORY_SEARCH_TRAFFIC_NOTES", "300"))
    await seed_notes(search_service, note_count)
    engine, _ = engine_factory

    traffic = [
        await measure_search(engine, client, test_project, mode, text)
        for mode in SearchRetrievalMode
        for text in QUERIES
    ]
    # Without filters Postgres takes the approximate HNSW scan instead of ranking the
    # admitted chunks exactly.
    traffic += [
        await measure_search(
            engine, client, test_project, SearchRetrievalMode.HYBRID, text, filtered=False
        )
        for text in QUERIES
    ]
    report(traffic, note_count, app_config.database_backend.value)
