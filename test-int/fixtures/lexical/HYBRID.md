# Multilingual hybrid ranking replay

This opt-in experiment runs real FastEmbed multilingual MiniLM and the production
hybrid search service. It leaves the database query, model, and shipped ranking
unchanged. It compares the first ten entity results in their original order with
three local reorderings of those same rows.

## Run locally

The two included suites use the repository's multilingual control corpus and
the [36 lesson excerpts](README.md). The optional full and passage suites share 12 complete
lessons. For that suite point `BM_LESSON_DIR` at the
[translations directory at the pinned revision](https://github.com/microsoft/generative-ai-for-beginners/tree/0402ad36af1378cd1d226750e69ae3e5d27d4a36/translations).
The required files are the README files under lessons 01, 02 and 04 for ja,
zh-CN, zh-TW and my. The [original prompts](full_queries.json) and [new questions](passage_queries.json)
follow that order. The latter ask about subtopics in the lesson bodies.
Both suites score the retrieved note. Neither verifies that its returned
passage contains an answer.

```sh
export BM_HYBRID_BENCHMARK=1
# Optional, for the full suite
export BM_LESSON_DIR=/path/to/generative-ai-for-beginners/translations
BASIC_MEMORY_MULTILINGUAL_BACKEND=sqlite just fast-test -s test-int/semantic/test_hybrid_phrase_benchmark.py
BASIC_MEMORY_MULTILINGUAL_BACKEND=postgres just fast-test -s test-int/semantic/test_hybrid_phrase_benchmark.py
```

PostgreSQL needs Docker. FastEmbed can download the model on first use.
Each HYBRID line contains one JSON object. The ranks follow the positive queries
in fixture order. Zero means the expected result was absent from the first ten.
The control's two passage checks also require the right first excerpt.

## What changes the order

For a query with at least three distinct script bigrams, add up to 0.20 to
the original hybrid score, proportional to the fraction of those pairs found
in the title alone or in the union of title and returned matched text. Ties
retain the original order. The experiment uses no target labels for ranking.
It repeats retrieval at zero, the configured model floor and 0.55.

The score weight was explored on these examples. Do not infer that 0.20 is
optimal on other projects. In particular, the control has many English queries
that cannot trigger the script bigram adjustment. Choosing a translation and choosing the
right lesson are different judgments. The two Chinese lesson 04 prompts
are identical, so only one translation can rank first for both requests.

The third replay (`best`) uses the same weight and minimum count with
case-folded, NFC-normalized character trigrams within whitespace-delimited
tokens across all scripts. It takes the highest overlap from the title or
any one returned passage. This changes both the units and how evidence is
combined, so the comparison cannot isolate the effect of either change.

## Local results

Python 3.14, FastEmbed 0.9.1, MiniLM at 0.40. Cells show how many prompts
ranked the target first and how many placed it in the first five. The two
databases agreed on the original excerpts and full lessons.

| Suite | Hybrid | Title | Title and matched text | Best field |
| --- | ---: | ---: | ---: | ---: |
| 36 excerpts | 26 / 32 | 32 / 34 | 35 / 35 | 35 / 35 |
| 12 full lessons | 5 / 9 | 6 / 10 | 6 / 11 | 7 / 9 |
| 12 subtopics, SQLite | 6 / 10 | 7 / 10 | 8 / 12 | 8 / 12 |
| 12 subtopics, PostgreSQL | 5 / 10 | 6 / 10 | 7 / 12 | 7 / 12 |
| 19 controls, SQLite | 13 / 17 | 13 / 17 | 13 / 17 | 14 / 17 |
| 19 controls, PostgreSQL | 14 / 17 | 14 / 17 | 14 / 17 | 14 / 17 |

The `topic_first` count accepts any translation of the target lesson. It stays
at 36/36 excerpts and 8/12 full lessons across all rankings at 0.40.
On subtopic questions it rises from 11/12 to 12/12 on SQLite and from
10/12 to 11/12 on PostgreSQL for all three adjustments.
For controls, `topic_first` uses the original relevance and passage checks.

No previous first-place hit was displaced at this weight and floor. No
variant changes which prompts return hits. All four unrelated prompts in each
of the control and full suites stayed empty. Eleven of twelve pricing questions
returned something even though the excerpts do not discuss prices. Those
are topically similar results, so a caller needs to check for supporting text.

Removing the floor gave all four unrelated full-suite queries results without
improving first-place or top-five counts. Raising it to 0.55 cut top-five
control hits from 17 to 15. All four model-selection prompts still favored
the introductory lesson in the baseline. Inspect the passages and judgments
before tuning further.

The title is available before pagination. Matched text is fetched later.
Applying passage-based adjustments to each page independently would make ordering
depend on page size. A production trial would need a fixed candidate window,
measurements of extra reads and latency, and checks for cross-language regressions.
