# Performance Benchmarks

This directory contains performance benchmark tests for Basic Memory search indexing and retrieval.

## Purpose

These benchmarks measure baseline performance to track improvements from optimizations. They are particularly important for:
- Local semantic search throughput and query latency
- Large repositories (100s to 1000s of files)
- Validating optimization efforts before and after ranking/indexing changes

## Running Benchmarks

### Run all benchmarks (excluding slow ones)
```bash
pytest test-int/test_search_performance_benchmark.py -v -m "benchmark and not slow"
```

### Run specific benchmark
```bash
# Cold indexing throughput (300 notes)
pytest test-int/test_search_performance_benchmark.py::test_benchmark_search_index_cold_start_300_notes -v

# Query latency for fts/vector/hybrid
pytest test-int/test_search_performance_benchmark.py::test_benchmark_search_query_latency_by_mode -v

# Retrieval quality (hit@1, recall@5, mrr@10) for lexical/paraphrase suites
pytest test-int/test_search_performance_benchmark.py::test_benchmark_search_quality_recall_by_mode -v

# Incremental re-index (80 changed notes out of 800)
pytest test-int/test_search_performance_benchmark.py::test_benchmark_search_incremental_reindex_80_of_800_notes -v -m slow
```

### Run all benchmarks including slow ones
```bash
pytest test-int/test_search_performance_benchmark.py -v -m benchmark
```

### Multilingual embedding model comparison

The multilingual harness runs one FastEmbed model per process so model-load and RSS measurements
remain isolated. It supports SQLite/sqlite-vec, PostgreSQL/pgvector, and PostgreSQL/Milvus. The
Milvus case uses the production adapter with an isolated Milvus Lite database:

```bash
just benchmark-multilingual bge-small-en sqlite vector 0.55
just benchmark-multilingual multilingual-minilm postgres vector 0.55
just benchmark-multilingual multilingual-minilm milvus vector 0.55
just benchmark-multilingual-compare sqlite vector 0.55
just benchmark-multilingual-compare milvus vector 0.55
```

See [Multilingual Embedding Benchmark](../docs/multilingual-embedding-benchmark.md) for the corpus,
model keys, metrics, initial results, and Cloud handoff.

### Write JSON benchmark artifacts
```bash
BASIC_MEMORY_BENCHMARK_OUTPUT=.benchmarks/search-benchmarks.jsonl \
pytest test-int/test_search_performance_benchmark.py -v -m benchmark
```

### Compare two benchmark runs
```bash
uv run python test-int/compare_search_benchmarks.py \
  .benchmarks/search-baseline.jsonl \
  .benchmarks/search-candidate.jsonl \
  --show-missing

# via just
just benchmark-compare .benchmarks/search-baseline.jsonl .benchmarks/search-candidate.jsonl table --show-missing
```

Optional filters:
```bash
uv run python test-int/compare_search_benchmarks.py \
  .benchmarks/search-baseline.jsonl \
  .benchmarks/search-candidate.jsonl \
  --benchmarks "cold index (300 notes),query latency (hybrid)"
```

Markdown output for PR comments:
```bash
uv run python test-int/compare_search_benchmarks.py \
  .benchmarks/search-baseline.jsonl \
  .benchmarks/search-candidate.jsonl \
  --format markdown
```

### Skip benchmarks in regular test runs
```bash
pytest -m "not benchmark"
```

### Optional guardrails (recommended for nightly runs only)
```bash
BASIC_MEMORY_BENCH_MIN_COLD_NOTES_PER_SEC=80 \
BASIC_MEMORY_BENCH_MIN_INCREMENTAL_NOTES_PER_SEC=60 \
BASIC_MEMORY_BENCH_MAX_FTS_P95_MS=30 \
BASIC_MEMORY_BENCH_MAX_VECTOR_P95_MS=45 \
BASIC_MEMORY_BENCH_MAX_HYBRID_P95_MS=60 \
pytest test-int/test_search_performance_benchmark.py -v -m benchmark
```

Guardrails are opt-in. When threshold environment variables are not set, tests only report metrics.

## Search traffic

