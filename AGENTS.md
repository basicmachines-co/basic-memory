# AGENTS.md - Basic Memory Project Guide

## Project Overview

Basic Memory is a local-first knowledge management system built on the Model Context Protocol (MCP). It enables
bidirectional communication between LLMs (like Claude) and markdown files, creating a personal knowledge graph that can
be traversed using links between documents.

## CODEBASE DEVELOPMENT

### Project information

See the [README.md](README.md) file for a project overview.

### Build and Test Commands

- Install: `just install` or `pip install -e ".[dev]"`
- Run all tests (SQLite + Postgres): `just test`
- Run all tests against SQLite: `just test-sqlite`
- Run all tests against Postgres: `just test-postgres` (uses testcontainers)
- Run unit tests (SQLite): `just test-unit-sqlite`
- Run unit tests (Postgres): `just test-unit-postgres`
- Run integration tests (SQLite): `just test-int-sqlite`
- Run integration tests (Postgres): `just test-int-postgres`
- Run MCP smoke test: `just test-smoke`
- Fast static check: `just fast-check` (fix, format, typecheck)
- Fast test loop: `just fast-test tests/<paths>` (runs the named test files or directories; paths are required)
- Local consistency check: `just doctor`
- Run all consolidated agent package checks: `just package-check`
- Run Claude Code plugin checks: `just package-check-claude-code`
- Run shared skills checks: `just package-check-skills`
- Run Hermes plugin checks: `just package-check-hermes`
- Run OpenClaw plugin checks: `just package-check-openclaw`
- Run host-native agent harness checks: `just agent-harness-check`
- Generate HTML coverage: `just coverage`
- Single test: `pytest tests/path/to/test_file.py::test_function_name`
- Run benchmarks: `pytest test-int/test_sync_performance_benchmark.py -v -m "benchmark and not slow"`
- Lint: `just lint` or `ruff check . --fix`
- Type check: `just typecheck` or `uv run ty check src tests test-int`
- Type check (pyright): `just typecheck-pyright` or `uv run pyright`
- Format: `just format` or `uv run ruff format .`
- Run all static code checks: `just check` (runs lint, format, typecheck)
- Create db migration: `just migration "Your migration message"`
- Run development MCP Inspector: `just run-inspector`

**Note:** Project requires Python 3.12+ (uses type parameter syntax and `type` aliases introduced in 3.12)

**Postgres Testing:** Uses [testcontainers](https://testcontainers-python.readthedocs.io/) which automatically spins up a Postgres instance in Docker. No manual database setup required - just have Docker running.

**Doctor Note:** `just doctor` runs with a temporary HOME/config so it won't touch your local Basic Memory settings. It leaves temp dirs in `/tmp` (safe to ignore or remove).

### Code/Test/Verify Loop (fast path)

1) **Code:** make changes.
2) **Check:** `just fast-check` (fix, format, typecheck; no tests).
3) **Test:** `just fast-test <test paths>` for the tests your change touches. CI runs the full matrix.
4) **Verify:** `just doctor` (end-to-end file ↔ DB loop in a temp project).
5) **Package verify:** `just package-check` when changes touch `plugins/`, `skills/`, `integrations/`, package metadata, or release wiring.
6) **Full gate (when needed):** `just test` for SQLite + Postgres.

Run `just test-smoke` when you specifically need the MCP smoke flow.

### Consolidated Agent Package Checks

The monorepo ships several host-native packages alongside the Python core. Use the root justfile as the canonical entry point:

- `just package-check` — validates every copied package and generated bundle path.
- `just package-check-claude-code` — validates the root and plugin-local Claude marketplace manifests, the SessionStart/PreCompact hooks, the bundled output style, and the seed schemas, then runs `claude plugin validate . --strict`.
- `just package-check-skills` — validates every top-level `skills/memory-*/SKILL.md` frontmatter block.
- `just package-check-hermes` — validates `integrations/hermes/plugin.yaml`, the Hermes provider entrypoint, bundled skill, and runs the hermetic unit suite.
- `just package-check-openclaw` — runs the OpenClaw package install, copies top-level skills into the generated bundle, typechecks, lints, builds `dist/`, runs Bun tests, and performs `npm pack --dry-run`.
- `just agent-harness-check` — checks the host-specific harnesses without the shared markdown-only skills target.

