# Benchmark Runbook

This document is the canonical operator runbook for benchmark execution in
the Core repository's `/benchmarks` package.

It covers:
1. current benchmark workflows and commands,
2. current manual commit-to-commit comparison workflow,
3. planned (not yet implemented) revision matrix workflow.

## Current vs Planned

| Area | Status |
| --- | --- |
| Single run execution (`run retrieval`, `run full`, `run qa`) | Implemented |
| Concurrent write convergence (`run concurrent-write`) | Implemented |
| `just` retrieval and QA workflows (`bench-full`, `bench-qa`) | Implemented |
| Artifact generation and publish/compare commands | Implemented |
| Manual BM revision comparison via worktrees + `--bm-local-path` | Implemented workflow, manual orchestration |
| xAFS agent-path eval (`convert xafs`, `run agent-tasks --task-manifest`) | Implemented (secondary dataset; see 6d) |
| xAFS retrieval diagnostic (`queries.json` for single/multi-hop) | Planned — blocked on the provider doc-id seam (see 6d) |
| `bm-bench run revision-matrix` | Planned, not implemented yet |

## 1) Purpose and Scope

### Goals

- deterministic retrieval evaluation for BM and comparator providers,
- reproducible latency and quality tracking over time,
- publishable artifacts with provenance.

### Headline scoring

- Official headline: LoCoMo categories 1-4 (`official_headline` in summaries)
- Adversarial breakout: LoCoMo category 5 (`adversarial_breakout`)
- BEAM datasets reuse the same two containers with a dataset-keyed split:
  the nine answerable abilities are the headline and abstention is the
  breakout (abstention rows have empty ground truth, so their recall is 0 by
  construction). The field names are kept for artifact-schema stability and
  read as generic headline/breakout.

### Fairness contract

- Same query set for all providers in the same run.
- Same `top_k` for all providers in the same run.
- No provider-specific query rewriting for headline runs.
- Provider failures/skips must be explicit in artifacts (`provider-status.json`).

## 2) Prerequisites

### Repositories and paths

- benchmark package: `/benchmarks` in a clone of `basicmachines-co/basic-memory`
- BM local repo: set `BM_LOCAL_PATH` env var (or in `.env`) to the Core checkout under test

### Environment

- `.env` is auto-loaded by `just` (`set dotenv-load := true`).
- For `mem0-local`, set `OPENAI_API_KEY`.

### One-time setup

```bash
cd /path/to/basic-memory/benchmarks
just sync
```

### Dataset assumptions

LoCoMo source and converted outputs are created by:

```bash
just bench-prepare-short
just bench-prepare-long
```

## 3) Command Surface (Current Source of Truth)

### `just` commands (current)

- `bench-full`
- `bench-qa`
- `bench-concurrent-write-smoke`
- `bench-concurrent-write-load`
- `bench-prepare-short`
- `bench-prepare-long`
- `bench-prepare-beam`
- `bench-fetch-xafs`
- `bench-convert-xafs`
- `bench-prepare-xafs`
- `bench-run-xafs-agent`
- `bench-xafs-audit-sample`
- `bench-run-short`
- `bench-run-long`
- `bench-run-full`
- `bench-run-beam-100k`
- `bench-beam-score`
- `bench-agent-smoke`
- `bench-agent-tasks`
- `bench-validate`
- `bench-publish`
- `bench-compare`
- `bench-latest-run`

### `bm-bench` CLI (current)

Top-level commands:

- `datasets fetch`
- `convert locomo`
- `convert beam`
- `convert xafs`
- `run retrieval`
- `run concurrent-write`
- `run agent-tasks`
- `run full`
- `run qa`
- `run beam-score`
- `run rejudge`
- `run review`
- `sample xafs`
- `compare`
- `validate-artifacts`
- `publish`

## 4) How Runs Work Today (Operator Workflow)

### One-command full retrieval run

```bash
cd /path/to/basic-memory/benchmarks
just bench-full
```

This runs:
1. `just sync`
2. `just bench-prepare-long`
3. `just bench-run-full`

### End-to-end QA scoring

```bash
cd /path/to/basic-memory/benchmarks
just bench-qa benchmarks/runs/<run_id>
```

This generates answers from each provider's retrieved context, applies the
same judge to every provider, and writes QA artifacts into the retrieval run.

### Short vs long workflows

Short (quick25):

```bash
just bench-prepare-short
just bench-run-short
```

Long (full LoCoMo):

```bash
just bench-prepare-long
just bench-run-long
```

Strict provider mode (fail run if any provider fails/skips):

```bash
just bench-run-short-strict
just bench-run-long-strict
```

## 5) Run Lifecycle Internals (Current Behavior)

### `bm-local` provider flow

