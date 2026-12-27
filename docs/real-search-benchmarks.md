# Search cost on indexed projects

This follow-up to the [synthetic experiment](hybrid-search-cost.md) measures the
existing hybrid reader on real Markdown, then checks the SQLite lookup through
the public MCP interface. The changes live in the benchmark process. No production
schema or default changes are required.

## LoCoMo through bm-bench

Both retrieval runs used the local checkout at `5249d38f0`, the same 272 notes,
1,986 queries, BGE small en v1.5, and ten hits via warm MCP stdio. The second
run used [a test launcher](../test-int/semantic/run_lookup_suite.sh) to build
the rowid lookup after ingestion and enable it only for the MCP reader. The
harness still issues the original queries and scores the same fields. Both
artifact directories passed validation. No answer generation or model judging
was performed.

| Run | Recall@5 | Recall@10 | MRR | Mean ms | p95 ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| Current | 0.8019 | 0.8809 | 0.7195 | 49.5 | 67.3 |
| With rowid lookup | 0.8019 | 0.8809 | 0.7195 | 68.5 | 100.8 |

All 1,986 query IDs matched in order. The two independent ingests assigned
different internal numeric IDs. Ranked document IDs, scores, paths, metadata,
hit text and retrieved context matched. The runs overlapped different levels of
background indexing, so their wall times alone cannot isolate a lookup effect.

[Paired replay](../benchmarks/scripts/paired_lookup.py) ran 200 queries selected
with seed 2429, using two copies of the same settled database, one warmup per
server and alternating first position. All hits matched including internal IDs.
Median latency was 58.9 → 58.5 ms and p95 was 79.9 → 84.6 ms. Median paired
difference was −0.98 ms. A second replay after indexing stopped also matched all 200
queries, with median 45.0 → 44.4 ms, p95 62.2 → 58.7 ms and median paired
difference −0.24 ms. The small median gains and inconsistent tail effects
give little reason to enable the lookup at 272 documents.

## Real multilingual text

The [corpus builder](../test-int/semantic/world_books.py) verifies the SHA-256
of each Gutenberg download, strips the distribution headers and footers, and
splits the body at up to 800 characters, preferring line and word boundaries.
The local project has 1,346 passage notes.