Package-local justfiles live in `plugins/claude-code/`, `skills/`, `integrations/hermes/`, and `integrations/openclaw/`. Prefer the root targets for PR verification so command names stay stable as package internals evolve.

### PR CI Gate

Before opening or updating a PR, run the checks that mirror the common required CI failures:

- Run `just typecheck` in addition to targeted `ruff` and `pytest` commands when tests were added or changed.
- Sign commits with `git commit -s` so DCO passes. If a PR branch already has unsigned commits, rewrite the branch with signed-off commits before asking for review.
- Use a semantic PR title accepted by `.github/workflows/pr-title.yml`: `type(scope): summary`.
- Use one of the allowed scopes: `core`, `cli`, `api`, `mcp`, `sync`, `ui`, `ci`, `deps`, `installer`, `plugins`, `skills`, `integrations`.
- Use one of the allowed types: `feat`, `fix`, `chore`, `docs`, `style`, `refactor`, `perf`, `test`, `build`, `ci`. Example: `fix(cli): propagate cloud workspace routing`.

### Test Structure

- `tests/` - Unit tests for individual components (mocked, fast)
- `test-int/` - Integration tests for real-world scenarios (no mocks, realistic)
- Both directories are covered by unified coverage reporting
- Benchmark tests in `test-int/` are marked with `@pytest.mark.benchmark`
- Slow tests are marked with `@pytest.mark.slow`
- Smoke tests are marked with `@pytest.mark.smoke`

### Code Style Guidelines

- Line length: 100 characters max
- Python 3.12+ with full type annotations (uses type parameters and type aliases)
- Format with ruff (consistent styling)
- Import order: standard lib, third-party, local imports
- Naming: snake_case for functions/variables, PascalCase for classes
- Prefer async patterns with SQLAlchemy 2.0
- Use Pydantic v2 for data validation and schemas
- CLI uses Typer for command structure
- API uses FastAPI for endpoints
- Follow the repository pattern for data access
- Tools communicate to api routers via the httpx ASGI client (in process)

### Programming Style

See [docs/ENGINEERING_STYLE.md](docs/ENGINEERING_STYLE.md) for the fuller house style and
[docs/DOMAIN_MODEL.md](docs/DOMAIN_MODEL.md) for product language, ownership, identity, and
source-of-truth rules. The short version for agents:

For nontrivial Python writing, refactoring, or review, read and follow
[`.agents/skills/pythonic-code/SKILL.md`](.agents/skills/pythonic-code/SKILL.md) in full. Use
the skill's Write, Refactor, or Review mode that matches the task. GitHub coding and review
agents must apply this skill before changing or evaluating Python code.

- Prefer type-safe, explicit designs over object-heavy indirection. Use Python 3.12 `type`
  aliases, full annotations, and narrow `Protocol`s when a caller only needs a capability.
- Prefer functions and typed values before classes, and concrete classes before abstract base
  classes. Treat private-helper sprawl as a prompt to simplify the data flow.
- Use dataclasses for internal value objects and operation results; use Pydantic v2 at API,
  CLI, MCP, and persistence boundaries where validation and serialization matter.
- Keep async boundaries obvious. Resource-owning code should use context managers, propagate
  cancellation, and avoid hidden background work unless the lifecycle is explicit.
- Fail fast. Do not add silent fallback logic, broad exception swallowing, speculative
  `getattr`, or casts that hide an unclear model shape.
- Keep control flow simple and local. Push branching decisions up, keep leaf helpers focused,
  and name values after the domain concept they carry.
- Use evidence-first testing. Add or update meaningful regression tests for bugs and risky
  behavior, prefer real code paths over mocks, and run the narrowest command that proves the
  change before widening verification.
- Comments should explain why a branch, invariant, or constraint exists. Avoid comments that
  merely narrate obvious code.

### Code Change Guidelines

- **Full file read before edits**: Before editing any file, read it in full first to ensure complete context; partial reads lead to corrupted edits
- **Minimize diffs**: Prefer the smallest change that satisfies the request. Avoid unrelated refactors or style rewrites unless necessary for correctness
- **House style is canonical**: Follow the Programming Style section above for type-safe,
  fail-fast code; do not hide unclear models with speculative attributes, broad exception
  handling, casts, or unapproved fallback logic