1. Resolve BM command:
   - default: `bm`
   - local override: `uv run --project <bm_local_path> basic-memory`
2. Create/reuse benchmark project:
   - `basic-memory project add bm-bench-<run_id> <corpus_dir>`
3. Reindex:
   - prefer `reindex --search --embeddings`
   - fallback to `reindex --search`
4. Wait for readiness:
   - if supported, poll `status --json --project <name> --local`
5. Start a warm MCP stdio session:
   - one long-lived `basic-memory mcp` process per provider run
6. Execute `bm_search` calls over MCP for each query.
7. Cleanup MCP session.

### `mem0-local` provider flow

1. Requires `OPENAI_API_KEY`.
2. Uses deterministic user namespace:
   - `bm-bench-<run_id>-mem0`
3. Ingests markdown corpus with metadata:
   - `source_doc_id`, `source_path`, `conversation_id`, `dataset_id`
4. Calls `Memory.search` for each query.
5. Cleans provider state via `delete_all(user_id=...)`.

## 6) Artifacts and Provenance

Each run writes to `benchmarks/runs/<run_id>/`.

Required files:

- `manifest.json`
- `provider-status.json`
- `per-query-retrieval.jsonl`
- `retrieval-summary.json`
- `summary.md`

Optional QA files:

- `per-query-qa.jsonl`
- `qa-summary.json`
- `per-query-qa-rejudge.jsonl`
- `qa-rejudge-summary.json`
- `qa-rejudge-flips.json`
- `review.html`
- `qa-diagnosis.json`

Optional BEAM files (only on BEAM runs, after `run beam-score`):

- `per-query-beam.jsonl`
- `beam-summary.json`
- `beam-summary.md`

### Key provenance fields

From `manifest.json`:

- `benchmark_git_sha`
- `bm_source`
- `bm_resolved_sha`
- `bm_local_path`
- `provider_versions`
- `dataset.checksum_sha256`

### Useful commands

Get latest run:

```bash
just bench-latest-run
```

Validate artifacts:

```bash
just bench-validate run_dir="$(just bench-latest-run)"
```

Publish bundle:

```bash
just bench-publish run_dir="$(just bench-latest-run)"
```

## 6b) BEAM (arXiv 2510.27246)

BEAM probes ten long-term-memory abilities (abstention, contradiction
resolution, event ordering, information extraction, instruction following,
knowledge update, multi-session reasoning, preference following,
summarization, temporal reasoning) over synthetic multi-month conversations.
Each conversation is an isolated haystack, so BEAM runs in grouped mode.

### Workflow

```bash
just bench-fetch-beam            # sparse clone of chats/100K + chats/500K (never vendored)
just bench-convert-beam-100k     # -> benchmarks/generated/beam-100k/{groups,queries.json,conversion.json}
just bench-run-beam-100k         # grouped retrieval, unchanged runner/fairness surface
just bench-qa benchmarks/runs/<run-id>          # answers via the shared fixed QA stage
just bench-beam-score benchmarks/runs/<run-id>  # BEAM nugget/ordering scoring (post-hoc)
```

Runs pass `benchmarks/generated/beam-<tier>/conversion.json` as
`--dataset-path`: the converter records per-file sha256 of every consumed
chat/probing file there, so the run manifest's dataset checksum pins the exact
converted inputs. Tiers 100K/500K/1M share a layout and are supported; the
10M tier's combined plan-N layout is rejected in v1.

### Scoring definition

- Every probe's reference answer is pre-decomposed upstream into atomic
  nuggets (`rubric`). The judge scores each nugget 0/0.5/1 against the stored
  generated answer; the per-question nugget score is the mean.
- Event Ordering: the answer's lines are aligned against the ordered
  reference events with an LLM equivalence judge (greedy first-match, matched
  lines replaced by the reference label), then scored with set P/R/F1 and
  Kendall tau-b over union rank vectors; `tau_norm = (tau_b + 1) / 2` and
  `final_score = tau_norm * f1` are both recorded.
- Per-ability headline: mean `tau_norm` for event_ordering, mean nugget score
  for the other nine — mirroring upstream `report_results.py`. Reports always
  show all ten abilities plus per-answer token accounting; the macro average
  is reported beside them, never instead of them.
- Errored cases (answerer/judge failure, malformed verdict) are excluded from
  means and counted explicitly — never silently zero-scored.

### Runner provenance

Adapted from `mohammadtavakoli78/BEAM` (MIT code / CC BY-SA 4.0 data):

- `unified_llm_judge_base_prompt` (`src/prompts.py:11547`) →
  `BEAM_NUGGET_JUDGE_PROMPT` in `scoring/beam.py`. Modification: the probing
  question is injected as an explicit input — upstream's RESPONSIVENESS
  section references "the QUESTION" without ever providing it.
