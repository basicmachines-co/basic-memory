"""How many round trips each core note tool makes to the database (#1774).

#7009 measured the redundant work behind #7237 and #7239, but nothing in the suite
held the per-tool counts afterwards: a tool could quietly grow another query, or a
read could hydrate a graph it already returned, and only a benchmark nobody runs
would notice. These tests call the real ``bm_*`` tools on a fixed, four-note project
and count what each one asked the database for.

Two numbers per call, measured separately:

- **statements**: every statement executed through the DBAPI, counted from
  SQLAlchemy's ``before_cursor_execute`` event. PRAGMA statements are excluded:
  SQLite runs connection setup pragmas and ``PRAGMA foreign_keys=ON`` per session,
  which is not tool work and has no Postgres counterpart.
- **transaction starts**: every transaction opened on a pooled connection, counted
  from SQLAlchemy's ``begin`` event. These are transaction starts, not sessions, and
  not savepoints.

Seeding, the background drains, and the assertions after each call run outside the
recorder. The first call after seeding is the measured one, with no warm-up: a
per-request cache added later could lower a later caller's count, and cannot make
this first measurement hide a regression.

The budgets below were measured on current ``main`` on both backends, not copied
from the #7237 table, which predates the identity-only resolve (#7009) and the
#2322/#2324/#2335 reductions. A read that measures roughly 31 statements again is
not a new baseline: suspect the recorder is spanning two calls.

Measured 2026-12-14, three runs per backend, each run measuring the case twice
(statements / transaction starts):

| case                  | sqlite            | postgres          |
|-----------------------|-------------------|-------------------|
| bm_read/full          | 17/6, 17/6        | 17/6, 17/6        |
| bm_read/metadata      | 17/6, 17/6        | 17/6, 17/6        |
| bm_list/root          | 9/3, 9/3          | 9/3, 9/3          |
| bm_list/folder        | 4/3, 4/3          | 4/3, 4/3          |
| bm_search/text        | 12/6, 12/6        | 13/6, 13/6        |
| bm_search/hybrid      | 26/11, 24/11      | 18/8, 18/8        |
| bm_context/depth1     | 20/9, 20/9        | 20/9, 20/9        |
| bm_context/summaries  | 17/7, 17/7        | 17/7, 17/7        |
| bm_write/create       | 173/60, 173/60    | 153/54, 153/54    |
| bm_edit/find_replace  | 273/86, 269/85    | 258/83, 254/82    |

The `bm_context/summaries` row was measured on 2026-12-17 with two runs per backend.
It asks for author-written frontmatter summaries (`compact=True,
include_summaries=True`) and asserts, inside the same test, that the same call
without the flag made the same number of round trips: the summary rides the entity
hydration batch the server already runs, so it adds no statement and no transaction.

The second hybrid run measured two statements fewer than the first on SQLite, so
the table records both; the assertion takes the larger run rather than requiring the
two to be equal.

The tools are called directly, as an MCP client would call them after framing: the
MCP transport adds no SQL, and calling the function keeps the server lifespan out of
the measurement.
"""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field

import pytest
import pytest_asyncio
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from basic_memory import db
from basic_memory.config import BasicMemoryConfig
from basic_memory.index.local_schedulers import drain_background_tasks
from basic_memory.index.note_content_materialization import drain_pending_materializations
from basic_memory.mcp.tools import bm_context, bm_edit, bm_list, bm_read, bm_search, bm_write
from basic_memory.models import Project
from basic_memory.repository.semantic_runtime import semantic_runtime_available
from basic_memory.runtime.api_container import resolve_container

# --- Fixture notes ---

# Four small notes: a read target with observations and a relation, its relation
# target, and two notes under a folder so bm_list has a folder and a subfolder to
# name. Nothing here is generated at runtime, so a count cannot drift with the clock.
ALPHA = """---
title: Alpha
type: note
summary: Alpha is the note a context scan can summarize.
---

# Alpha

Alpha is the note a read returns.

- [fact] The round-trip guard reads this line back.
- [fact] A second observation gives the note a graph row to hydrate.

## Relations

- relates_to [[Beta]]
"""