`test-int/test_search_traffic.py` measures what a search reads out of the database, in bytes
and rows, rather than how long it takes (#1746). Its **bytes** are decoded Python value sizes:
an estimate of what the application holds after the driver hands a result back. They are not
network traffic or egress, and budget assertions compare them across runs of one backend.

Every statement is attributed to a phase by the first fragment table entry it matches
(`PHASE_FRAGMENTS`): `page_text`, `retrieval`, `candidate_rows`, `page_hydration`,
`index_state`, and `other` for anything the table does not recognize. The report prints all of
them, including `other`, plus the first unmatched statement labels, so a fragment that stops
matching is visible instead of quietly moving bytes.

### What the ordinary test guards

`test_frontmatter_metadata_rides_the_page_and_not_the_candidate_pool` seeds 60 notes of 3 KB
with vectors, then checks that:

- page 3 at page size 10 is the same rows as rows 20–30 of a single page of 30, with no
  duplicates, so deep pages neither drift nor skip;
- every candidate read selects only the search row: it never reads `entity.entity_metadata`,
  keeps `NULL AS content_snippet` when it mentions the snippet column (no note text), and the
  pool it reads is the whole corpus — so adding 1 KiB of frontmatter to every note leaves the
  `candidate_rows`, `page_text` and `retrieval` bytes identical;
- one capped snippet is read per returned row and at most `TOP_CHUNKS_PER_RESULT` chunk texts
  per returned row, on a deep page too;
- hydration reads exactly one page of entity rows, and giving those entities 1 KiB of
  frontmatter leaves the `candidate_rows`, `page_text` and `retrieval` bytes identical while
  the entity-row bytes grow by at least the frontmatter difference of the notes that page
  returned — the bound follows the hydrated rows, so a different page-1 ranking cannot make it
  stricter than the bytes those rows carry.

A note's frontmatter lives on its entity row; its `search_index` row carries only the note type
and tags. The A/B byte comparison above, not the SQL text, is what proves that split.

### Running it

```bash
# The ordinary test: SQLite (the default backend)
just fast-test test-int/test_search_traffic.py -m "not benchmark"

# The same test against Postgres through testcontainers
BASIC_MEMORY_TEST_POSTGRES=1 just fast-test test-int/test_search_traffic.py -m "not benchmark"

# The benchmark: corpus sizes 60 and 300, 1 KiB of frontmatter, pages 1 and 3
BASIC_MEMORY_SEARCH_TRAFFIC_CORPORA=60,300 \
BASIC_MEMORY_SEARCH_TRAFFIC_METADATA_BYTES=1024 \
just fast-test test-int/test_search_traffic.py -m benchmark -s

# JSONL artifacts, one record per case
BASIC_MEMORY_BENCHMARK_OUTPUT=.benchmarks/search-traffic.jsonl \
BASIC_MEMORY_SEARCH_TRAFFIC_CORPORA=60,300 \
just fast-test test-int/test_search_traffic.py -m benchmark -s

# A larger opt-in run: seeding dominates, so give it more corpus and more frontmatter
BASIC_MEMORY_SEARCH_TRAFFIC_CORPORA=60,300,1000 \
BASIC_MEMORY_SEARCH_TRAFFIC_METADATA_BYTES=1024 \
just fast-test test-int/test_search_traffic.py -m benchmark -k metadata_and_corpus -s
```

`BASIC_MEMORY_SEARCH_TRAFFIC_CORPORA` takes any comma-separated list of note counts and
defaults to `60,300`; it needs at least `3 * page_size + 1` notes so page 3 is full, and a
short page fails the test instead of reporting itself as cheap. Each measured page must return
`page_size` results; `BASIC_MEMORY_SEARCH_TRAFFIC_METADATA_BYTES` sets the frontmatter size and
defaults to `1024`. Candidate pools are corpus-capped: each retrieval leg asks for
`(page_size + 1 + offset) * 10` rows, and hybrid runs two legs, so candidate reads report twice
that -- 220 rows at page 1 of 300 notes and 600 at page 3. Both legs are capped by the corpus,
so page 1 of 60 notes already reads 120 rows and a larger pool needs more seeded notes.
Seeding dominates the run time.

`test_benchmark_search_traffic` stays as it was: it sweeps every retrieval mode and both
queries, plus unfiltered hybrid runs, over `BASIC_MEMORY_SEARCH_TRAFFIC_NOTES` notes of 40 KB
(`BASIC_MEMORY_SEARCH_TRAFFIC_NOTES=300` by default), so FTS, vector and unfiltered transfer at
production note sizes keep being reported. `just test-benchmark` runs both benchmarks.

There is no timing gate anywhere in this file: elapsed time is printed and written to the
artifact, never asserted. Ranking and production behavior are not changed by it.

### Measured on This Branch

Hybrid search, `page_size=10`, 3 KB notes, 1 KiB frontmatter, one query, on Postgres 16. Every
figure is a decoded value size — an estimate of what the application holds, not network egress.
Every measured page returned 10 results.

| corpus | page | candidate rows | candidate KiB | page_text rows | page_text KiB | hydration KiB | total KiB |
| -----: | ---: | -------------: | ------------: | -------------: | ------------: | ------------: | --------: |
|     60 |    1 |            120 |          16.0 |             60 |          66.8 |          12.6 |     108.6 |
|     60 |    3 |            120 |          16.0 |             60 |          64.2 |          12.8 |     106.2 |
|    300 |    1 |            220 |          29.6 |             60 |          65.1 |          12.7 |     126.3 |
|    300 |    3 |            600 |          80.6 |             60 |          60.0 |          12.8 |     194.4 |

SQLite's decoded totals for the same four cases were 113.7, 112.9, 137.8 and 230.2 KiB, with
candidate rows of 120, 120, 220 and 600. Text reads stayed page-bounded at 60 rows and 60–66 KiB
in every case; the candidate pool is what grows with the offset.

## Benchmark Output

Each benchmark provides detailed metrics including:

- **Performance Metrics**:
  - Total indexing/re-index time
  - Notes processed per second
  - Query latency percentiles (p50/p95/p99)
  - Retrieval quality metrics (hit@1, recall@5, mrr@10)

- **Database Metrics**:
  - Final SQLite database size for the benchmark run

- **Operation Counts**:
  - Notes indexed
  - Notes re-indexed
  - Queries executed per retrieval mode

- **Optional JSON Artifacts**:
  - One JSON object per benchmark test run when `BASIC_MEMORY_BENCHMARK_OUTPUT` is set
  - Includes benchmark name, UTC timestamp, and metric values

## Example Output

```
BENCHMARK: cold index (300 notes)
notes indexed: 300
elapsed (s): 11.4820
notes/sec: 26.13
sqlite size (MB): 4.83

BENCHMARK: query latency (hybrid)
queries executed: 32
avg latency (ms): 3.40
p50 latency (ms): 2.94
p95 latency (ms): 5.88
p99 latency (ms): 6.21
```

## Interpreting Results

### Good Performance Indicators
- **notes/sec stays stable across runs**: indexing path changes are not regressing
- **p95 query latency stays stable**: retrieval changes are not regressing tail latency
- **recall@5 and mrr@10 stay stable or improve**: relevance quality is not regressing
- **sqlite size growth stays proportional to note volume**: vector/index growth remains predictable

### Areas for Improvement
- **indexing throughput drops significantly**: inspect per-note indexing and vector chunking
- **p95/p99 latency spikes**: inspect fusion and vector candidate scans
- **quality metrics drop**: inspect ranking fusion and chunking strategy
- **db size growth is disproportionate**: inspect chunk sizing and duplicated indexed text

## Tracking Improvements

Before making optimizations:
1. Run benchmarks to establish baseline
2. Optionally set `BASIC_MEMORY_BENCHMARK_OUTPUT` to capture machine-readable metrics
3. Save output for comparison
4. Note any particular pain points (e.g., slow search indexing)

After optimizations:
1. Run the same benchmarks
2. Compare metrics:
   - Notes/sec should increase for indexing and incremental re-index
   - p95/p99 query latency should decrease or remain stable
   - SQLite size should remain proportional to note volume
3. Optionally run with guardrail env vars in nightly CI to catch regressions
4. Document improvements in PR

## Guardrail Environment Variables

- `BASIC_MEMORY_BENCH_MIN_COLD_NOTES_PER_SEC`
- `BASIC_MEMORY_BENCH_MAX_COLD_SQLITE_SIZE_MB`
- `BASIC_MEMORY_BENCH_MIN_INCREMENTAL_NOTES_PER_SEC`
- `BASIC_MEMORY_BENCH_MAX_INCREMENTAL_SQLITE_SIZE_MB`
- `BASIC_MEMORY_BENCH_MAX_FTS_P95_MS`
- `BASIC_MEMORY_BENCH_MAX_FTS_P99_MS`
- `BASIC_MEMORY_BENCH_MAX_VECTOR_P95_MS`
- `BASIC_MEMORY_BENCH_MAX_VECTOR_P99_MS`
- `BASIC_MEMORY_BENCH_MAX_HYBRID_P95_MS`
- `BASIC_MEMORY_BENCH_MAX_HYBRID_P99_MS`
- `BASIC_MEMORY_BENCH_MIN_LEXICAL_FTS_RECALL_AT_5`
- `BASIC_MEMORY_BENCH_MIN_LEXICAL_FTS_MRR_AT_10`
- `BASIC_MEMORY_BENCH_MIN_LEXICAL_VECTOR_RECALL_AT_5`
- `BASIC_MEMORY_BENCH_MIN_LEXICAL_VECTOR_MRR_AT_10`
- `BASIC_MEMORY_BENCH_MIN_LEXICAL_HYBRID_RECALL_AT_5`
- `BASIC_MEMORY_BENCH_MIN_LEXICAL_HYBRID_MRR_AT_10`
- `BASIC_MEMORY_BENCH_MIN_PARAPHRASE_FTS_RECALL_AT_5`
- `BASIC_MEMORY_BENCH_MIN_PARAPHRASE_FTS_MRR_AT_10`
- `BASIC_MEMORY_BENCH_MIN_PARAPHRASE_VECTOR_RECALL_AT_5`
- `BASIC_MEMORY_BENCH_MIN_PARAPHRASE_VECTOR_MRR_AT_10`
- `BASIC_MEMORY_BENCH_MIN_PARAPHRASE_HYBRID_RECALL_AT_5`
- `BASIC_MEMORY_BENCH_MIN_PARAPHRASE_HYBRID_MRR_AT_10`

## Related Issues

- [#351: Performance: Optimize sync/indexing for cloud deployments](https://github.com/basicmachines-co/basic-memory/issues/351)

## Test File Generation

Benchmarks generate realistic markdown notes with:
- YAML frontmatter with tags
- Multiple markdown sections per note
- Repeated domain-specific terms for retrieval-mode comparisons
- Sufficient content length to exercise chunk-based semantic indexing