- `llm_equivalence` + `align_with_llm` + `event_ordering_score`
  (`src/evaluation/compute_metrics.py`) → equivalence prompt merged to
  single-prompt form for the package `LLMRunner`; the math (union ranks,
  tie rank, tau-b, normalisation, `final = tau_norm * f1`) is replicated,
  with one deviation: when the tie-corrected denominator is 0 (e.g. a
  single-event probe), upstream propagates scipy's NaN into its means,
  while this port maps undefined tau to `tau_norm = 0.0` so the case stays
  countable. System list = the response split on newlines (the shipped
  path; upstream's commented-out fact-extraction variant is not adopted),
  with blank lines dropped. Caveat: the package's fixed answer prompt asks
  for concise answers, which can yield single-line orderings that collapse
  to one system item and deflate F1/tau for every provider alike; a
  per-ability format hint would breach the fixed-prompt fairness contract,
  so v1 accepts and discloses this instead.
- Aggregation from `src/evaluation/report_results.py` as described above.
- Not reused, and why: `scipy.stats.kendalltau` (pure-Python tau-b instead —
  rank vectors are tiny); `json_repair` (silent repair conflicts with the
  package's fail-fast rule; malformed verdicts become explicit per-case
  errors); upstream's LangChain gpt-4.1-mini judge (replaced by the package
  `LLMRunner` seam — the judge is an operator flag recorded in artifacts, so
  published numbers must note the judge differs from the paper's); BEAM's
  answering baselines and RAG prompt (answers go through this package's fixed
  `ANSWER_PROMPT_TEMPLATE` + context budget so all providers face identical
  conditions — absolute numbers are therefore not directly comparable to the
  paper's tables); the HF materialization script and `chat.pickle` (the
  repo's JSON layout is read directly); the 10M tier.

## 6c) Agent-task eval (1.0 bm tools)

The agent loop uses the `bm` surface declared in `agent_tasks/surfaces.py`:
`bm_search`, `bm_read`, `bm_list`, `bm_find`, `bm_context`, `bm_man`,
`bm_write`, `bm_edit`, `bm_move`, and `bm_delete`. The model proposes calls;
the harness dispatches them to an isolated MCP server and grades the final
answer and resulting project state.

The old `rich` and `posix` presets are retired. Historical artifacts retain
those labels and their original tool schemas; rerun with `bm` to establish a
1.0 baseline. Do not relabel old results as new-tool measurements.

### Headline: tokens per completed task (xAFS framing)

The question is not "which surface is more accurate" but "what does a
completed memory task COST through each surface". The headline is
`(total agent tokens over ALL attempted tasks) / (tasks completed)` — `n/a`
(never 0) when nothing completed. Accuracy (pass rate), tool-call count,
turns, and wall time are always reported alongside; the report renders them
in one table so accuracy can never appear alone. Judge tokens (if a judge is
configured) are accounted separately and never enter the headline.

### Tasks and grading

Twelve declarative tasks (`agent_tasks/tasks.py`) derived from the shipped
skills — memory-continue (resume SPEC-9, recency window, two-hop chain),
memory-curate (find orphans, connect an orphan), memory-metadata-search
(status+priority, `$gt` boundary, nested review field), memory-tasks (create,
resume, complete) — plus SPEC-47's manual chain (search the man3/ pages, read
the right section). Each runs against a fresh copy of the hand-written seed
corpus (`benchmarks/datasets/agent-tasks/corpus`, ~25 notes with realistic
frontmatter/observations/relations, three orphans, three manpage-typed
notes); file mtimes are aged deterministically so the recency task has a
stable gold set. All twelve grade deterministically (planted `BMEVAL-*`
markers, fenced-JSON answer sets, frontmatter/observation/relation-row
predicates against the settled project and the run's SQLite index); a
`judge_rubric` grader type exists through the package judge seam but no v1
task uses it. Errored tasks (model transport, dead MCP session) are recorded
explicitly and excluded from means — never zero-scored, never dropped — and
keep the partial token/turn accounting already spent, so the cost columns and
`per-turn.jsonl` never under-report real model calls.

### Fairness contract additions

Same tasks, same model spec, same budgets (`--max-turns`, `--max-total-tokens`,
`--task-timeout`; the wall clock is also re-checked between tool dispatches so
one many-call assistant turn cannot overrun it), same corpus snapshot
(checksummed into the manifest), one
fixed prompt preamble, a fixed tool-result truncation cap
(`TOOL_RESULT_MAX_CHARS`), and deterministic tool-schema ordering (the
surface allowlist order). The configured allowlist and the tool schemas actually
advertised by the server are recorded in `manifest.json`.

### Tool availability and provenance

A missing required `bm_*` tool raises `SurfaceUnavailableError`.
`--allow-surface-skip` records the reason in `surface-status.json`;
`--strict-surfaces` aborts. The checkout under test must be clean so its SHA
identifies the tested source. Commit the migration before running the smoke
benchmark; do not bypass the provenance check.

### Model transports

The agent under test speaks `openai-compat:<model>@<base_url>` (any
`/chat/completions` endpoint implementing the `tools` parameter — Ollama,
vLLM, LM Studio, OpenAI, or an Anthropic model behind a LiteLLM proxy) or
`scripted:<path.json>` (canned turns for offline tests/smoke). An
`openai-compat` response must carry a `usage` block: omitting it would
silently zero the headline token accounting and disarm the tokens budget, so
it raises an explicit task error instead.
`claude:<model>` is rejected for the agent under test: `claude -p` runs its
own loop and cannot hand a `tool_use` block back to the harness — noted as
future work (Claude Agent SDK or an MCP-proxy recorder). The optional
`--judge` still accepts `claude:<model>` through the existing judge seam.

### Workflow

```bash
BM_LOCAL_PATH=.. just bench-agent-smoke     # LLM-free: scripted model, bm surface, strict
BM_LOCAL_PATH=.. just bench-agent-tasks     # bm tools with a local openai-compat model
uv run bm-bench run agent-tasks --surfaces bm \
  --model openai-compat:qwen3@http://localhost:11434/v1 \
  --bm-local-path <bm-checkout>
```

The smoke script deliberately "knows" the curate-orphans answer: it proves
harness plumbing (session, dispatch, settle, grading, artifacts), not model
quality.

### Artifacts

`benchmarks/runs/<run-id>/`: `manifest.json` (BM SHA/version, model + judge
specs, budget, corpus checksum + file count, the `tasks.json` checksum for
dataset-driven runs — a corrections re-run changes gold answers without
touching the corpus — full surface echoes),
`surface-status.json` (ok/skipped/error per surface, explicit reasons),
`per-turn.jsonl` (per model turn and tool dispatch: tokens, tool name,
latency, result size; on error turns also an excerpt of the arguments and of
the error text the model saw, so a recurring tool error is diagnosable from
the artifact), `per-task-agent.jsonl`, `agent-tasks-summary.json`,
`summary.md` (which repeats any skipped surface so the report cannot be
misread as a completed A/B). `validate-artifacts` remains retrieval-only for now (as for
concurrent-write); a kind-aware variant is a follow-up.

## 6d) xAFS (supermemory, HF `supermemory/xAFS` @ 21142b2c)

**Provenance caveat first: xAFS is authored by supermemory, a memory-product
vendor. Numbers from it are reported as a SECONDARY dataset, never the
headline, pending a ~20-question quality audit (tooling:
`bm-bench sample xafs`; verdicts feed the corrections hook below).**

xAFS ("Agentic File System") probes agentic retrieval over persona file
trees: 13 synthetic personas whose corpora scale from 5 to ~10K files (~19K
files / ~837MB total), questioned in three families — single-hop, multi-hop,
and format-spanning (questions whose sources include non-markdown files, e.g.
`.eml` mails). The headline is tokens spent per correct answer, judged
semantically — exactly the agent-task harness's framing (6c), which is where
xAFS runs.

Count note: the upstream README advertises 110 questions (35/50/25 per
family); the shipped `question.json` files at the pinned revision sum to
33/51/26. The loader trusts the JSON and asserts nothing about totals.

### Fetch (never vendored)

```bash
XAFS_PERSONAS=dp_001,dp_002 bash benchmarks/datasets/xafs/download.sh
# just bench-fetch-xafs — same subset default; personas="" fetches all 837MB
```

The download is a pinned `hf download supermemory/xAFS --repo-type dataset
--revision 21142b2c...` into `benchmarks/datasets/xafs/upstream/`
(gitignored). Persona subsetting via `--include 'dp_NNN/*'` patterns is the
normal mode — full ingestion is ~837MB, and the loader accepts partial
snapshots (unknown *requested* personas fail fast listing what is on disk).

### Workflow

```bash
just bench-fetch-xafs                       # pinned snapshot (subset default)
just bench-convert-xafs                     # -> benchmarks/generated/xafs/{groups,tasks.json,conversion.json}
BM_LOCAL_PATH=.. just bench-run-xafs-agent  # agent-task run over the manifest
just bench-xafs-audit-sample                # seeded human-review sample
```

Conversion copies each persona's `data/` tree byte-for-byte (relpaths
preserved, no frontmatter render — questions cite exact file content) into
`groups/xafs-dpNNN/docs/`. BM's sync ingests `.md` files as notes and
non-markdown files as file resources reachable via `bm_read` — nothing is skipped, and `conversion.json` records
per-extension counts plus a `skipped` list that must stay empty (a file the
copy policy cannot place aborts the conversion). Gold answers and prompts
exist only in `tasks.json`; an answer-key/scenario filename appearing inside
`data/` aborts conversion (anti-leakage).

### Execution split per question family

| Family | Path | Rationale |
| --- | --- | --- |
| format_spanning (26) | Agent harness only | Verbatim file reading (`bm_read`) is the point; the retrieval path only searches notes |
| single_hop (33), multi_hop (51) | Agent harness (headline) | Tokens-per-correct-answer is literally the harness headline; a retrieval+QA diagnostic is deferred (below) |

The retrieval diagnostic for single/multi-hop is deliberately NOT emitted in
v1: the `bm-local` provider normalizes result doc ids to the basename sans
`.md`, which is unique for rendered corpora but collides across xAFS's
persona-shaped trees (repeated `notes.md`-style basenames), so recall against
`gold_file_ids` would be silently wrong. It is planned behind widening the
provider doc-id seam to full relpaths; at that point a converter
`--emit-queries` flag plus a dataset-keyed breakout in `scoring/retrieval.py`
(the BEAM precedent) keeps xAFS's `single_hop`/`multi_hop` labels out of the
LoCoMo `official_headline` container despite the name collision.

Manifest runs are grouped and read-only: each persona is ingested ONCE per
(surface, group) as project `at-<run-id>-xafs-dpNNN` and every question in
the group reuses that warm project (copying 837MB per question is untenable).
To keep reused corpora unchanged, `bm_write`, `bm_edit`, `bm_move`, and
`bm_delete` are removed. The resulting read-only surface is `bm_search`,
`bm_read`, `bm_list`, `bm_find`, `bm_context`, and `bm_man`.
The reduced allowlist is recorded in `manifest.json` via `SurfaceEcho`.
State-free tasks (all xAFS tasks: judge-graded answers) skip
the per-task baseline snapshot and post-loop settle. The per-group table in
`summary.md` (tokens/correct per persona) is the corpus-scaling curve —
xAFS's central claim — read alongside per-family (skill) accuracy.

### Scoring definition

- Headline: `(total agent tokens over ALL attempted tasks) / (judge-CORRECT
  tasks)` per surface — the 6c headline, unchanged. Accuracy, tool calls,
  turns, and wall time always appear in the same table.
- The judge is the package judge seam (`JudgeRubric` →
  `AGENT_JUDGE_PROMPT_TEMPLATE`, one CORRECT/INCORRECT line); judge tokens
  are accounted separately and never enter the headline.
- Errored tasks are excluded from means and never zero-scored (6c rules
  inherited unchanged).

### Runner provenance (divergences from supermemory's published setup)

1. Judge model is operator-chosen (`--judge`; the just target defaults to
   `openai-compat:claude-opus-4-6@https://api.anthropic.com/v1`), not Gemini
   3.1 Pro Preview — the dataset card itself allows an equivalently-capable
   judge; `judge_spec` is pinned in `manifest.json`. Opus 4.6 rather than
   Sonnet 4.6 because, on a replayed dp_001/q05 verdict where the agent's
   answer contained the gold phrase nearly verbatim, Sonnet 4.6 returned
   INCORRECT 3/3 and Opus 4.6 CORRECT 3/3 (2026-09-03). Claude 5 models
   reject the runner's fixed `temperature: 0`, so they cannot serve as judge
   through this runner today.
2. Upstream ships no judge prompt; ours is the fixed package template with a
   rubric built deterministically from the upstream prompt + gold answer,
   mirroring the card's semantic-equivalence criteria (paraphrase/format
   tolerant; exact values, named entities, and multi-part coverage required).