BETA = """---
title: Beta
type: note
---

# Beta

- [fact] Beta is the relation target.
"""

GAMMA = """---
title: Gamma
type: note
---

# Gamma

- [fact] Gamma lives under the notes folder.
"""

DELTA = """---
title: Delta
type: note
---

# Delta

- [fact] Delta lives one folder deeper.
"""

ALPHA_BODY = "Alpha is the note a read returns."
ALPHA_OBSERVATION = "The round-trip guard reads this line back."
# Alpha's author-written frontmatter summary: returned only when a caller asks for it.
ALPHA_SUMMARY = "Alpha is the note a context scan can summarize."

# A one-shot find_replace must not be replayed against the same text: the second run
# would find zero occurrences and raise, turning a repeat into a false regression.
# Two distinct sentences, each unique in ALPHA, give the two recorded runs a target.
EDIT_TARGET_1 = ALPHA_BODY
EDIT_TARGET_2 = "A second observation gives the note a graph row to hydrate."

# A SQLite session issues PRAGMA foreign_keys=ON before its first statement, and a
# new pooled connection issues its setup pragmas; neither is tool work.
PRAGMA = re.compile(r"\s*pragma\b", re.IGNORECASE)

# --- Recorder ---


@dataclass(slots=True)
class RoundTrips:
    """One measured call: the statements it ran and the transactions it started."""

    # Statement text is kept for failure messages only; no test asserts on SQL.
    statements: list[str] = field(default_factory=list)
    transactions: int = 0

    @property
    def statement_count(self) -> int:
        return len(self.statements)


@contextmanager
def count_round_trips(engine: AsyncEngine) -> Iterator[RoundTrips]:
    """Count the statements and transaction starts on ``engine`` while the block runs."""
    round_trips = RoundTrips()

    def before_cursor_execute(conn, cursor, statement, parameters, execution_context, executemany):
        # Trigger: a new SQLite connection or a new scoped session sets its pragmas.
        # Why: connection setup is not tool work, and Postgres has no equivalent
        #      statements, so counting them would make the backends incomparable and
        #      let a connection-pool change move a budget.
        # Outcome: both backends count only statements the tool's own queries run.
        if PRAGMA.match(statement):
            return
        round_trips.statements.append(statement)

    def begin(conn):
        round_trips.transactions += 1

    sync_engine = engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", before_cursor_execute)
    event.listen(sync_engine, "begin", begin)
    try:
        yield round_trips
    finally:
        event.remove(sync_engine, "before_cursor_execute", before_cursor_execute)
        event.remove(sync_engine, "begin", begin)


# --- Seeding ---


async def settle_background_work() -> None:
    """Wait for queued materialization and relation work, so no later statement is theirs."""
    async with asyncio.timeout(90):
        await drain_pending_materializations()
        await drain_background_tasks()


@pytest_asyncio.fixture
async def seeded_project(
    client, test_project: Project, search_service, app_config: BasicMemoryConfig
) -> Project:
    """Write the four fixture notes with the real tool and prove they landed."""
    notes = {
        "alpha.md": ALPHA,
        "beta.md": BETA,
        "notes/gamma.md": GAMMA,
        "notes/deep/delta.md": DELTA,
    }
    for identifier, content in notes.items():
        written = await bm_write(identifier=identifier, content=content, project=test_project.name)
        assert isinstance(written, str), written
        assert written.startswith("Created "), written
    await settle_background_work()

    # A broken seed must fail here, loudly, rather than measure an empty project.
    listing = await bm_list(path="notes", output_format="json", project=test_project.name)
    assert isinstance(listing, dict), listing
    names = {node["name"] for node in listing["nodes"]}
    assert {"gamma.md", "deep"} <= names, names

    alpha = await bm_read("alpha.md", output_format="json", project=test_project.name)
    assert isinstance(alpha, dict), alpha
    assert alpha["content"].count("- [fact]") == 2, alpha["content"]

    # Trigger: a future test environment injects a read cache into the container.
    # Why: a cached read answers without SQL, which would make every ceiling below
    #      vacuous while still passing.
    # Outcome: the measurement fails loudly instead of passing on cache hits.
    assert resolve_container().read_cache is None, "a read cache would hide the reads"
    return test_project


