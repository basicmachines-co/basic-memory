# Multilingual lexical search benchmark

Run from the repository root. The second command needs Docker.

```sh
just fast-test -s test-int/test_multilingual_lexical.py
BASIC_MEMORY_TEST_POSTGRES=1 just fast-test -s test-int/test_multilingual_lexical.py
```

## Corpus

The 36 titles and excerpts in `lessons.json` come from Microsoft's
[Generative AI for Beginners](https://github.com/microsoft/generative-ai-for-beginners/tree/0402ad36af1378cd1d226750e69ae3e5d27d4a36/translations)
under the included [MIT license](LICENSE). For each locale the entries follow lessons
07 (chat), 08 (search) and 09 (images) in order. Each uses the README heading and
first line longer than 45 characters starting with a letter or digit, with HTML,
Markdown link targets and bold markers removed.

All locales share one project. Each excerpt has an exact title control and an authored
topic query targeting that lesson in that locale. Each locale also has a pricing query
whose answer is absent. A hit there means topical overlap without an answer.
The translations and prompts have no native-speaker validation. Query difficulty varies.
The separate #2395 test uses public queries with invented notes and an AI/IT distractor.

## Scoring

Index through SearchService and query the project API in FTS mode for entity rows.
For empty results only, try one OR search for up to 20 candidates using 6–32 distinct
script bigrams. Require ASCII words as substrings and rank by the fraction of distinct
query bigrams present in returned titles and content. This test-only experiment ignores
word order and can reward long or unrelated documents. No vectors or model calls are needed.

Hit@k counts prompts where the target appears in the first k results. MRR@5 averages
reciprocal rank with zero for misses. Wrong first counts nonempty lists led by another
lesson. The table shows identical scores on SQLite and PostgreSQL at ecc61d9fc.
All 36 exact titles ranked first on both.

| Minimum overlap | Hit@1 / 36 | Hit@5 / 36 | MRR@5 | Wrong first | Empty | Pricing hits / 12 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Current | 20 | 20 | .556 | 0 | 16 | 6 |
| 90% | 23 | 23 | .639 | 0 | 13 | 6 |
| 85% | 27 | 27 | .750 | 0 | 9 | 6 |
| 80% | 33 | 33 | .917 | 1 | 2 | 8 |
| 70% | 35 | 36 | .986 | 1 | 0 | 10 |

| Locale | Current first / 3 | 85% first / 3 | 80% first / 3 |
| --- | ---: | ---: | ---: |
| Japanese | 0 | 2 | 2 |
| Simplified Chinese | 0 | 0 | 2 |
| Traditional Chinese | 0 | 0 | 2 |
| Thai | 0 | 2 | 3 |
| Khmer | 0 | 2 | 3 |
| Burmese | 2 | 3 | 3 |
| Korean, English, Russian, Spanish, Arabic, French (each) | 3 | 3 | 3 |

The last six locales already returned pricing hits. At 80% Thai and Burmese join
them. At 80% and 70% the Japanese chat query ranks the search lesson first. The 85% row
is a regression reference selected on this fixture. Validate on held-out queries,
longer notes, near misses and larger indexes before considering a production threshold.

## Ordered phrase retry for #2395

The first ordered retry ranked 30/36 prompts first. After adding connector
variants and title evidence, both databases rank all 36 topics and 36 exact titles
first. The same six pricing queries still return results. These examples informed
the rules. They measure regressions, not accuracy on unfamiliar notes.

A separate local check used the full lessons 01, 02 and 04 in ja, zh-CN, zh-TW
and my at the same upstream revision. On 12 authored prompts (one per lesson
and locale), first-place hits increased from 2 to 4 and top-five hits from 2 to 5.
The two Chinese prompts for lesson 04 were identical. SQLite and PostgreSQL
returned both translations in opposite order. Seven prompts still returned nothing.
The full lessons are outside the CI fixture.

After a plain text miss, both API routes can try a phrase of 8–32 units.
The retry can remove common “how to” forms and match one short insertion or
a supported Japanese or Chinese connector variation. A possessive query with
at least four units on either side of 的 or の may also match a topic in the
title and a detail in the body. This requires the full topic and detail unchanged.
The retry reads titles and the first 4,000 characters of each indexed snippet.
This is lexical matching. An insertion may change meaning, including negation.
The top 20 candidates are a recall limit, especially for common terms. Strict hits
anywhere in the index keep their normal ranking and bypass the retry.

The separate examples exercise the three Japanese queries on synthetic notes,
five additional queries with five negative controls, scoped paging and a long
note competing with 24 short distractors. None uses private customer content.

### Repeating the full-lesson check

Index each unmodified translated README as a single entity using its first heading
as title. Search all 12 in one project with FTS and entity rows only, taking the first
five hits. The target is the lesson in the query locale.

| Locale | 01 | 02 | 04 |
| --- | --- | --- | --- |
| ja | 生成AIの仕組み | 大規模言語モデルを選択する方法 | プロンプトエンジニアリングの基礎 |
| zh-CN | 生成式人工智能的工作原理 | 如何选择大型语言模型 | 提示工程的基本概念 |
| zh-TW | 生成式人工智慧的運作方式 | 如何選擇大型語言模型 | 提示工程的基本概念 |
| my | Generative AI အကြောင်း | ဘာသာစကားမော်ဒယ်များ ရွေးချယ်နည်း | Prompt Engineering အခြေခံများ |