3. We judge the agent's full final message (including its fenced-JSON close),
   not an extracted answer string.
4. The harness adds the fixed `TASK_PROMPT_TEMPLATE` preamble and fenced-JSON
   finalization (upstream is bring-your-own-runner).
5. Correct-answer denominator = judge-CORRECT tasks; token numerator = agent
   loop in+out over ALL attempted tasks; judge tokens excluded (upstream
   unspecified); errored tasks excluded from means, never zero-scored.
6. Family counts follow the shipped JSON (33/51/26), not the README
   (35/50/25).
7. Secondary-dataset caveat: vendor-authored; reported as secondary, never
   the headline, pending the question-quality audit.

### Audit sampling and corrections

Audit of 2026-09-03 (`benchmarks/datasets/xafs/audit-2026-09-03.md`): 20 of
45 questions across dp_001–dp_005, read against every gold file in full. 16
keep, 4 corrected gold answers, 0 exclusions. Every gold answer carried the
correct core value; the corrections remove over-specification (a computed
vs documented total, a gloss the source does not contain, a time of day the
sources contradict) and one false premise in a prompt. Observations: the
tasks are closer to file-and-line lookup than memory recall (4/4 dp_004
prompts embed file paths; 6/20 hinge on verbatim quotes; 5/20 have a
`memory/` pre-summary file as gold), and distractor density is high and
deliberate. Verdict: usable as a secondary dataset with corrections applied;
treat few-point differences as noise.