# --- Budgets ---


@dataclass(frozen=True, slots=True)
class Measured:
    """One tool call's round trips, on one backend."""

    case: str
    statements: int
    transactions: int
    backend: str

    def label(self) -> str:
        return f"{self.case} on {self.backend}: {self.statements} statements, {self.transactions} transactions"


async def measure[T](
    engine: AsyncEngine,
    app_config: BasicMemoryConfig,
    case: str,
    call: Callable[[], Awaitable[T]],
) -> tuple[T, Measured]:
    """Run one tool call and record the round trips it made."""
    backend = app_config.database_backend.value
    with count_round_trips(engine) as round_trips:
        result = await call()
    return result, Measured(
        case=case,
        statements=round_trips.statement_count,
        transactions=round_trips.transactions,
        backend=backend,
    )


def check_budget(case: str, runs: list[Measured]) -> None:
    """Assert every run stayed inside the case's budgets and did real work."""
    assert runs, case
    backend = runs[0].backend
    for run in runs:
        # A listener on the wrong engine, or one removed too early, counts zero and
        # would pass every ceiling; a tool call always runs at least one statement.
        assert run.statements > 0, f"{run.label()}: nothing was recorded, is the recorder attached?"
        assert run.transactions > 0, f"{run.label()}: no transaction start was recorded"
    statements = max(run.statements for run in runs)
    transactions = max(run.transactions for run in runs)
    statement_budget = STATEMENT_BUDGETS[case][backend]
    transaction_budget = TRANSACTION_BUDGETS[case][backend]
    measured = ", ".join(f"{run.statements}/{run.transactions}" for run in runs)
    assert statements <= statement_budget, (
        f"{case}: {statements} statements on {backend} (measured {measured}, "
        f"budget {statement_budget}; sqlite {STATEMENT_BUDGETS[case]['sqlite']}, "
        f"postgres {STATEMENT_BUDGETS[case]['postgres']})"
    )
    assert transactions <= transaction_budget, (
        f"{case}: {transactions} transaction starts on {backend} (measured {measured}, "
        f"budget {transaction_budget}; sqlite {TRANSACTION_BUDGETS[case]['sqlite']}, "
        f"postgres {TRANSACTION_BUDGETS[case]['postgres']})"
    )


# Measured on current main, 2026-12-14, as the maximum of three runs per backend
# (each run measuring the case twice). Bound = observed maximum + 1 statement.
STATEMENT_BUDGETS: dict[str, dict[str, int]] = {
    # measured sqlite 17 / postgres 17
    "bm_read/full": {"sqlite": 18, "postgres": 18},
    # measured sqlite 17 / postgres 17
    "bm_read/metadata": {"sqlite": 18, "postgres": 18},
    # measured sqlite 9 / postgres 9
    "bm_list/root": {"sqlite": 10, "postgres": 10},
    # measured sqlite 4 / postgres 4
    "bm_list/folder": {"sqlite": 5, "postgres": 5},
    # measured sqlite 12 / postgres 13
    "bm_search/text": {"sqlite": 13, "postgres": 14},
    # measured sqlite 26 / postgres 18 (hash embeddings; the vector leg differs per backend)
    "bm_search/hybrid": {"sqlite": 27, "postgres": 19},
    # measured sqlite 20 / postgres 20
    "bm_context/depth1": {"sqlite": 21, "postgres": 21},
    # measured sqlite 17 / postgres 17 (compact + summaries, 2026-12-17)
    "bm_context/summaries": {"sqlite": 18, "postgres": 18},
    # measured sqlite 173 / postgres 153
    "bm_write/create": {"sqlite": 175, "postgres": 155},
    # measured sqlite 273 / postgres 258
    "bm_edit/find_replace": {"sqlite": 275, "postgres": 260},
}

