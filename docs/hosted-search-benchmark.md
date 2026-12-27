# Hosted hybrid search with 100,000 multilingual passages

This extends the [real project experiment](real-search-benchmarks.md). The changes
are confined to an opt-in benchmark. The hosted database contains public material
only. No private project rows, queries or vectors were copied to Neon.

## Results

Keep the current defaults. Prioritize a controlled trial of index selection
with the existing 1,000-chunk window. Under eight readers it cut median
latency 28%, p95 15%, and measured database execution time per search 28%.
The narrower projection saved bytes independently. These changes have not
been tested in combination. The faster 200-chunk plan lost a labeled hit
in a broader search. A blanket reduction in the window would be premature.

| Variant | Median ms | p95 ms | Requests/s | Server ms/request | Estimated KiB/request | Exact top-100 overlap |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Current | 2,631 | 4,266 | 2.11 | 2,817 | 15.56 | 100% |
| Metadata | 2,612 | 4,252 | 2.20 | 2,760 | 13.81 | 100% |
| Narrow | 2,565 | 4,094 | 2.28 | 2,712 | 12.58 | 100% |
| HNSW 1,000 | 1,895 | 3,625 | 2.52 | 2,019 | 15.56 | 98.55% |
| HNSW 200 | 1,525 | 3,320 | 2.79 | 1,321 | 15.46 | 92.20% |

At 0.55 all five readers returned identical ordered rows in all 120 paired
comparisons per variant, including the accounting pass. The current reader
returned exactly the same top 100 vector IDs as the exhaustive comparison for
each of the 40 questions. HNSW 1,000 missed 58 of those 4,000 candidate slots
and HNSW 200 missed 312. Shared block reads per request fell from 42,787 to
33,539 and 27,079 respectively.

The narrow projection reduced estimated bytes by 19.1% with only a 2.5%
median latency improvement. At this workload that amounts to about 2.9 MiB
of decoded values saved per 1,000 searches. The reduction was uneven. It
saved 25% on Russian queries but almost nothing on Japanese or Chinese
queries, where the strict threshold often left few or no results.

### How the five variants differ

1. Current uses the branch's unmodified hybrid SQL.
2. Metadata fetches metadata and snippet length in the existing preview query.
3. Narrow also delays title, permalink and file path. SQL scoring and ordering
   expressions still see the original columns.
4. HNSW 1,000 keeps the original columns. It adds transaction-local
   `enable_sort=off` to the existing iterative-scan configuration statement.
   Both the chunk window and `ef_search` are 1,000.
5. HNSW 200 uses the same index preference with a window and `ef_search` of
   200. Each passage is a single chunk. Applying this setting to long notes
   with many chunks requires separate testing.

The unfiltered vector statement joins on both chunk ID and source hash.
EXPLAIN estimated a single joined row, then used parallel sequential scans and
a hash join over 100,000 rows. The alternate plan used the cosine HNSW index
and chunk primary key. One pre-warmup execution at 100K took 231 ms with the
scan and 290 ms with HNSW 1,000. The latter accessed 19,027 shared blocks
against 34,870. The first execution and concurrent results answer different
questions. This is a reason to measure cold and warm behavior independently.
Avoid changing planner settings globally. Even the transaction-local hint
can affect other sorts in the same statement.

[Aggregated measurements](miracl-100k.csv) include shared buffer hits and
reads per request. [Language breakdown](miracl-quality.csv) includes both
cutoff settings. Each language has only eight questions, so per-language
figures describe failures to investigate and cannot rank language support.

**How to read the measurements.** A local Apple M1 Pro client used a warm
SQLAlchemy connection pool against a direct Neon PostgreSQL 17 endpoint in
AWS us-east-2 with pgvector 0.8.7, autoscaling between 0.25 and 1 CU. The
repository calls include local query embedding, network round trips, result
decoding and fusion. They exclude ingestion, cold starts, MCP and reranking.
The client was remote from the database. These timings include that distance.

Each mode saw the same 40 development queries, eight per language. We warmed
each mode with eight requests. Five batches of eight concurrent requests rotated
which mode ran first. The accounting pass estimated bytes as the sum of the
UTF-8 lengths of non-null decoded values in SELECT and WITH results. Two
additional passes measured latency. Throughput is 80 divided by total timed
batch duration for each mode. Tail estimates have only 80 samples per mode.
Server time is the delta of total execution time from pg_stat_statements for
SELECT and WITH queries mentioning search tables, divided by requests. It
includes time waiting for reads and can overlap across requests. Shared reads
can be served by other caches. These measurements cannot establish billed CPU,
wire bytes, or dollar savings.

## Corpus and relevance