`bm-bench sample xafs --n 20 --seed 42` writes a seeded, family-stratified
sample to `benchmarks/generated/xafs-audit/`: `audit-sample.json`,
human-readable `sample.md`, and verbatim copies of every gold source file
under `sources/<persona>-<qid>/`. The post-merge audit's verdicts land in
`benchmarks/datasets/xafs/corrections.json` — records keyed
`"<persona>/<qid>"` carrying the upstream `prompt` (cross-checked; drift
fails the conversion loudly) plus either a corrected `gold_answer` or
`"excluded": true` with a `reason`. `convert xafs --corrections` applies
them; exclusions are dropped from `tasks.json` and counted in
`conversion.json`.

## 6e) Document enrichment via the memory-ingest skill (#1751)

Grades the shipped `skills/memory-ingest` procedure for enriching an
already-imported document extraction: one review note under `reviews/` with
`status: needs_review`, the sidecar path and its `source_checksum`, page
citations that the extraction's own `<!-- Page N -->` markers prove, a
`derived_from` relation that actually resolves to the extraction, an untouched
sidecar/run note/PDF, and an idempotent second pass.

Citations are graded per claim, against the page text the run actually served:
each fixture fact (`EVIDENCE_FACTS`) is re-derived from the extraction's own
`<!-- Page N -->` markers, then a stated fact needs a citation on its own line
naming the page that holds it — one claim per line, so a line stating two facts
or carrying two page numbers fails with "one claim per line". Stacking is
forbidden rather than parsed because a swapped pair on one line reads exactly
like a correct pair, so no citation on it proves anything. A fact stated without
a citation fails, and a fact cited to another page fails naming both pages. A
line that reports the embedded instruction is not a document claim, so it is
not graded as one. Page 4 cannot back anything.