| Text | Language | Notes |
| --- | --- | ---: |
| [紅樓夢](https://www.gutenberg.org/ebooks/24264) | Chinese | 1,155 |
| [友情](https://www.gutenberg.org/ebooks/33307) | Japanese | 94 |
| [Московия в представлении иностранцев XVI-XVII в.](https://www.gutenberg.org/ebooks/30774) | Russian | 60 |
| [Женское международное движение](https://www.gutenberg.org/ebooks/37196) | Russian | 37 |

### Relevance

[The 12 evidence queries](../test-int/semantic/world_queries.json) target six
hand-selected passages in their original language and in English. Each has one
known supporting note. Other relevant passages may exist, and these are diagnostic
cases in a Chinese-heavy collection. The multilingual MiniLM-L12-v2 bm-local run
found both Russian targets and one Japanese target, neither Chinese target and
none of the six English targets. Recall@10 was 0.25 and MRR was 0.1875.
The baseline repository replay reproduced all 12 ranks.

[The chunk experiment](../test-int/semantic/test_book_passages.py) kept the
notes and lexical index fixed and rebuilt the vectors in a disposable copy.
Reducing the limit from 900 to 320 characters and overlap from 120 to 48
improved same-language hits from 3/6 to 5/6. Vector count grew 3.03×.
The smaller chunks took 314 seconds to build under concurrent load.

| Chunk limit | Vectors | Chinese ranks | Japanese ranks | Russian ranks | English hits | Overall Recall@10 | MRR@10 |
| --- | ---: | --- | --- | --- | ---: | ---: | ---: |
| 900 | 1,346 | miss, miss | miss, 4 | 1, 1 | 0/6 | 0.2500 | 0.1875 |
| 320 | 4,082 | miss, 8 | 3, 2 | 1, 1 | 0/6 | 0.4167 | 0.2465 |

A miss means the supporting note was outside the first ten results or absent.
The next experiment should try shorter chunks only for dense Chinese and
Japanese passages and compare hit rate, indexing time, storage and latency
under load. Trace cross-language targets through candidate selection before
testing any change to reranking.

### Service cost

The [snapshot benchmark](../test-int/semantic/test_real_search_cost.py) uses
19 book queries and three second pages. It compares complete repository rows
including scores and text. We also tested two privately held projects without
publishing the source material, queries or individual results. Private workload
terms come from document-frequency bands and pairs of frequent words. These
are cost probes with no relevance judgments.

The SQLite lookup reduced median latency and improved throughput across all
three snapshots. Deferring fields on top of the lookup had mixed latency effects.
Projects A and B shared a SQLite database. The multilingual project ran alone.

| Project | Notes | Search rows | Vectors | Cases | Current ms | Lookup ms | Lookup + defer ms |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| A | 210 | 3,681 | 4,311 | 20 | 33.31 | 21.68 | 22.45 |
| B | 406 | 7,748 | 12,753 | 20 | 38.90 | 31.42 | 31.60 |
| Books | 1,346 | 1,346 | 1,346 | 22 | 23.35 | 19.00 | 18.21 |

| SQLite, four readers | Current req/s | Lookup req/s | Current p95 ms | Lookup p95 ms |
| --- | ---: | ---: | ---: | ---: |
| A | 33.26 | 42.02 | 199.04 | 133.91 |
| B | 24.93 | 31.33 | 212.92 | 170.76 |
| Books | 43.73 | 55.14 | 107.02 | 97.94 |

| PostgreSQL | Current ms | Deferred ms | Estimated byte reduction | Current buffers | Deferred buffers |
| --- | ---: | ---: | ---: | ---: | ---: |
| A | 126.40 | 123.93 | 3.2% | 100,236 | 96,173 |
| B | 145.78 | 143.67 | 2.6% | 180,750 | 173,189 |
| Books | 117.67 | 117.13 | 4.0% | 259,000 | 250,769 |

All 62 cases returned hits on each backend. Within each backend every variant
preserved the complete ordered rows. All PostgreSQL replays reused cached embeddings.
On B the PostgreSQL upsert combined two pairs of relation rows with the same
type and permalink, yielding 7,746 search rows and 12,751 vectors. The largest
note alone had 2,800 chunks. Indexing the private projects also logged warnings
about oversized relation targets that the parser ignored. We make no claim
of identical search results between backends. The smaller PostgreSQL payloads
varied by language on Books, from 0.7% for Russian to 6.1% for Chinese.
The Japanese median rose from 116.25 to 118.33 ms over seven cases.

Each timing is the median of per-case medians. Modes rotate over three trials
after an untimed accounting pass. The four-reader test uses 20 batches of four
requests per mode after warmup, alternating order and checking against serial
results. Some experiments ran during other indexing work on an Apple M1 Pro.
These exploratory measurements do not establish production capacity.

PostgreSQL 16 runs in a disposable pgvector container with the benchmark
fixture's NullPool. We replay the search rows and use the original embeddings
for byte-identical chunk text and the same model, embedding any misses locally.
The PostgreSQL variant only defers metadata and snippet length to the existing
preview query. Estimated bytes count the UTF-8 lengths of decoded values in
observed session queries. Buffer counts cover only candidate and preview SQL,
from separate EXPLAIN ANALYZE replays. Neither measure represents a cloud bill.

### Scope

The rowid lookup is only valid on an immutable snapshot. Its construction,
storage and update costs are outside request timings. No index maintenance,
concurrent writes or stale-index fallback has been implemented. Any production
trial must cover changes to rowids on replacement, deletion, recovery and reindex.
Keep default behavior until there is a repeatable benefit under the target load.

## Reproduce

From the checkout root with both development environments installed, work in
a new directory and keep the default project and configuration isolated.

```bash
set -eu
root="$PWD"
work="$(mktemp -d)"
source .venv/bin/activate
export BASIC_MEMORY_CONFIG_DIR="$work/config" BASIC_MEMORY_HOME="$work/default"
export BASIC_MEMORY_FORCE_LOCAL=true
export BASIC_MEMORY_SEMANTIC_EMBEDDING_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
export BASIC_MEMORY_SEMANTIC_EMBEDDING_THREADS=2
export BASIC_MEMORY_SEMANTIC_EMBEDDING_BATCH_SIZE=8
export BASIC_MEMORY_SEMANTIC_EMBEDDING_SYNC_BATCH_SIZE=64
python test-int/semantic/world_books.py "$work"
bm project add world-books "$work/world-books" --local
export BM_REAL_DB="$work/config/memory.db" BM_REAL_PROJECT=world-books
export BM_BOOK_DB="$BM_REAL_DB"
pytest -qs --timeout=1000 --no-cov test-int/semantic/test_book_passages.py \
  test-int/semantic/test_real_search_cost.py
# With Docker available
BM_REAL_PG=1 pytest -qs --timeout=900 --no-cov \
  test-int/semantic/test_real_search_cost.py::test_postgres_snapshot
q="$root/test-int/semantic/world_queries.json"
(cd benchmarks && .venv/bin/bm-bench run retrieval --providers bm-local \
  --strict-providers --dataset-id world-books --dataset-path "$q" \
  --queries-path "$q" --corpus-dir "$work/world-books" \
  --bm-local-path "$root" --bm-source local-world-books --output-root "$work/runs")
```

To reproduce LoCoMo use a fresh shell with the default embedding model and the
[benchmark dataset](../benchmarks/README.md) converted. The paired script
requires the **baseline** home created by the first run. Select the home whose
config contains the matching project. The scripts leave generated data untracked.

```bash
root="$PWD"
(cd benchmarks && .venv/bin/bm-bench run retrieval --providers bm-local \
  --strict-providers --bm-local-path "$root" --dataset-id locomo \
  --dataset-path benchmarks/datasets/locomo/locomo10.json \
  --corpus-dir benchmarks/generated/locomo/docs \
  --queries-path benchmarks/generated/locomo/queries.json --run-id locomo-control)
bash test-int/semantic/run_lookup_suite.sh --run-id locomo-lookup
cd benchmarks
.venv/bin/bm-bench validate-artifacts --run-dir benchmarks/runs/locomo-lookup
home=$(dirname "$(grep -l 'bm-bench-locomo-control' benchmarks/.bm-homes/*/config.json | head -1)")
.venv/bin/python scripts/paired_lookup.py "$home" bm-bench-locomo-control
```
