# Optional Jev ranking for multilingual hybrid search

Local ranking uses the existing multilingual embeddings and character overlap in
titles and passages. It needs no additional model or credentials. Text and
vector-only searches keep their existing ranking.

## Enable the second stage

Only enable Jev where you can share the search query and retrieved note text
with Pydantic AI Gateway and TypeSafe. These settings apply to every project
using this configuration, including searches across multiple projects.

Configure a TypeSafe provider named `jev` on the US Pydantic AI Gateway.
Supply `PYDANTIC_AI_GATEWAY_API_KEY` through the host's secret manager.
Leave `reranker_api_base` and `reranker_api_key` unset. Use these settings in
the environment of the process serving search.

```sh
export BASIC_MEMORY_RERANKER_PROVIDER=jev
export BASIC_MEMORY_RERANKER_MODEL=jev-latest
export BASIC_MEMORY_RERANKER_ENABLED=true
```

Restart the process. To turn off external reranking, set
`BASIC_MEMORY_RERANKER_ENABLED=false` and restart. Local ranking remains active.

## What leaves the process

Jev runs on hybrid searches using a recognized multilingual embedding model
with at least two candidates. The local stage skips queries longer than 256
characters or containing fewer than three distinct character trigrams.
For each judged candidate the request contains the query, up to 200 title
characters and up to 1,800 characters from the matched passages or note preview.
The configured `reranker_max_document_chars` can lower the combined limit.
Content can include private material. Treat the Gateway's logging and
retention settings accordingly.

Only the leading local result is judged initially. If its direct-answer
probability is below 5%, the remaining candidates are judged in groups of up
to four concurrent requests. Candidates at or above 50% move to the front
in their local order. All others keep their relative order. This preserves
related hits even when no passage answers the question.

The fixed window contains at most ten results and can be reduced with
`reranker_candidates`. Each page can incur the same calls. Remote judgments
may vary between requests, so pagination can drift. The overall deadline is
`reranker_timeout` seconds. Gateway errors surface to the caller to avoid
silently switching ranking policies between pages.
