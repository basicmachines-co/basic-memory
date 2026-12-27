# Selective retrieval experiment

Keep the current hybrid search defaults. The useful optimization here is to use an index
when **every** valid result must contain a literal. If the search accepts *any* query word,
the rarest word can be a distraction. Removing other words can discard an answer before
the reranker sees it.

This branch contains opt-in benchmarks only. It leaves shipped queries, schema, fusion
and reranking unchanged. The design borrows the idea of skipping impossible matches from
[Databricks Search Optimization](https://www.databricks.com/blog/accelerating-full-text-search-lakehouse-search-optimization).
The implementations below use native database indexes on a fixed snapshot.

## Wildcard permalink search

The [repository benchmark](../test-int/semantic/test_needle_scale.py) calls
`repo.search(permalink_match=..., limit=10)` on 5,000 notes named `note-1` through
`note-5000`. The SQLite prototype preselects rowids using a separate FTS5 trigram
index and rechecks the original GLOB predicate. It only takes this path if some literal
trigram appears in fewer than 15% of rows. PostgreSQL uses the same LIKE query before
and after adding a pg_trgm GIN index. The planner chooses how to execute it.
Each trial checks the exact ordered first page against the original repository call.

Times are median / p95 in milliseconds for 20 warm calls after one warmup, before
and then after building the index.

| DB | Pattern | Current | Prototype |
| --- | --- | --- | --- |
| sqlite | `*1234*` | 2.41 / 2.95 | 0.72 / 2.68 |
| sqlite | `*99999*` | 2.37 / 2.66 | 0.57 / 0.66 |
| sqlite | `*note*` | 5.00 / 5.62 | 5.15 / 8.03 |
| sqlite | `*42*` | 2.56 / 3.03 | 3.15 / 5.90 |
| postgresql | `*1234*` | 22.59 / 30.38 | 23.39 / 29.89 |
| postgresql | `*99999*` | 21.05 / 23.01 | 20.96 / 27.90 |
| postgresql | `*note*` | 21.94 / 34.03 | 22.29 / 45.33 |
| postgresql | `*42*` | 20.83 / 30.44 | 23.96 / 30.75 |

The rare SQLite lookup improved by about 3.4×. Broad and short patterns still
showed some higher timings despite bypassing the index. We saw no consistent
repository-level win on PostgreSQL. This run does not justify a rollout.

## Literal substring control

The [isolated SQL benchmark](../test-int/semantic/test_needle_literal.py) compares
`LIKE '%literal%'` over 10,000 synthetic bodies with and without a trigram index.
The rare string occurs inside a longer identifier in three rows. Another 999 rows
contain all four trigrams separately. Every run compared **all** IDs with a scan.
This measures the cost of a substring predicate. Ordinary hybrid searches already
have full-text indexes, so these speedups cannot be extrapolated to them.

| DB | Literal | Matches | Scan | Always FTS5 | Adaptive / planner |
| --- | --- | --- | --- | --- | --- |
| sqlite | 4f8be2 | 3 | 4.62 / 4.77 | 1.45 / 1.65 | 1.38 / 1.57 |
| sqlite | zzzzzz | 0 | 2.11 / 2.53 | 0.19 / 0.23 | 0.20 / 0.21 |
| sqlite | weekly | 10000 | 5.19 / 5.97 | 10.58 / 13.24 | 5.13 / 5.87 |
| sqlite | 4f | 6311 | 6.14 / 6.31 | 7.13 / 7.39 | 5.92 / 6.20 |
| postgresql | 4f8be2 | 3 | 6.33 / 6.93 | — | 1.28 / 1.61 |
| postgresql | zzzzzz | 0 | 4.24 / 4.80 | — | 0.35 / 0.47 |
| postgresql | weekly | 10000 | 5.79 / 84.31 | — | 6.06 / 85.41 |
| postgresql | 4f | 6311 | 6.61 / 7.86 | — | 54.04 / 55.89 |

For SQLite the final column uses the same 15% rule, including the routing decision in
the timer. For PostgreSQL it uses the planner. EXPLAIN showed bitmap index scans with
a recheck for rare and absent literals and sequential scans for the other two cases.

Index build time was 142 ms on SQLite plus 57 ms to load 4,905 trigram frequencies,
and 712 ms on PostgreSQL. These are one-time builds, excluding write maintenance.

**PostgreSQL caveat.** The separate EXPLAIN above did not reflect every cached execution.
The two-character pattern regressed from 6.61 to 54.04 ms. A diagnostic rerun logged
the prepared statement counters. All 21 indexed executions of that pattern used a generic
plan (54.69 ms median). With transaction-local `force_custom_plan`, all 21 used a custom
plan (6.60 ms). The rare pattern still took just 1.13 ms. The harness includes this
diagnostic. Avoid changing a server-wide setting based on this microbenchmark.

## Hybrid search

Thanks to [MarcoG57](https://github.com/MarcoG57) for the controlled regression
and query-coverage implementation in [#2433](https://github.com/basicmachines-co/basic-memory/pull/2433).
The benchmark adapts the example from [#2429](https://github.com/basicmachines-co/basic-memory/issues/2429)
with an answer about backups at cosine 0.6 and a bag note matching only “laptop”.
On **both** backends only the coverage patch put the answer first. A faster literal
lookup cannot change the normalization that favors the bag note.

The [hybrid benchmark](../test-int/semantic/test_needle_benchmark.py) runs four policies.

- **Main** uses the production relaxed OR query after a strict miss.
- **Rare** keeps only the least frequent observed word, breaking ties alphabetically.
- **Guarded** requires two terms present in at most 5% of notes each and a term present
  in at least 20%. It keeps rare and unobserved terms. Both experiments only intervene
  for at least three ASCII alphabetic retry terms. Frequencies are exact word counts
  by document, with no stemming, computed once from bodies before searching.
- **Coverage** runs the contributor's diff at `57923bd5a` applied to `c5cfec621` in
  a separate process. It weights relaxed matches by the fraction of words matched.

We used the first 200 questions after shuffling 1,536 non-adversarial LoCoMo questions
with evidence using seed 2429. The 272 session bodies use document IDs as titles.
BGE small en v1.5 embeds documents and queries. Minimum similarity is 0.55.
The first three policies rotate on one index. Coverage has a separately built index.
Each policy gets a warmup. One timed observation per question includes repository
retrieval and fusion, excluding API transport, index construction and log formatting.

Hit columns count questions with **any** labeled session at that cutoff. MRR@10 uses
the first labeled session and zero for misses. Gains/losses compare top-10 hits
with main by question ID. FTS is the median traced time for the lexical leg.
Total is median / p95 wall time in ms. The legs overlap. SQLite retried 147 questions and PostgreSQL retried 94.

| DB | Policy | Hit@1 | Hit@10 | MRR@10 | Gained / lost | FTS ms | Total ms |
| --- | --- | --- | --- | --- | --- | --- | --- |
| sqlite | main | 122 | 186 | 0.7159 | 0 / 0 | 5.72 | 26.52 / 35.43 |
| sqlite | rare | 87 | 172 | 0.558 | 2 / 16 | 3.34 | 26.05 / 35.83 |
| sqlite | guarded | 116 | 185 | 0.687 | 0 / 1 | 4.38 | 26.28 / 34.93 |
| sqlite | coverage | 125 | 187 | 0.7319 | 3 / 2 | 6.17 | 24.95 / 35.01 |
| postgres | main | 116 | 188 | 0.7063 | 0 / 0 | 49.79 | 192.19 / 246.36 |
| postgres | rare | 108 | 175 | 0.6414 | 3 / 16 | 47.1 | 193.00 / 237.54 |
| postgres | guarded | 116 | 186 | 0.7034 | 1 / 3 | 48.83 | 192.00 / 241.68 |
| postgres | coverage | 124 | 190 | 0.7367 | 3 / 1 | 54.35 | 197.11 / 261.91 |

These are exploratory single-machine timings (Apple M1 Pro, Python 3.14.8,
SQLite 3.53.1, PostgreSQL 16 in Docker with SQLAlchemy NullPool
opening fresh connections). Some runs overlapped setup of other tests. Small differences and
cross-process timing comparisons are inconclusive. Four additional prompts per policy
exercised Jina v1 tiny en reranking as a smoke test only. This sample cannot establish
a reranker benefit or multilingual behavior.

Coverage improved first-place hits on both backends while increasing median lexical
time. The guarded heuristic saved less than 0.3 ms in median total time on each backend
and lost some top-10 hits. All four reranked smoke queries had a top-10 hit for each
policy, three at rank one.

### Stress case

The synthetic FTS test rotates policies for 12 measured calls per query after a
warmup. It uses 5,000 rows, a fixed SQL limit of 100 and no vector work.

| DB | Query | Main ms | Rare ms | Guarded ms |
| --- | --- | --- | --- | --- |
| sqlite | strict | 1.54 | 1.50 | 1.57 |
| sqlite | selective | 16.83 | 1.76 | 1.82 |
| sqlite | one_rare | 19.41 | 2.96 | 18.92 |
| sqlite | distractors | 18.03 | 2.47 | 2.37 |
| sqlite | broad | 19.16 | 17.48 | 19.43 |
| postgres | strict | 42.25 | 42.01 | 41.79 |
| postgres | selective | 81.59 | 67.87 | 69.97 |
| postgres | one_rare | 97.75 | 81.35 | 95.67 |
| postgres | distractors | 89.61 | 79.36 | 80.53 |
| postgres | broad | 113.62 | 109.55 | 110.12 |

With `zinnia zephyr recover photos missing`, two rare words point to irrelevant
notes. Both shortcuts discard the note containing “recover photos” on both databases.
The vector leg remains independent and might rescue a document in hybrid mode.

## Reproduce

Use the experiment branch with the development environment activated and Docker
running. Synthetic tests need no LoCoMo data. The full run also needs FastEmbed
models, the generated LoCoMo dataset and the pinned Git history.

```bash
source .venv/bin/activate
bash test-int/semantic/run_needle.sh --synthetic
(cd benchmarks && uv run bm-bench datasets fetch --dataset locomo && uv run bm-bench convert locomo)
bash test-int/semantic/run_needle.sh
```

Each run prints a fresh log directory under `.benchmarks/`. For a full run,
`python test-int/semantic/needle_report.py LOG_DIRECTORY` regenerates paired
metrics. Set `BM_NEEDLE_N` and `BM_NEEDLE_R` to vary the sample and reranked prefix.
The default input is `benchmarks/benchmarks/generated/locomo`, overridden by
`BM_NEEDLE_DATA` (absolute path). The queries file used here has SHA-256
`234ddf482c12adff06e93ad2ca6902f915f0b09cca46f729766f641ca2763de3`.

## Next decision

Only pursue an index where production traces show expensive selective wildcard
searches. Measure storage and write overhead, test a realistic distribution of paths,
and check mixed project filters, Unicode, pagination, inserts, renames and deletes.
The SQLite snapshot has no maintenance path. Missing postings can lose results,
so a production design must also search unindexed rows or bypass an incomplete index.
Keep the ranking bug open separately and retain the existing reranker options.
