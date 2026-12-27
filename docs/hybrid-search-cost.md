# Multilingual hybrid search cost experiment

The first [selective retrieval benchmark](needle-first-retrieval.md) showed the risk
of dropping terms from a query. Here we keep the same candidate pool, embeddings,
fusion, ranking and page size. We change what the database reads for each candidate
and how SQLite finds rows it has already selected.

[Benchmark](../test-int/semantic/test_search_cost.py) · [Per-case measurements](search-cost-results.csv)

## Decision

Prioritize the SQLite row lookup for a production feasibility test. SQLite FTS5
indexes its own rowid, while the application ID is an unindexed column. A search
can find its candidates quickly and still scan the virtual table to fetch those
IDs. The benchmark builds a sorted table of (project ID, application ID, rowid)
and uses it for vector candidate hydration and preview retrieval. It retains the
original filters. EXPLAIN QUERY PLAN showed a primary key lookup followed by an
FTS5 rowid constraint where the original query had no such constraint.

The second change defers the metadata and length calculation for both candidate
sets to the existing snippet query. The original reader already deferred bodies.
Other fields including title, path and dates are unchanged. The new projection
cuts the size of results with large metadata. It leaves the number of rows and
SELECT calls unchanged. PostgreSQL buffer observations provide a separate check
on database work.

## Scale

Median hybrid latency in milliseconds at 100,000 lexical rows.

| SQLite | Current | Deferred | Lookup | Both | CPU ms, current → both |
| --- | ---: | ---: | ---: | ---: | ---: |
| English | 62.0 | 63.1 | 10.5 | 10.4 | 64.0 → 12.4 |
| Russian | 66.1 | 65.9 | 13.5 | 12.8 | 69.7 → 15.6 |
| Traditional Chinese | 89.5 | 90.0 | 11.5 | 11.2 | 91.7 → 12.9 |
| Japanese | 35.9 | 36.1 | 9.9 | 9.9 | 38.4 → 11.9 |
| Russian p2 | 94.3 | 93.8 | 17.5 | 14.4 | 97.2 → 17.7 |

| PostgreSQL | Current | Deferred | Est. KiB, current → deferred | Shared buffers, current → deferred |
| --- | ---: | ---: | ---: | ---: |
| English | 86.3 | 87.0 | 82.3 → 28.5 | 1822 → 1822 |
| Russian | 89.6 | 86.4 | 568.9 → 71.0 | 1858 → 1858 |
| Traditional Chinese | 104.9 | 105.0 | 450.9 → 64.8 | 4278 → 4278 |
| Japanese | 78.8 | 77.2 | 70.7 → 63.3 | 4482 → 4482 |
| Russian p2 | 111.0 | 116.5 | 989.8 → 106.5 | 1884 → 1884 |

The SQLite lookup is an immutable snapshot rebuilt at each size. Its 100k build
took 38.2 ms. A live implementation would have to track inserts, deletes,
replacements and rebuilds, including ID collisions across types and projects.
A missing mapping could drop a result. Measure storage, write amplification,
reindex time and failure recovery before shipping. No persistent schema changes
or search defaults are part of this experiment.

### Interpretation

- We used an Apple M1 Pro, Python 3.14, SQLite 3.53.1 and PostgreSQL 16 in Docker
  with the repository's NullPool fixture. Connection setup is included. Compare
  variants within a backend.
- The 1,000-row fixture combines 19 labeled documents and 981 synthetic rows
  in four groups. Russian and Traditional Chinese rows have 4 KiB of repeated
  ASCII metadata to isolate transfer cost. Japanese rows have long bodies.
  English rows have compact metadata. The vector leg can also find other groups.
  Differences between fixtures do not measure language effects.
- The 10k and 100k fixtures add unrelated lexical rows. We held the embedding
  population at 115 documents and exercised the same queries at each scale.
  These measurements do not predict the cost of ranking 100k vectors.
- Each policy gets a separate accounting pass and warm cache, followed by
  rotating timed calls. First-page stress cases have 12 calls per variant.
  The second Russian page and labeled queries have three. With these small
  samples p95 is the maximum and should be treated as exploratory.
- Payload is the sum of UTF-8 lengths of non-null decoded values converted to
  strings in observed session SELECT and WITH results. It excludes protocol
  overhead and request bytes. This is a proxy for data movement, not a bill.
  CPU is process time including local SQLite and embedding inference, excluding
  the PostgreSQL server. PostgreSQL buffer counts sum shared hits and reads
  on untimed EXPLAIN ANALYZE replays of candidate and preview queries only.
- The suite runs one request at a time. A test-only SQL hook changes projections
  and rejoins metadata by type and ID after retrieval on a single project.
  Its Python overhead is included. The test covers normal hybrid calls with
  the model's built-in behavior. Explicit model rerankers, API serialization,
  concurrent throughput and production traffic remain untested.

## Multilingual quality

The suite uses multilingual MiniLM-L12-v2, a 0.55 similarity threshold and a
ten-result page. It runs the existing multilingual corpus plus Traditional
Chinese and Hindi cases. It also covers Simplified Chinese, Japanese, Korean,
Thai, Russian, Arabic, Spanish, English, mixed scripts, cross-language queries,
long notes and negative queries. Each measured response must equal the baseline
as a list of complete rows, including scores, order, snippet, matched chunk,
length and metadata. This also checks page two of the Russian stress fixture.

Both databases returned the expected note first on 13 of 21 positive questions
and in the top ten on 18. All four negative queries returned no results.
The same three positive prompts returned no results across variants, including
the baseline. They were the Japanese watcher question, the mixed Japanese and
English rollback prompt, and the English question about a Spanish sourdough
note. Treat these as separate relevance cases. The small corpus checks for
regressions and cannot establish language-wide accuracy.

## Reproduce

Activate the development environment and start Docker. The first run may
download the multilingual MiniLM model. Run from the repository root.

```bash
set -e
source .venv/bin/activate
export BASIC_MEMORY_ENV=test BM_COST=1 LOGURU_LEVEL=WARNING
logs=$(mktemp -d)
for db in postgres sqlite; do
  BM_NEEDLE_DB=$db pytest --timeout=900 --no-cov -qs \
    test-int/semantic/test_search_cost.py > "$logs/$db" 2>&1
done
python test-int/semantic/search_cost_report.py "$logs/sqlite" "$logs/postgres" > "$logs/results.csv"
```

Set `BM_COST_MAX` to 1000 or 10000 for a shorter run. `BM_COST_TRIALS` controls
first-page stress trials and `BM_COST_REPS` controls multilingual trials.
In the CSV, blank scale means the labeled corpus. Rank zero means no labeled
match. Negative prompts use the hit count. Fanout cases 0 through 3 correspond
to English, Russian, Traditional Chinese and Japanese respectively. The lookup
variant uses the original projection and the combined variant is labeled both.