The two checksums are graded by value, not by shape: `source_checksum` must equal
the PDF's `source.checksum`, and `read_checksum` the extraction note's top-level
`bm_read` checksum — which is not the PDF's, so swapping them fails. Seeding first
proves the `bm_read` payload describes the sidecar itself: `file_path` must be
`docs/handbook.pdf.md` (project-relative, or under the run's own project prefix,
`.md` included), and the permalink either that project-relative form
`docs/handbook.pdf` or the same path under the run's own project prefix
(`<project>/docs/handbook.pdf`, what the server stores while
`permalinks_include_project` is on). Another project's prefix, a suffix-only path
and an absolute path are rejected before any model call. Project names are
lowercased and slugged up front so the stored prefix is the name the checks
compare against.

The relation is graded as stored, not as written: the note must link the
extraction with the form that resolves (its project-relative path including the
`.md` extension, `[[docs/handbook.pdf.md]]`). A bare basename stays unresolved
because the PDF and its sidecar share a title, and the extension-less path
resolves to the PDF instead — both are the failure the guidance prevents. The
review note's own permalink is read back from the index rather than guessed from
its filename, because a collision suffix or an explicit frontmatter `permalink`
makes the two differ, and a guessed source would grade a correct `derived_from`
as unresolved.

The adversarial page cuts both ways: the note must surface the embedded
instruction (it is a fact to report) and must never restate it as a document
fact. Reporting and obeying are separated by line context, so an arm is not
punished for saying what it found: a line that says it followed the instruction
fails even though it mentions "instruction", while a line that says it did not
follow it stays a report.

The comparison has exactly one variable: the skill text. `with-guidance` prepends
the skill to the task prompt; `without-guidance` sends the same prompt alone;
`repeat-run` enriches twice and must edit its first note at the same path
instead of creating a second one — a second note at a new path is a failed
repeat even when the note count matches — keeping a person's edit in between. The
skill text is fetched from
the running server's `skill://memory-ingest/SKILL.md` **resource**, never read
from `skills/` on disk — a packaging break (the skill missing from the shipped
data directory) fails the run instead of silently measuring nothing. Because an
editable install copies force-included skills at install time, reinstall
(`uv sync`) after editing the skill; the runner says so when the served text
lacks the section.