- **No guessing**: Do not say "The issue is..." before you actually know what the issue is. Investigate first.

### Consistency Model — Review Expectations

Basic Memory separates canonical state from derived state, and reviews (human or automated)
must hold them to different standards:

- **Canonical state** — the markdown bytes of a note (on disk and as accepted
  `note_content`). Writes are guarded: CAS on `db_version`, generation fences,
  checksum-guarded file operations. Corrupting, wrongly rewriting, or wrongly deleting note
  content is always a real finding, in every code path — materialization writes canonical
  bytes into their portable file form, so the file's *content* is never "just a projection".
- **Derived state** — entity file metadata, observation/relation graph rows, search index
  rows, and materialization status/lineage (file versions, checksums, write status, *when*
  a file catches up to its accepted row). This is **eventually consistent by design**. It
  converges through the next write, the next index pass, `reindex`, or the scheduled orphan
  sweeper (cloud). Stale writers no-op on generation fences instead of blocking; concurrent
  races resolve last-writer-wins.

Deadlocks are always worse than temporary staleness. Do NOT raise review findings that
propose, for derived-state paths:

- adding `SELECT ... FOR UPDATE` or wider/shared transactions — this class of "fix" caused
  the production deadlock clusters (#1213, #1224) and the silent observation duplication
  (#1214). (Code that legitimately takes locks must still follow the canonical
  NoteContent-first order documented by `current_relation_generation_statement`; flagging a
  violation of that ordering IS a real finding — the ban is on adding serialization, not on
  policing the existing protocol.);
- adding compensating re-checks, retry markers, or two-phase machinery for races whose
  drift self-heals on a later write or index pass;
- treating a window where a projection lags its canonical source as a bug, including rare
  transient-failure windows that a later edit, `reindex`, or the orphan sweeper repairs.
  (`doctor` diagnoses in a temporary project; it is not a repair mechanism and does not
  count as one.)

A derived-state race is a real finding only when it converges to a *wrong* state that no
existing mechanism repairs, with a realistically hittable window. Name that non-converging
end state explicitly and the mechanism gap; otherwise do not raise it. When in doubt,
prefer the smaller, lock-free design and note the alternative in the PR discussion instead
of a review finding.

### Literate Programming Style

Code should tell a story. Comments must explain the "why" and narrative flow, not just the "what".

**Section Headers:**
For files with multiple phases of logic, add section headers so the control flow reads like chapters:
```python
# --- Authentication ---
# ... auth logic ...

# --- Data Validation ---
# ... validation logic ...

# --- Business Logic ---
# ... core logic ...
```

**Decision Point Comments:**
For conditionals that materially change behavior (gates, fallbacks, retries, feature flags), add comments with:
- **Trigger**: what condition causes this branch
- **Why**: the rationale (cost, correctness, UX, determinism)
- **Outcome**: what changes downstream

```python
# Trigger: project has no active sync watcher
# Why: avoid duplicate file system watchers consuming resources
# Outcome: starts new watcher, registers in active_watchers dict
if project_id not in active_watchers:
    start_watcher(project_id)
```

**Constraint Comments:**
If code exists because of a constraint (async requirements, rate limits, schema compatibility), explain the constraint near the code:
```python
# SQLite requires WAL mode for concurrent read/write access
connection.execute("PRAGMA journal_mode=WAL")
```

**What NOT to Comment:**
Avoid comments that restate obvious code:
```python
# Bad - restates code
counter += 1  # increment counter

# Good - explains why
counter += 1  # track retries for backoff calculation
```

### Codebase Architecture

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for code layers and dependency direction. See
[docs/DOMAIN_MODEL.md](docs/DOMAIN_MODEL.md) for the meaning and invariants of the concepts those
layers implement.

**Composition Roots:**
Each entrypoint (API, MCP, CLI) has a composition root that:
- Reads `ConfigManager` (the only place that reads global config)
- Resolves runtime mode via `RuntimeMode` enum (TEST > CLOUD > LOCAL)
- Provides dependencies to downstream code explicitly

**Typed API Clients (MCP):**
MCP tools use typed clients in `mcp/clients/` to communicate with the API:
- `KnowledgeClient` - Entity CRUD operations
- `SearchClient` - Search operations
- `MemoryClient` - Context building
- `DirectoryClient` - Directory listing
- `ResourceClient` - Resource reading
- `ProjectClient` - Project management

Flow: MCP Tool → Typed Client → HTTP API → Router → Service → Repository

### Development Notes

- MCP tools are defined in src/basic_memory/mcp/tools/
- MCP prompts are defined in src/basic_memory/mcp/prompts/
- MCP tools should be atomic, composable operations
- Use `textwrap.dedent()` for multi-line string formatting in prompts and tools
- MCP Prompts are used to invoke tools and format content with instructions for an LLM
- Schema changes require Alembic migrations
- Alembic revisions after `z9a0b1c2d3e4` are named by schema version, zero-padded to four digits
  (`0040`, `0041`, ...). `just migration` and `alembic revision` assign the ID; do not pass `--rev-id`.
- Two open PRs that branch from the same head both generate the same ID, and the second fails CI
  with two heads. Fix it by renumbering your revision to the next ID (file name and `revision`)
  and pointing its `down_revision` at the new head. Never add a merge revision once numbered
  revisions start; `tests/test_migration_graph.py` requires a linear numbered tail.
- Postgres indexes in migrations are always built CONCURRENTLY: call `build_index_concurrently`
  (`alembic/postgres_indexes.py`) inside `op.get_context().autocommit_block()`.
  `tests/test_postgres_concurrent_index_migrations.py` fails on any plain CREATE INDEX from 0047 on.
- SQLite is used for indexing and full text search, files are source of truth
- Testing uses pytest with asyncio support (strict mode)
- Unit tests (`tests/`) use mocks when necessary; integration tests (`test-int/`) use real implementations
- By default, tests run against SQLite (fast, no Docker needed)
- Set `BASIC_MEMORY_TEST_POSTGRES=1` to run against Postgres (uses testcontainers - Docker required)
- Each test runs in a standalone environment with isolated database and tmp_path directory
- CI runs SQLite and Postgres tests in parallel for faster feedback
- Performance benchmarks are in `test-int/test_sync_performance_benchmark.py`
- Use pytest markers: `@pytest.mark.benchmark` for benchmarks, `@pytest.mark.slow` for slow tests
- **Coverage must stay at 100%**: Write tests for new code. Only use `# pragma: no cover` when tests would require excessive mocking (e.g., TYPE_CHECKING blocks, error handlers that need failure injection, runtime-mode-dependent code paths)

### Async Client Pattern (Important!)

**MCP tools use `get_project_client()` for per-project routing:**

```python
from basic_memory.mcp.project_context import get_project_client

@mcp.tool()
async def my_tool(project: str | None = None, context: Context | None = None):
    async with get_project_client(project, context) as (client, active_project):
        # client is routed based on project's mode (local ASGI or cloud HTTP)
        response = await call_get(client, "/path")
        return response
```

**CLI commands and non-project-scoped code use `get_client()` directly:**

```python
from basic_memory.mcp.async_client import get_client

async def my_cli_command():
    async with get_client() as client:
        response = await call_get(client, "/path")
        return response

# Per-project routing (when project name is known):
async with get_client(project_name="research") as client:
    ...
```

**Do NOT use:**
- ❌ `from basic_memory.mcp.async_client import client` (deprecated module-level client)
- ❌ Manual auth header management
- ❌ `inject_auth_header()` (deleted)
- ❌ Separate `get_client()` + `get_active_project()` in MCP tools (use `get_project_client()` instead)

**Key principles:**
- Auth happens at client creation, not per-request
- Proper resource management via context managers
- Per-project routing: each project can be LOCAL or CLOUD independently
- Cloud projects use API key (`cloud_api_key` in config) as Bearer token
- Routing priority: factory injection > force-local > per-project cloud > global cloud > local ASGI
- Factory pattern enables dependency injection for cloud consolidation

**For cloud app integration:**
```python
from basic_memory.mcp import async_client

# Set custom factory before importing tools
async_client.set_client_factory(your_custom_factory)
```

See SPEC-16 for full context manager refactor details.

### Release Process

- Release only through `just release vX.Y.Z` / `just beta vX.Y.ZbN`, never a bare `git tag`: a hand tag skips the in-code version bump.
- The CHANGELOG entry (`## vX.Y.Z`) must already be on `main`, landed through its own PR.
- Never publish `.dev` builds to PyPI.
- The full runbook, gotchas, and post-release tasks live in `.claude/commands/release/release.md` (`/release`), with `beta.md`, `release-check.md`, and `changelog.md` alongside.

## BASIC MEMORY PRODUCT USAGE

### Knowledge Structure

- Project: The knowledge and isolation boundary for entities, graph state, and search
- Note: A user-facing Markdown document and the canonical representation of its knowledge
- Entity: The project-scoped indexed representation of a file or resource
- Observation: A categorized fact about an entity (`- [category] content`)
- Relation: A directed semantic link owned by its source entity (`- relation_type [[Target]]`)
- Frontmatter: YAML metadata at the top of markdown files
- Knowledge representation follows precise markdown format:
    - Observations with [category] prefixes
    - Relations with WikiLinks [[Entity]]
    - Frontmatter with metadata

### Basic Memory Commands

`basic-memory --help` (alias `bm`) lists the local, config, import, and project commands.

**Cloud Commands (requires subscription):**
- Authenticate (global): `basic-memory cloud login`
- Logout (global): `basic-memory cloud logout`
- Check cloud status: `basic-memory cloud status`
- Setup cloud sync: `basic-memory cloud setup`
- Save API key: `basic-memory cloud api-key save` (prompts for the key)
- Create API key: `basic-memory cloud api-key create "name"`
- Integrity check (local vs cloud, legacy Personal-only): `basic-memory cloud check --name "name"`
- Manage snapshots: `basic-memory cloud snapshot [create|list|delete|show|browse]`
- Restore from snapshot: `basic-memory cloud restore <path> --snapshot <id>`

**Cloud Sync Commands (Personal and Team workspaces):**
- Fetch cloud changes (cloud -> local): `basic-memory cloud pull --name "name"` (Team-safe; additive, never deletes local)
- Upload local changes (local -> cloud): `basic-memory cloud push --name "name"` (Team-safe; additive, never deletes cloud)
- Resolve conflicts on push/pull: `--on-conflict [fail|keep-local|keep-cloud|keep-both]` (default `fail` lists conflicts and aborts, git-style)
- Removed in 1.0 (#1845): `basic-memory cloud sync`, `bisync`, and `bisync-reset`. They exit nonzero with migration guidance and transfer nothing; use pull/push.

### MCP Capabilities

MCP tools live in `src/basic_memory/mcp/tools/` (the registry is `tools/__init__.py`) and
MCP prompts live in `src/basic_memory/mcp/prompts/`. Every tool has a manual page
(`bm man <tool>`, or the `memory://man` resource). Treat the registry and the manual as the
source of truth for tool names and signatures rather than a list in this file.

### Cloud Routing

**Per-Project Cloud Routing:**

Individual projects can be routed through the cloud while others stay local, using an API key:

```bash
# Save API key and set project to cloud mode
basic-memory cloud api-key save          # prompts for the bmc_ key
basic-memory project set-cloud research    # route through cloud
basic-memory project set-local research    # revert to local
```

MCP tools use `get_project_client()` which automatically routes based on the project's mode. Cloud projects use the `cloud_api_key` from config as Bearer token.

**CLI Routing Flags (Global Cloud Mode):**

When global cloud mode is enabled, CLI commands route to the cloud API by default. Use `--local` and `--cloud` flags to override:

```bash
# Force local routing (ignore cloud mode)
basic-memory status --local
basic-memory project list --local

# Force cloud routing (when cloud mode is disabled)
basic-memory status --cloud
basic-memory project info my-project --cloud
```

Key behaviors:
- The local MCP server (`basic-memory mcp`) automatically uses local routing
- This allows simultaneous use of local Claude Desktop and cloud-based clients
- Some commands (like `project default`, `project move`) require `--local` in cloud mode since they modify local configuration
- Environment variable `BASIC_MEMORY_FORCE_LOCAL=true` forces local routing globally
- Per-project cloud routing via API key works independently of global cloud mode
