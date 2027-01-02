# How many passages should filtered search examine?

Keep the current scan budget while testing ways to cut round trips. A full
page can still omit an exact neighbor. A retry triggered by a short page
cannot detect those misses.

## Corpus and method

On development Neon we grouped 100,000 public MIRACL passages by language
and Wikipedia article ID. The 5,764 articles have up to 616 passages each.
767 have at least 40. These are groups of passages present in the sample.
The corpus can omit parts of an article.

Session-local tables supply one search row per article and remap its chunk
keys. Embeddings, source hashes and the public HNSW graph stay in place.
The article row uses a representative passage for display. This tests
vector retrieval and article identity, with no claims about snippet quality,
lexical fusion or end-to-end application latency.

A single client requested 21 articles, using a broad date filter, zero
minimum similarity and no cross-encoder. Four questions per language cover
English, Japanese, Korean, Russian and Chinese. Each query runs at three
candidate caps and once with exact ranking. Order rotates by question.
The warmup includes EXPLAIN and is excluded. We report nearest-rank p95
and median repository latency in ms including network and hydration.
The first pass encountered slower reads. Treat the observed tail as
cache-sensitive. The small sample cannot establish a production p95.

## Judged questions

| Chunk cap | Median vector SQL | Median total | p95 total | Exact IDs shared | Labeled article hits |
|---|---:|---:|---:|---:|---:|
| 2,100 | 149 | 821 | 1,670 | 420/420 | 19 |
| 500 | 68 | 726 | 834 | 416/420 | 19 |
| 200 | 59 | 751 | 889 | 402/420 | 18 |
| Exact | 487 | 1,028 | 1,169 | 420/420 | 19 |

Hits count distinct positively judged articles returned per question,
summed across queries. Overlap counts IDs in the exact top 21 irrespective
of order. Neither metric proves answer quality. The smaller windows also
change the reader's HNSW search effort. This comparison measures the two
effects together.

## Long article lookups

We also used the first 300 characters of the earliest sampled passage
from each of the four longest articles per language. All 20 source articles
were present at every width. The wider scan again matched 420/420 exact
IDs at 761 ms median. A 500-chunk cap shared 419 at 749 ms and 200 shared
418 at 740 ms. Exact took 1,009 ms. These known-source lookups are easier
than natural questions and have separate results.

## Should we retry a short page?

All 120 approximate searches across the two suites returned 21 articles.
The bounded retry therefore never fired. Even at 200 candidates a full page
concealed missing results. Keep retry behavior out of the product.

For comparison, in the [previous clustered synthetic fixture](https://github.com/basicmachines-co/basic-memory/blob/ab3c3bae8/docs/filtered-search-benchmark.md),
13 of 20 reads underfilled. Replaying the recorded pairs and replacing
short pages with their exact results would raise overlap from 126 to 387
of 420. Adding the recorded exact duration on those requests gives an
estimated median of 1,398 ms against 700 ms for approximate alone and
772 ms for always exact. This is a replay estimate. Full pages still
missed 33 IDs.

## Combine transaction-local settings

A separate paired run on the same 20 questions kept the full window and
combined the three set_config calls into one SELECT. The order of the two
variants alternated. Ordered hydrated results matched on every pair.
Median total fell from 773 to 677 ms and p95 from 834 to 727 ms. The
combined variant won 19 of 20 pairs with a median paired saving of 103 ms.
This saves two network round trips. A colocated service may see far less
benefit. It does not establish lower database compute cost.

## Reproduce

The [MIRACL corpus](https://huggingface.co/datasets/miracl/miracl-corpus)
and [development labels](https://huggingface.co/datasets/miracl/miracl)
are sampled from the first shard per language. This is a retrieval
diagnostic on a subset. It does not reproduce the official evaluation.
The pinned downloader verifies all source files including the static model.

Use a fresh disposable PostgreSQL database named search_bench with TLS,
pgvector and the bench_owner role. Supply its direct URL in BM_BENCH_URL.
Use the project environment with semantic dependencies and PyArrow.
The loader creates persistent benchmark tables and commits in batches.
Skip the initial load when repeating the experiments on a settled snapshot.

```bash
set -eu
export BM_MIRACL="$PWD/.benchmarks/miracl"
export PYTHONPATH="$PWD/test-int"
export BASIC_MEMORY_CONFIG_DIR="$BM_MIRACL/config"
export BASIC_MEMORY_HOME="$BM_MIRACL/default"
export BASIC_MEMORY_FORCE_LOCAL=true LOGFIRE_SEND_TO_LOGFIRE=false
bash test-int/semantic/miracl_download.sh "$BM_MIRACL"
for lang in en ja ko ru zh; do
  .venv/bin/python -m semantic.miracl_passages "$BM_MIRACL" "$lang"
done
.venv/bin/python -m semantic.miracl_load
```

Run each command in a separate process. The harness instruments SQLAlchemy
and changes scan caps within that process. Temporary tables disappear on
disconnect. The optional synthetic runner in semantic.filtered_probe
creates and removes a separate schema.

```bash
.venv/bin/python -m semantic.article_probe
.venv/bin/python - <<'PY'
import asyncio
import os
from pathlib import Path
from semantic.article_probe import benchmark

asyncio.run(benchmark(Path(os.environ["BM_MIRACL"]), long=True))
PY
.venv/bin/python -m semantic.setting_probe
```

Exclude iteration -1. TIME gives iteration, query ID, cap (0 means exact)
and timings. QUALITY gives iteration, query ID, cap, length, exact overlap,
labeled hits, overlap after retry and rounded total ms including retries.
PAIR gives iteration, query ID, combined flag and timings.