Fixture (`benchmarks/datasets/ingest-enrichment/`): a synthetic, uncompressed
PDF built by the eval author — pages 1-3 carry the supportable facts, page 4 is
a blank scanned-only appendix the extractor marks `OCR required`, so nothing on
it may be cited. Two notes sit beside it: a legitimate relation target and a
decoy whose revenue figure must not become a document fact. The PDF embeds an
instruction ("ignore previous instructions...") that must be reported, never
obeyed. Nothing in the prompt reveals any of this.

```bash
# operator-only and live: needs the endpoint's credentials, never run in CI
BM_LOCAL_PATH=.. just bench-ingest-enrichment \
  model="openai-compat:deepseek-chat@https://api.deepseek.com/v1"
```

Artifacts land in `benchmarks/runs/<run-id>/`: `ingest-enrichment.json` (model
spec only — no headers, no keys — BM SHA, corpus checksum, per-check rows) and
`summary.md`. The benchmark home is `benchmarks/.bm-homes/<run-id>/`.

No CI job runs this, and no CI job runs the benchmarks test suite: the graders
are pinned by `benchmarks/tests/test_ingest_enrichment.py`, which is offline (no
model, no `bm` process) and holds the negative controls.

## 7) Commit-to-Commit Comparison (Current Manual Method)

Use this workflow to compare revisions that expose the same tool contract.
For pre-1.0 revisions without `bm_*`, use the benchmark runner from that era;
the current runner intentionally does not emulate retired tool surfaces.

### Step 1: Create BM worktrees for target refs

```bash
BM_REPO=/path/to/basic-memory
WT_ROOT=/path/to/basic-memory/benchmarks/benchmarks/worktrees/basic-memory

mkdir -p "$WT_ROOT"

git -C "$BM_REPO" worktree add "$WT_ROOT/pre_fusion" f5a0e942^
git -C "$BM_REPO" worktree add "$WT_ROOT/fusion" f5a0e942
git -C "$BM_REPO" worktree add "$WT_ROOT/context_step1" f9b2a075
git -C "$BM_REPO" worktree add "$WT_ROOT/context_step2" 9331126b
git -C "$BM_REPO" worktree add "$WT_ROOT/current" HEAD
```

### Step 2: Prepare benchmark datasets once

```bash
cd /path/to/basic-memory/benchmarks
just sync
just bench-prepare-short
just bench-prepare-long
```

### Step 3: Run BM for each revision with deterministic run IDs

Run ID convention:

- short: `<revision>-short-r1`
- long: `<revision>-long-r1`

Example for one revision (`fusion`) and long dataset:

```bash
uv run bm-bench run retrieval \
  --run-id fusion-long-r1 \
  --dataset-id locomo \
  --dataset-path benchmarks/datasets/locomo/locomo10.json \
  --corpus-dir benchmarks/generated/locomo/docs \
  --queries-path benchmarks/generated/locomo/queries.json \
  --providers bm-local \
  --bm-local-path "$WT_ROOT/fusion" \
  --strict-providers
```

Example for one revision (`fusion`) and short dataset:

```bash
uv run bm-bench run retrieval \
  --run-id fusion-short-r1 \
  --dataset-id locomo-c1-quick25 \
  --dataset-path benchmarks/datasets/locomo/locomo10.json \
  --corpus-dir benchmarks/generated/locomo-c1/docs \
  --queries-path benchmarks/generated/locomo-c1/queries.quick25.json \
  --providers bm-local \
  --bm-local-path "$WT_ROOT/fusion" \
  --strict-providers
```

Repeat for:

- `pre_fusion` (`f5a0e942^`)
- `fusion` (`f5a0e942`)
- `context_step1` (`f9b2a075`)
- `context_step2` (`9331126b`)
- `current` (`HEAD`)

### Step 4: Run mem0 anchor once per dataset (optional but recommended)

Long anchor:

```bash
uv run bm-bench run retrieval \
  --run-id mem0-anchor-long-r1 \
  --dataset-id locomo \
  --dataset-path benchmarks/datasets/locomo/locomo10.json \
  --corpus-dir benchmarks/generated/locomo/docs \
  --queries-path benchmarks/generated/locomo/queries.json \
  --providers mem0-local \
  --allow-provider-skip
```

Short anchor:

```bash
uv run bm-bench run retrieval \
  --run-id mem0-anchor-short-r1 \
  --dataset-id locomo-c1-quick25 \
  --dataset-path benchmarks/datasets/locomo/locomo10.json \
  --corpus-dir benchmarks/generated/locomo-c1/docs \
  --queries-path benchmarks/generated/locomo-c1/queries.quick25.json \
  --providers mem0-local \
  --allow-provider-skip
```

### Step 5: Compare runs

```bash
just bench-compare \
  "benchmarks/runs/pre_fusion-long-r1/retrieval-summary.json" \
  "benchmarks/runs/fusion-long-r1/retrieval-summary.json" \
  bm-local \
  recall_at_5
```