# Transaction starts, from SQLAlchemy's ``begin`` event: not sessions, not savepoints.
# Measured the same day: bound = observed maximum + 1.
TRANSACTION_BUDGETS: dict[str, dict[str, int]] = {
    # measured sqlite 6 / postgres 6
    "bm_read/full": {"sqlite": 7, "postgres": 7},
    # measured sqlite 6 / postgres 6
    "bm_read/metadata": {"sqlite": 7, "postgres": 7},
    # measured sqlite 3 / postgres 3
    "bm_list/root": {"sqlite": 4, "postgres": 4},
    # measured sqlite 3 / postgres 3
    "bm_list/folder": {"sqlite": 4, "postgres": 4},
    # measured sqlite 6 / postgres 6
    "bm_search/text": {"sqlite": 7, "postgres": 7},
    # measured sqlite 11 / postgres 8
    "bm_search/hybrid": {"sqlite": 12, "postgres": 9},
    # measured sqlite 9 / postgres 9
    "bm_context/depth1": {"sqlite": 10, "postgres": 10},
    # measured sqlite 7 / postgres 7 (compact + summaries, 2026-12-17)
    "bm_context/summaries": {"sqlite": 8, "postgres": 8},
    # measured sqlite 60 / postgres 54
    "bm_write/create": {"sqlite": 61, "postgres": 55},
    # measured sqlite 86 / postgres 83
    "bm_edit/find_replace": {"sqlite": 87, "postgres": 84},
}


def report(runs: list[Measured]) -> None:
    """Print each case's counts, so a CI log carries the numbers a budget moved from."""
    print("\n=== tool round trips ===")
    for run in runs:
        print(f"{run.case:>22}: {run.statements:3d} statements  {run.transactions:2d} transactions")


# --- Tests ---


@pytest.mark.asyncio
async def test_bm_read_full(client, engine_factory, seeded_project: Project, app_config):
    """A whole-note read returns the note and its graph in a bounded number of round trips."""
    engine, _ = engine_factory
    runs: list[Measured] = []
    for _ in range(2):
        result, run = await measure(
            engine,
            app_config,
            "bm_read/full",
            lambda: bm_read("alpha.md", project=seeded_project.name),
        )
        assert isinstance(result, str), result
        assert ALPHA_BODY in result, result
        assert ALPHA_OBSERVATION in result, result
        runs.append(run)
    report(runs)
    check_budget("bm_read/full", runs)


@pytest.mark.asyncio
async def test_bm_read_metadata(client, engine_factory, seeded_project: Project, app_config):
    """A metadata-only read returns the checksum and no body."""
    engine, _ = engine_factory
    runs: list[Measured] = []
    for _ in range(2):
        result, run = await measure(
            engine,
            app_config,
            "bm_read/metadata",
            lambda: bm_read(
                "alpha.md", include_content=False, output_format="json", project=seeded_project.name
            ),
        )
        assert isinstance(result, dict), result
        assert result["checksum"], result
        assert "content" not in result, result
        runs.append(run)
    report(runs)
    check_budget("bm_read/metadata", runs)


@pytest.mark.asyncio
async def test_bm_list_root(client, engine_factory, seeded_project: Project, app_config):
    """The root listing names the project and stays bounded."""
    engine, _ = engine_factory
    runs: list[Measured] = []
    for _ in range(2):
        result, run = await measure(
            engine,
            app_config,
            "bm_list/root",
            lambda: bm_list(path="/", project=seeded_project.name),
        )
        assert isinstance(result, str), result
        assert result.startswith("Contents of '/':"), result
        runs.append(run)
    report(runs)
    check_budget("bm_list/root", runs)