The [MIRACL authors](https://github.com/project-miracl/miracl) provide
Wikipedia passages, native-language questions and relevance judgments. We
used the [first compressed shard](https://huggingface.co/datasets/miracl/miracl-corpus)
and [development labels](https://huggingface.co/datasets/miracl/miracl) in
English, Japanese, Korean, Russian and Chinese. Each language contributed
20,000 distinct passage IDs, with body lengths between 20 and 900 characters.
Each was indexed as one entity and one vector. The loader builds the repository's
parent and child full-text tables, script n-grams and HNSW index. It bypasses
file ingestion and uses minimal metadata (language, source and document ID).
IDs and titles can describe similar text. There are no observations, relations,
multi-chunk documents, structured filters, concurrent writes or additional
projects in the benchmark tables.

We retained every labeled positive for eligible questions, included available
judged negatives and filled the rest in source order. This yielded 504 eligible
queries (23 English, 126 Japanese, 103 Korean, 154 Russian, 98 Chinese).
The sampled benchmark is deliberately balanced by language and is not an
official MIRACL evaluation. The 384-dimensional vectors use mean pooling over
the first 384 coordinates of the [multilingual static Matryoshka model](https://huggingface.co/sentence-transformers/static-similarity-mrl-multilingual-v1),
followed by unit normalization. This is a fast, benchmark-only encoder.
The timed hybrid run uses a 0.55 cosine similarity threshold. Relevance values depend on this
model, the threshold, and the small subset used. They cannot be compared
directly with earlier MiniLM results.

### What the similarity cutoff hid

An exhaustive local dot product against all 100,000 unit vectors placed a
labeled positive in the top ten for 24 questions. Only ten questions had any
positive scoring at least 0.55. We reran the accounting pass with the floor
set to zero. This second run was a relevance and payload diagnostic only.

| Current reader | Recall@10 | MRR@10 | nDCG@10 | Empty pages | Decoded bytes across 40 queries |
| --- | ---: | ---: | ---: | ---: | ---: |
| 0.55 | 40.83% | 0.3510 | 0.3377 | 11 | 637,326 |
| 0.00 | 56.25% | 0.4157 | 0.4291 | 0 | 1,400,515 |

Seven questions gained labeled recall and none lost it. Six of the eleven
empty pages were Japanese, four Chinese and one Russian. A zero floor fills
the page even with weak matches. This set contains answerable queries only
and cannot establish the false-positive rate for unanswerable questions.

At zero both projection variants still preserved complete ordered results.
The narrow variant reduced decoded bytes to 913,454 (34.8% lower). HNSW 1,000
changed the ordered IDs for one Japanese question with no loss of labeled
recall. HNSW 200 changed five lists and lost one of four supporting passages
for Chinese topic `zh-188983#0`. Mean Recall@10 fell to 55.63%. Approximate
candidate overlap varied between runs, so neither setting guarantees parity.

### Next experiment

Before scaling up, test the 1,000-chunk index preference with narrower reads,
the deployed encoder and threshold, and queries with no matching answer.
Include long multi-chunk notes, scoped filters and reranking. Compare against
an exact vector reference again. Measure billed compute in isolated windows
with a colocated client. The provider counters lagged this experiment and
covered mixed ingestion and query work, so they do not isolate a cost per
1,000 searches.

## Reproduce

Use a fresh disposable database called `search_bench` owned by `bench_owner`
with TLS, pgvector and pg_stat_statements enabled. Supply its direct URL via
`BM_BENCH_URL` in the environment. Never point the loader at an application
database. It creates a minimal project table and search storage. The loader
commits in batches. Use a fresh database for a new corpus.

With the checkout's development and semantic dependencies installed, plus
PyArrow, run the following from the repository root. The download script
checks pinned inputs against the [manifest](../test-int/semantic/miracl.sha256).

```bash
set -eu
export BM_MIRACL="$PWD/.benchmarks/miracl"
export PYTHONPATH="$PWD/test-int"
export BASIC_MEMORY_CONFIG_DIR="$BM_MIRACL/config"
export BASIC_MEMORY_HOME="$BM_MIRACL/default"
export BASIC_MEMORY_FORCE_LOCAL=true LOGFIRE_SEND_TO_LOGFIRE=false LOGURU_LEVEL=WARNING
bash test-int/semantic/miracl_download.sh "$BM_MIRACL"
for lang in en ja ko ru zh; do
  .venv/bin/python -m semantic.miracl_passages "$BM_MIRACL" "$lang"
done
.venv/bin/python -m semantic.miracl_load
.venv/bin/python -m semantic.miracl_run --topics 8 --width 8 --rounds 2 > "$BM_MIRACL/run.log"
.venv/bin/python -m semantic.miracl_summary "$BM_MIRACL/run.log"
.venv/bin/python -m semantic.miracl_run --topics 8 --width 8 --rounds 0 --threshold 0 \
  > "$BM_MIRACL/floor.log"
.venv/bin/python -m semantic.miracl_quality "$BM_MIRACL" \
  "$BM_MIRACL/run.log" "$BM_MIRACL/floor.log"
```

The search and reporting commands can be repeated against the settled database. The
[runner](../test-int/semantic/miracl_run.py) patches SQL only in its own
process. It compares complete ordered rows for both projection experiments,
and records candidate IDs and relevance separately for approximate scans.