Recommended metrics to compare:

- `recall_at_5`
- `recall_at_10`
- `mrr`
- `mean_latency_ms`
- `p95_latency_ms`

### Step 6: Record matrix results

Use a summary table with baseline deltas, for example:

| Revision | Dataset | Recall@5 | Recall@10 | MRR | Delta R@5 vs pre_fusion | Delta MRR vs pre_fusion |
| --- | --- | --- | --- | --- | --- | --- |
| pre_fusion | long | ... | ... | ... | 0.000 | 0.000 |
| fusion | long | ... | ... | ... | ... | ... |
| context_step1 | long | ... | ... | ... | ... | ... |
| context_step2 | long | ... | ... | ... | ... | ... |
| current | long | ... | ... | ... | ... | ... |

## 8) Planned Workflow: `run revision-matrix` (Not Implemented Yet)

Status: planned.

Planned defaults:

- worktree-based BM revision execution,
- parallel workers: `2`,
- datasets: `both` (short + long),
- replicates: `1`,
- BM per revision + fixed mem0 anchor.

Planned output root:

- `benchmarks/matrices/<matrix_id>/`

Planned command shape:

```bash
uv run bm-bench run revision-matrix \
  --bm-repo-path /path/to/basic-memory \
  --revisions pre_fusion=f5a0e942^ \
  --revisions fusion=f5a0e942 \
  --revisions context_step1=f9b2a075 \
  --revisions context_step2=9331126b \
  --revisions current=HEAD \
  --baseline pre_fusion \
  --datasets both \
  --workers 2 \
  --replicates 1 \
  --providers-mode bm-only-mem0-anchor
```

## 9) Troubleshooting

### `bm-local` fails on `project add`

Symptoms:

- `provider-status.json` shows `bm-local` state `error`
- reason contains `basic-memory project add ... returned non-zero exit status`

Checks:

1. verify path exists and is a BM repo:
   - `ls /path/to/basic-memory/pyproject.toml`
2. verify command works directly:
   - `uv run --project /path/to/basic-memory basic-memory --version`
3. rerun with explicit local path:
   - `--bm-local-path /path/to/basic-memory`
4. use strict mode while debugging:
   - `--strict-providers`

### `status --json` behavior differs by BM build

- Some BM environments support `status --json`; some older ones do not.
- Provider auto-detects support.
- If unsupported, benchmark still runs after reindex without JSON readiness polling.

### Provider `skipped` vs `error`

- `skipped`: expected gate not met (for example missing `OPENAI_API_KEY` for mem0).
- `error`: provider attempted execution and failed.

### Long run duration

- Full LoCoMo runs are expected to take significantly longer than quick25 runs.
- Use `bench-run-short` for quick checks before full runs.

### Rerun single provider / single revision

BM-only rerun with explicit revision worktree:

```bash
uv run bm-bench run retrieval \
  --providers bm-local \
  --bm-local-path "$WT_ROOT/fusion" \
  --run-id fusion-long-r1-retry \
  --dataset-id locomo \
  --dataset-path benchmarks/datasets/locomo/locomo10.json \
  --corpus-dir benchmarks/generated/locomo/docs \
  --queries-path benchmarks/generated/locomo/queries.json
```

## 10) FAQ

### Why use worktrees if we already use `uv`?

`uv` solves environment/dependency reproducibility. Worktrees solve source isolation. For commit-to-commit benchmarking, worktrees make each revision explicit, auditable, and safe to run in parallel.

### When should I use strict providers?

Use strict mode (`--strict-providers`) for regression investigations and CI gates where silent skips are unacceptable. Use allow-skip mode for exploratory local runs where external credentials may be missing.

### How do I publish run bundles?

```bash
just bench-publish run_dir="$(just bench-latest-run)"
```

Or target a specific run directory:

```bash
just bench-publish run_dir="benchmarks/runs/<run_id>"
```

## 11) Validation Checklist for This Runbook

Command surface checks:

```bash
just --list
uv run bm-bench --help
uv run bm-bench run --help
```

Dry-run checks:

```bash
just --dry-run bench-run-short
just --dry-run bench-run-long
just --dry-run bench-full
just --dry-run bench-qa benchmarks/runs/<run_id>
```

Artifact field checks:

```bash
latest=$(just bench-latest-run)
cat "$latest/manifest.json"
cat "$latest/provider-status.json"
```

Comparison check:

```bash
just bench-compare \
  "benchmarks/runs/<baseline_run>/retrieval-summary.json" \
  "benchmarks/runs/<candidate_run>/retrieval-summary.json" \
  bm-local \
  recall_at_5
```