@pytest.mark.asyncio
async def test_bm_list_folder(client, engine_factory, seeded_project: Project, app_config):
    """A folder listing shows the folder's notes and its subfolder in a bounded count."""
    engine, _ = engine_factory
    runs: list[Measured] = []
    for _ in range(2):
        result, run = await measure(
            engine,
            app_config,
            "bm_list/folder",
            lambda: bm_list(path="notes", project=seeded_project.name),
        )
        assert isinstance(result, str), result
        assert "gamma.md" in result, result
        assert "deep" in result, result
        runs.append(run)
    report(runs)
    check_budget("bm_list/folder", runs)


@pytest.mark.asyncio
async def test_bm_search_text(client, engine_factory, seeded_project: Project, app_config):
    """A text search returns the matching note within its budget.

    ``mode='text'`` is explicit: the default resolves to hybrid, a different case.
    """
    engine, _ = engine_factory
    runs: list[Measured] = []
    for _ in range(2):
        result, run = await measure(
            engine,
            app_config,
            "bm_search/text",
            lambda: bm_search(
                query="alpha", mode="text", output_format="json", project=seeded_project.name
            ),
        )
        assert isinstance(result, dict), result
        titles = [hit["title"] for hit in result["results"]]
        assert "Alpha" in titles, titles
        runs.append(run)
    report(runs)
    check_budget("bm_search/text", runs)


@pytest.mark.asyncio
async def test_bm_search_hybrid(client, engine_factory, seeded_project: Project, app_config):
    """A hybrid search runs the vector leg too, within its budget."""
    if not semantic_runtime_available(app_config):
        pytest.skip("the running backend has no vector leg for hybrid search")
    engine, _ = engine_factory
    runs: list[Measured] = []
    for _ in range(2):
        result, run = await measure(
            engine,
            app_config,
            "bm_search/hybrid",
            lambda: bm_search(
                query="alpha", mode="hybrid", output_format="json", project=seeded_project.name
            ),
        )
        assert isinstance(result, dict), result
        titles = [hit["title"] for hit in result["results"]]
        assert "Alpha" in titles, titles
        runs.append(run)
    report(runs)
    check_budget("bm_search/hybrid", runs)


@pytest.mark.asyncio
async def test_bm_context_depth_one(client, engine_factory, seeded_project: Project, app_config):
    """One hop of context from Alpha reaches Beta within its budget."""
    engine, _ = engine_factory
    runs: list[Measured] = []
    for _ in range(2):
        result, run = await measure(
            engine,
            app_config,
            "bm_context/depth1",
            lambda: bm_context("alpha.md", depth=1, project=seeded_project.name),
        )
        assert isinstance(result, dict), result
        related = [item for entry in result["results"] for item in entry["related_results"]]
        # The hop comes back as the relation, titled by its target: "relates_to: Beta".
        assert any("Beta" in item["title"] for item in related), related
        runs.append(run)
    report(runs)
    check_budget("bm_context/depth1", runs)


@pytest.mark.asyncio
async def test_bm_context_with_summaries(
    client, engine_factory, seeded_project: Project, app_config
):
    """Summaries ride the hydration batch: the flag costs no extra round trip."""
    engine, _ = engine_factory
    runs: list[Measured] = []
    for _ in range(2):
        summarized, asked = await measure(
            engine,
            app_config,
            "bm_context/summaries",
            lambda: bm_context(
                "alpha.md",
                depth=1,
                compact=True,
                include_summaries=True,
                project=seeded_project.name,
            ),
        )
        assert isinstance(summarized, dict), summarized
        primary = summarized["results"][0]["primary_result"]
        assert primary["summary"] == ALPHA_SUMMARY, primary
        payload = json.dumps(summarized)
        # Compact still means no body and no observation text, summaries or not.
        assert ALPHA_BODY not in payload, payload
        assert ALPHA_OBSERVATION not in payload, payload

        _, plain = await measure(
            engine,
            app_config,
            "bm_context/summaries",
            lambda: bm_context("alpha.md", depth=1, compact=True, project=seeded_project.name),
        )
        # The direct proof that asking for a summary adds no work: same round trips.
        assert asked.statements == plain.statements, (asked.label(), plain.label())
        assert asked.transactions == plain.transactions, (asked.label(), plain.label())
        runs.append(asked)
    report(runs)
    check_budget("bm_context/summaries", runs)


