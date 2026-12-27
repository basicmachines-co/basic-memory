# Filtered PostgreSQL search at the 50,000-chunk cutoff

[Core task 23485](https://board.basicmemory.com/c/boards/core?thread=23485)
reports 13.7–28.7 s for some production vector statements. We reproduced a
planner problem on development Neon. The production plan is still unknown.
These results support testing two SQL changes independently of any new
ranking policy. They do not justify closing the task or changing the cutoff.

## What changed

* When a filtered HNSW scan needs row membership, look up the candidate by
  project, source type and row ID. A correlated EXISTS with OFFSET 0 keeps
  PostgreSQL from pulling the filter into a repeated join. Both forms use
  the same compiled filters and binds. The capped count still uses IN.
* When pgvector needs only one chunk per result, the winner of the existing
  window function already carries the result. Return it directly, preserving
  the ordering, limit and count. Multiple excerpts still use the join.

There are no changes to tenant settings, embedding models, index definitions,
candidate budgets, similarity cutoffs, fusion weights or reranking.

## Development results

PostgreSQL 17 with pgvector 0.8.7, one client, warmed local BGE small model,
20 distinct searches per mode and size. Each request asks for 21 results and
excludes generated wiki notes. Medians in ms include network time. The
admission and vector columns measure SQL calls from the client. Total covers
repository retrieval, including embedding and hydration. The last column is
the nearest-rank p95. Earlier and final sweeps ran separately, so small
differences can reflect cache state and network variance.

| Eligible chunks | Mode | Version | Admission | Vector SQL | Total | p95 |
| ---: | --- | --- | ---: | ---: | ---: | ---: |
| 230 | Vector | Original | 102 | 62 | 593 | 684 |
| 230 | Vector | Revised | 102 | 55 | 572 | 642 |
| 230 | Hybrid | Original | 99 | 105 | 650 | 700 |
| 230 | Hybrid | Revised | 100 | 57 | 535 | 651 |
| 50,000 | Vector | Original | 108 | 1,077 | 1,645 | 1,898 |
| 50,000 | Vector | Revised | 107 | 252 | 830 | 947 |
| 50,000 | Hybrid | Original | 106 | 1,085 | 1,641 | 2,260 |
| 50,000 | Hybrid | Revised | 109 | 305 | 843 | 1,062 |
| 52,000 | Vector | Original | 109 | 64 | 733 | 1,066 |
| 52,000 | Vector | Revised | 111 | 54 | 717 | 851 |
| 52,000 | Hybrid | Original | 108 | 63 | 906 | 1,238 |
| 52,000 | Hybrid | Revised | 107 | 59 | 842 | 1,060 |
| 52,000 | Vector | Revised + Jina tiny | 103 | 59 | 722 | 1,064 |
| 52,000 | Hybrid | Revised + Jina tiny | 103 | 53 | 1,120 | 1,261 |

### Why the 52,000 median is misleading

The large project has 1,300 synthetic notes with 40 closely clustered
vectors each. The control has 230 notes with one vector each. Marking 50
large-project notes as generated leaves exactly 50,000 eligible chunks.

At 52,000 both HNSW versions underfilled 13 of 20 vector requests. A separate
paired comparison of the original and keyed lookup returned identical rows
for all 40 vector and hybrid requests. For the seven full vector pages,
median vector SQL fell from 289 to 96 ms and total from 1,002 to 843 ms.
Across all 20 vector requests in that paired comparison, median total went
from 733 to 773 ms. Treat the overall HNSW median as inconclusive.

Forcing exact search for diagnosis filled all 20 pages. HNSW shared only
126 of 420 top-21 slots with exact search, counting missing results as
misses. Median total was 700 ms for HNSW and 772 ms for exact in that
comparison. The cross-encoder still had 13 short vector pages. Hybrid filled
every page, which alone says nothing about its relevance. These synthetic
near-duplicates stress graph traversal. They are not an estimate of customer
recall.

### Server work

EXPLAIN (ANALYZE, BUFFERS) for a full window on the large project showed
2,100 sequential scans of search_index and 1,519,484 rejected join pairs.
The original vector statement took 377 ms and touched 136,167 shared blocks
(hits plus reads). A keyed prototype took 29 ms. The repository version
took 39 ms and touched 21,470 blocks with 2,100 indexed lookups. Cache
conditions varied. The capped admission query stopped at 50,001, taking
16–35 ms in representative plans. No JIT time appeared. Disabling JIT
left the repeated scans intact (355 ms). A hashed membership experiment
took 26 ms but would depend on the admitted set fitting the memory budget.

At 50,000 the old exact plan rejected 262,290 pairs in the join back to
ranked chunks and wrote 760 temporary blocks (1,147 ms). Returning the
winner directly removed that join and wrote 357 temporary blocks (326 ms).
The exact scan still touched about 171,000 shared blocks. Block accesses
measure database work and can include repeated hits on the same page.
They cannot be converted directly into Neon charges.

## Public multilingual check

On the [100,000-passage MIRACL corpus](hosted-search-benchmark.md) each
passage has one vector. A date filter admits every passage. We set minimum
similarity to zero for this retrieval diagnostic. We alternated the order
of the original, revised and exhaustive plans for two questions each in
English, Japanese, Korean, Russian and Chinese. These are repeated queries
after a discovery pass. The first revised query in that earlier pass took
9.19 s including 6.77 s in vector SQL. Cache state was uncontrolled.

| Plan | Median admission ms | Median vector SQL ms | Median total ms |
| --- | ---: | ---: | ---: |
| Original | 232 | 182 | 1,002 |
| Revised | 229 | 157 | 938 |
| Exhaustive reference | 364 | 865 | 1,657 |

Original and revised returned identical ordered IDs. All 210 revised IDs
were also in the corresponding exact top 21. All three paths found ten
labeled positives in total. Agreement with exact vector search measures
retrieval fidelity, not whether the embedding model answered the question.
Ten questions are insufficient for a per-language quality conclusion.

Keep the existing 50,000 threshold for now. More SQL tuning on the warm
100,000-passage sample has limited upside. The vector statement accounts
for about one sixth of the revised median total. The next decision needs
a corpus of naturally long notes with many distinct chunks per note and
a production plan for a slow request. Compare a bounded exact retry for
short pages against its additional latency and read cost before adopting
it. A short page alone does not establish that eligible results are missing.

## Reproduce

Use the development database and local model setup in the hosted benchmark
above. Set BM_BENCH_URL to the direct TLS connection for bench_owner on
search_bench and BM_MIRACL to the local corpus directory. Start each
command in its own process. The probe instruments SQLAlchemy globally
and runs sequentially.

```sh
PYTHONPATH=test-int uv run python -m semantic.filtered_probe
PYTHONPATH=test-int uv run python - <<'PY'
import asyncio
import os
from pathlib import Path
from semantic.filtered_probe import multilingual

asyncio.run(multilingual(Path(os.environ["BM_MIRACL"])))
PY
```

The synthetic probe creates filtered_23485 using the public table definitions.
It refuses an existing schema and drops its own six tables and schema on
exit. A forced process termination can leave the schema behind. The probe
compares both plans in alternating order and checks row equality. Exclude
iteration -1 from timing summaries because it includes EXPLAIN. The initial
20-query sweeps used separate passes for several variants. A shorter paired
run verified the combined runner against the same fixture before cleanup.