@pytest.mark.asyncio
async def test_bm_write_create(client, engine_factory, seeded_project: Project, app_config):
    """Creating a note is bounded; each run creates a new note, never an overwrite."""
    engine, _ = engine_factory
    runs: list[Measured] = []
    for index, identifier in enumerate(("notes/created-1.md", "notes/created-2.md"), start=1):
        result, run = await measure(
            engine,
            app_config,
            "bm_write/create",
            lambda identifier=identifier, index=index: bm_write(
                identifier=identifier,
                content=f"# Created {index}\n\n- [fact] A created note.\n",
                project=seeded_project.name,
            ),
        )
        assert isinstance(result, str), result
        assert result.startswith("Created "), result
        runs.append(run)
    report(runs)
    check_budget("bm_write/create", runs)


@pytest.mark.asyncio
async def test_bm_edit_find_replace(client, engine_factory, seeded_project: Project, app_config):
    """A find_replace edit is bounded; each run replaces a different sentence."""
    engine, _ = engine_factory
    runs: list[Measured] = []
    edits = (
        (EDIT_TARGET_1, "Alpha is the note an edit returns."),
        (EDIT_TARGET_2, "A second observation still gives the note a graph row."),
    )
    for find_text, replacement in edits:
        result, run = await measure(
            engine,
            app_config,
            "bm_edit/find_replace",
            lambda find_text=find_text, replacement=replacement: bm_edit(
                "alpha.md",
                command="find_replace",
                find_text=find_text,
                content=replacement,
                output_format="json",
                project=seeded_project.name,
            ),
        )
        assert isinstance(result, dict), result
        assert result["action"] == "edited", result
        assert result["checksum"], result
        runs.append(run)
    report(runs)
    check_budget("bm_edit/find_replace", runs)


@pytest.mark.asyncio
async def test_recorder_counts_one_statement_and_one_transaction(engine_factory):
    """The recorder sees one probe statement and the transaction it starts."""
    engine, _ = engine_factory

    with count_round_trips(engine) as round_trips:
        async with engine.connect() as connection:
            await connection.exec_driver_sql("SELECT 1")

    assert round_trips.statement_count == 1, round_trips.statements
    assert round_trips.transactions == 1, round_trips.transactions


@pytest.mark.asyncio
async def test_recorder_detaches_when_the_block_exits(engine_factory):
    """Statements run after the block are not counted, so a detached listener cannot pass."""
    engine, _ = engine_factory

    with count_round_trips(engine) as round_trips:
        async with engine.connect() as connection:
            await connection.exec_driver_sql("SELECT 1")
    counted = round_trips.statement_count
    assert counted == 1, round_trips.statements

    async with engine.connect() as connection:
        await connection.exec_driver_sql("SELECT 1")

    assert round_trips.statement_count == counted, round_trips.statements


@pytest.mark.asyncio
async def test_session_pragmas_are_not_counted(
    engine_factory, db_backend: str, app_config: BasicMemoryConfig
):
    """A SQLite session's PRAGMA foreign_keys is setup, not a statement the tool ran."""
    if db_backend == "postgres":
        pytest.skip("only SQLite issues a per-session PRAGMA")
    engine, session_maker = engine_factory

    with count_round_trips(engine) as round_trips:
        async with db.scoped_session(session_maker):
            pass

    assert round_trips.statement_count == 0, round_trips.statements
