# Semantic Search

This guide covers Basic Memory's semantic (vector) search feature, which adds meaning-based retrieval alongside the existing full-text search.

## Overview

Basic Memory's search supports both full-text search (FTS) and semantic retrieval. Semantic search adds vector embeddings that capture the *meaning* of your content, enabling:

- **Paraphrase matching**: Find "authentication flow" when searching for "login process"
- **Conceptual queries**: Search for "ways to improve performance" and find notes about caching, indexing, and optimization
- **Hybrid retrieval**: Combine the precision of keyword search with the recall of semantic similarity

Semantic search is enabled by default when semantic dependencies are available at runtime. It works on both SQLite (local) and Postgres (cloud) backends.

## Installation

Semantic search dependencies (fastembed, sqlite-vec, openai) are included in the default `basic-memory` install.

```bash
pip install basic-memory
```

Milvus support is a first-party optional extra, so its heavier client dependencies are installed
only when requested:

```bash
pip install "basic-memory[milvus]"
```

Semantic search is always on. If the SQLite vector extension cannot load (for example under a
Python build without extension loading), Basic Memory logs why and falls back to keyword-only search.

### Platform Compatibility

| Platform | FastEmbed (local) | OpenAI (API) |
|---|---|---|
| macOS ARM64 (Apple Silicon) | Yes | Yes |
| macOS x86_64 (Intel Mac) | No — see workaround below | Yes |
| Linux x86_64 | Yes | Yes |
| Linux ARM64 | Yes | Yes |
| Windows x86_64 | Yes | Yes |

#### Intel Mac Workaround

The default install includes FastEmbed, which depends on ONNX Runtime. ONNX Runtime dropped Intel Mac (x86_64) wheels starting in v1.24, so install with a compatible ONNX Runtime pin first:

```bash
pip install basic-memory 'onnxruntime<1.24'
```

After installation, Intel Mac users have two runtime options:

**Option 1: Use OpenAI embeddings (recommended)**

```bash
export BASIC_MEMORY_SEMANTIC_EMBEDDING_PROVIDER=openai
export OPENAI_API_KEY=sk-...
```

**Option 2: Use FastEmbed locally**

Keep the same pinned installation and use FastEmbed (default provider):

```bash
export BASIC_MEMORY_SEMANTIC_EMBEDDING_PROVIDER=fastembed
```

## Quick Start

1. Install Basic Memory:

```bash
pip install basic-memory
```

2. Index your project files and build vector embeddings:

```bash
bm reindex
```

Use `bm reindex --embeddings` only after the notes have already been indexed. That flag rebuilds
derived vectors from database entities; it does not discover new files on disk.

3. Search using semantic modes:

```python
# Pure vector similarity
bm_search("login process", mode="semantic")

# Hybrid: combines FTS precision with vector recall (recommended)
bm_search("login process", mode="hybrid")

# Explicit full-text search
bm_search("login process", mode="text")
```

## Configuration Reference

All settings are fields on `BasicMemoryConfig` and can be set via environment variables (prefixed with `BASIC_MEMORY_`).

| Config Field | Env Var | Default | Description |
|---|---|---|---|
| `semantic_vector_index` | `BASIC_MEMORY_SEMANTIC_VECTOR_INDEX` | `"pgvector"` | Postgres vector storage adapter: `"pgvector"` or first-party `"milvus"` through the `basic-memory[milvus]` extra. SQLite always uses its built-in `sqlite-vec` adapter. |
| `milvus_uri` | `BASIC_MEMORY_MILVUS_URI` | Unset | Milvus, Milvus Lite, or Zilliz Cloud connection URI. Required when `semantic_vector_index="milvus"`. |
| `milvus_token` | `BASIC_MEMORY_MILVUS_TOKEN` | Unset | Optional Milvus or Zilliz Cloud authentication token. |
| `milvus_timeout_seconds` | `BASIC_MEMORY_MILVUS_TIMEOUT_SECONDS` | `30.0` | Finite per-operation timeout for Milvus and Zilliz client calls. Increase it for unusually slow deployments. |
| `milvus_collection_prefix` | `BASIC_MEMORY_MILVUS_COLLECTION_PREFIX` | `"basic_memory"` | Prefix for deterministic project-isolated Milvus collections. |
| `milvus_database` | `BASIC_MEMORY_MILVUS_DATABASE` | `"default"` | Milvus database name. |
| `semantic_embedding_provider` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_PROVIDER` | `"fastembed"` | Embedding provider: `"fastembed"` (local), `"openai"` (API), or `"litellm"` (multi-provider API, **experimental** — advanced users only). |
| `semantic_embedding_model` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_MODEL` | `"bge-small-en-v1.5"` | Model identifier. FastEmbed models must exist in the installed FastEmbed catalog. Auto-adjusted per provider if left at default. |
| `semantic_embedding_api_base` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_API_BASE` | Unset | Optional custom endpoint for the `openai` or `litellm` provider — point either at a local or self-hosted OpenAI-compatible server. |
| `semantic_embedding_api_key` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_API_KEY` | Unset | Optional API key for the `openai` or `litellm` provider. When unset, `openai` falls back to `OPENAI_API_KEY` and `litellm` reads its provider credential env vars. |
| `semantic_embedding_dimensions` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_DIMENSIONS` | Provider default | Vector dimensions. Defaults to 384 for FastEmbed and 1536 for OpenAI/LiteLLM OpenAI. Set this to the model's output size when choosing a non-default FastEmbed or LiteLLM model. |
| `semantic_embedding_forward_dimensions` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_FORWARD_DIMENSIONS` | Auto | LiteLLM-only override for whether configured dimensions are sent as a provider-side output-size request. |
| `semantic_embedding_batch_size` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_BATCH_SIZE` | Provider default | Number of texts to embed per batch. Defaults to `2` for FastEmbed and `64` for OpenAI/LiteLLM. |
| `semantic_embedding_document_input_type` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_DOCUMENT_INPUT_TYPE` | Auto for known LiteLLM models | Optional LiteLLM `input_type` for indexed document/passages. |
| `semantic_embedding_query_input_type` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_QUERY_INPUT_TYPE` | Auto for known LiteLLM models | Optional LiteLLM `input_type` for search queries. |
| `semantic_embedding_document_prefix` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_DOCUMENT_PREFIX` | Unset | Optional literal text prefix prepended to indexed document chunks before embedding. |
| `semantic_embedding_query_prefix` | `BASIC_MEMORY_SEMANTIC_EMBEDDING_QUERY_PREFIX` | Unset | Optional literal text prefix prepended to search queries before embedding. |
| `semantic_vector_k` | `BASIC_MEMORY_SEMANTIC_VECTOR_K` | `100` | Candidate count for vector nearest-neighbour retrieval. Higher values improve recall at the cost of latency. |

## Embedding Providers

### FastEmbed (default)

FastEmbed runs entirely locally using ONNX models — no API key, no network calls, no cost.

- **Model**: `BAAI/bge-small-en-v1.5`
- **Dimensions**: 384
- **Tradeoff**: Smaller model, fast inference, good quality for most use cases

```bash
# Install basic-memory and enable semantic search
pip install basic-memory
```

#### Choose another local model

Basic Memory passes `semantic_embedding_model` to FastEmbed, so you can select any text
embedding model registered by the installed FastEmbed version. Basic Memory does not maintain a
second model allowlist or add arbitrary Hugging Face models to FastEmbed.

The default remains `BAAI/bge-small-en-v1.5`. It is the smaller, lower-memory choice and avoids an
automatic embedding rebuild for existing installations. Projects that need semantic retrieval
across multiple languages can opt into multilingual MiniLM:

```bash
basic-memory config set semantic_embedding_provider fastembed
basic-memory config unset semantic_embedding_document_prefix
basic-memory config unset semantic_embedding_query_prefix
basic-memory config set semantic_embedding_model \
  sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
basic-memory config set semantic_embedding_dimensions 384
bm reindex --embeddings
```

Multilingual MiniLM covers many languages and keeps the default model's 384 dimensions.
The matching dimensions avoid a vector-schema dimension change, but the two models' vectors are
not interchangeable: switching in either direction still requires `bm reindex --embeddings`.

Basic Memory's checked-in multilingual evaluation found that MiniLM preserved the English
baseline while improving same-language, cross-language, and mixed-language ranking across
Chinese, Japanese, Korean, Arabic, Russian, Spanish, and Thai. It also has a larger local artifact
and materially higher memory use than the default. The current `0.55` similarity cutoff hid some
correctly ranked MiniLM results in the small judged corpus, so deployments should measure their
own queries before changing `semantic_min_similarity`. See the
[multilingual embedding benchmark](multilingual-embedding-benchmark.md) for the corpus, results,
limitations, and Cloud follow-up.

List the models available in the same Python environment as Basic Memory. For a `uv tool`
installation on macOS or Linux:

```bash
"$(uv tool dir)/basic-memory/bin/python" -c \
  'from fastembed import TextEmbedding; print(*(m["model"] + "\t" + str(m["dim"]) for m in TextEmbedding.list_supported_models()), sep="\n")'
```

On Windows PowerShell, use the tool environment's `Scripts` directory:

```powershell
& "$(uv tool dir)\basic-memory\Scripts\python.exe" -c 'from fastembed import TextEmbedding; print(*(m["model"] + "\t" + str(m["dim"]) for m in TextEmbedding.list_supported_models()), sep="\n")'
```

For a virtual-environment or system `pip` installation, run the original installation's
`python` executable with the same `-c` command. Each line shows the model identifier followed by
its output dimensions.

Then configure the model and its output dimensions. For example, the FastEmbed version bundled
with Basic Memory supports the larger mixed Chinese-English Jina model:

```bash
basic-memory config set semantic_embedding_provider fastembed
basic-memory config set semantic_embedding_model jinaai/jina-embeddings-v2-base-zh
basic-memory config set semantic_embedding_dimensions 768
bm reindex --embeddings
```

The model downloads on first use. The configured dimensions must match the model's actual output
size because Basic Memory creates fixed-dimension vector storage before indexing. After changing
the model or dimensions, rebuild embeddings as shown above. A model name absent from
`TextEmbedding.list_supported_models()` requires support in FastEmbed itself or a separately
operated provider such as LiteLLM; setting an arbitrary Hugging Face identifier is not enough.

Some FastEmbed models require different literal prefixes for indexed passages and search queries.
Basic Memory does not infer model-specific prompts for custom models, so configure the prefixes
required by the selected model. For example, multilingual E5 models require `passage: ` for
indexed content and `query: ` for queries:

```bash
basic-memory config set semantic_embedding_provider fastembed
basic-memory config set semantic_embedding_model intfloat/multilingual-e5-large
basic-memory config set semantic_embedding_dimensions 1024
basic-memory config set semantic_embedding_document_prefix "passage: "
basic-memory config set semantic_embedding_query_prefix "query: "
bm reindex --embeddings
```

Rebuild embeddings after changing either prefix so stored document vectors and new query vectors
use the same model contract.

### Chinese, Japanese, Korean and other unsegmented scripts

Full-text search automatically adds an ordered script n-gram channel for writing systems that do
not reliably separate words with spaces. It covers Han, Hiragana, Katakana, Hangul, Bopomofo,
Thai, Lao, Tibetan, Myanmar, and Khmer text on both SQLite and Postgres. For example, `生存`
matches the middle of `适者生存`, while a query with the characters in a different order does
not. Mixed queries such as `OpenAI 适者生存` require both the word and script terms.

Quoted script phrases and script Boolean expressions use that same channel, so every operand
matches as a contiguous substring. `"適者生存"` finds the phrase mid-run and at the end of a run,
and `適者 OR 天擇`, `適者 AND 生存`, `適者 NOT 天擇`, and `(適者 OR 天擇) AND 生存` combine
operands the way the operators read. Quoting is limited to one unspaced run: a quoted phrase
with a space or punctuation inside it keeps whole-word semantics, as does any expression that
mixes Latin and script text or starts with a lone `NOT`. Wildcards and adjacent operands with
no operator between them also keep the word path.

There is no language, tokenizer, or embedding setting to enable. New and edited notes are indexed
automatically. After upgrading an existing local project, run `bm reindex --full --search` once
to force every existing note through search indexing and populate its script terms. Hosted Cloud
projects receive the same Postgres analysis through the managed full fleet reindex; Cloud users
do not run a local command.

This is lexical matching, independent of the configured embedding model. Vector and hybrid search
quality in these languages still depends on choosing a multilingual embedding model such as
multilingual MiniLM or multilingual E5 configured above. On the default English model a
script query has no lexical match on an English vault and its nearest neighbours are noise;
hybrid search drops the ones below its measured floor (`### hybrid`), so the query returns
nothing instead of an unrelated note.

### OpenAI

Uses OpenAI's embeddings API for higher-dimensional vectors. Requires an API key.

- **Model**: `text-embedding-3-small`
- **Dimensions**: 1536
- **Tradeoff**: Higher quality embeddings, requires API calls and an OpenAI key

```bash
export BASIC_MEMORY_SEMANTIC_EMBEDDING_PROVIDER=openai
export OPENAI_API_KEY=sk-...
```

#### OpenAI-compatible endpoints (local or self-hosted)

The `openai` provider also honors `semantic_embedding_api_base` and
`semantic_embedding_api_key`, so you can point it at any OpenAI-compatible
embedding server — llama.cpp (`llama-server --embedding`), vLLM, Text Embeddings
Inference, LM Studio, or Ollama's OpenAI shim — without moving to the
experimental LiteLLM provider:

```bash
export BASIC_MEMORY_SEMANTIC_EMBEDDING_PROVIDER=openai
export BASIC_MEMORY_SEMANTIC_EMBEDDING_MODEL=your-model
export BASIC_MEMORY_SEMANTIC_EMBEDDING_API_BASE=http://localhost:8080/v1
# Set the key your server expects; local servers often ignore it, but the
# OpenAI client still requires a non-empty value.
export BASIC_MEMORY_SEMANTIC_EMBEDDING_API_KEY=sk-local
export BASIC_MEMORY_SEMANTIC_EMBEDDING_DIMENSIONS=<model output size>
bm reindex --embeddings
```

Set `semantic_embedding_dimensions` to the model's output size — Basic Memory
creates fixed-dimension vector storage before indexing. The key is optional only
when the server accepts requests without one and `OPENAI_API_KEY` is set;
otherwise provide it explicitly.

### LiteLLM

> **Experimental — advanced users only.** The LiteLLM provider is experimental and aimed at users comfortable operating remote embedding backends: paid API calls, per-model dimension and input-role configuration, and slower reindexing of large corpora. For most users, FastEmbed (local, default) is recommended. See [LiteLLM Provider](litellm-provider.md) for the caveats and tuning.

First [install the optional LiteLLM SDK](litellm-provider.md#install-the-optional-sdk)
in the environment running Basic Memory.

Uses the LiteLLM SDK to call embedding models from providers such as OpenAI, Cohere, Azure, Bedrock, NVIDIA NIM, and other LiteLLM-supported backends. Requires the provider's API credentials.
For the full option reference, provider setup examples, and live validation harness, see [LiteLLM Provider](litellm-provider.md).

```bash
export BASIC_MEMORY_SEMANTIC_EMBEDDING_PROVIDER=litellm
export BASIC_MEMORY_SEMANTIC_EMBEDDING_MODEL=cohere/embed-english-v3.0
export BASIC_MEMORY_SEMANTIC_EMBEDDING_DIMENSIONS=1024
export COHERE_API_KEY=...
```

Basic Memory creates vector tables before the first embedding call, so non-default LiteLLM models must set `BASIC_MEMORY_SEMANTIC_EMBEDDING_DIMENSIONS`. The LiteLLM OpenAI default (`openai/text-embedding-3-small`) uses 1536 dimensions automatically.

For fixed-size LiteLLM models, dimensions are used as Basic Memory's local vector schema and
validation size. Basic Memory automatically sends dimensions as a provider-side output-size
request for `text-embedding-3` model strings, where LiteLLM/OpenAI support reduced output
dimensions. If an Azure/OpenAI deployment uses an arbitrary LiteLLM model string such as
`azure/<deployment-name>` and the underlying model supports reduced dimensions, set
`BASIC_MEMORY_SEMANTIC_EMBEDDING_FORWARD_DIMENSIONS=true`.

For a local or self-hosted OpenAI-compatible embedding server, set the custom
endpoint explicitly:

```bash
export BASIC_MEMORY_SEMANTIC_EMBEDDING_PROVIDER=litellm
export BASIC_MEMORY_SEMANTIC_EMBEDDING_MODEL=openai/local-embedding-model
export BASIC_MEMORY_SEMANTIC_EMBEDDING_API_BASE=http://127.0.0.1:8080/v1
export BASIC_MEMORY_SEMANTIC_EMBEDDING_API_KEY=local-key
export BASIC_MEMORY_SEMANTIC_EMBEDDING_DIMENSIONS=768
```

Leave `BASIC_MEMORY_SEMANTIC_EMBEDDING_API_KEY` unset to keep LiteLLM's normal
environment credential lookup, including `OPENAI_API_KEY`.

Some retrieval models are asymmetric: indexed passages and search queries must be embedded with different provider parameters. Basic Memory automatically sets LiteLLM `input_type` for known asymmetric model families:

- Cohere v3: documents use `search_document`, queries use `search_query`
- NVIDIA NIM retrieval models: documents use `passage`, queries use `query`

For other asymmetric LiteLLM models, set the input types explicitly:

```bash
export BASIC_MEMORY_SEMANTIC_EMBEDDING_DOCUMENT_INPUT_TYPE=passage
export BASIC_MEMORY_SEMANTIC_EMBEDDING_QUERY_INPUT_TYPE=query
```

Some asymmetric models require literal role text in the input string rather
than, or in addition to, an API `input_type` parameter:

```bash
export BASIC_MEMORY_SEMANTIC_EMBEDDING_DOCUMENT_PREFIX="title: none | text: "
export BASIC_MEMORY_SEMANTIC_EMBEDDING_QUERY_PREFIX="task: search result | query: "
```

The document prefix is prepended to indexed chunks during sync/reindex. The
query prefix is prepended to search text for vector and hybrid retrieval.
Prefixes work with `fastembed`, `openai`, and `litellm` providers.

#### Live LiteLLM Validation

Provider APIs differ in subtle ways: some accept `dimensions`, some require separate
document/query roles, and some route through deployment aliases that do not reveal the
underlying model name. Before adding or changing LiteLLM model support, run the opt-in live
evaluation harness:

```bash
export OPENAI_API_KEY=sk-...
export COHERE_API_KEY=...
just test-litellm-live
```

The built-in live cases cover:

| Case | Required key | What it validates |
|---|---|---|
| `openai/text-embedding-3-small` | `OPENAI_API_KEY` | Standard LiteLLM OpenAI embedding calls and normalized 1536-dimensional output. |
| `cohere/embed-english-v3.0` | `COHERE_API_KEY` | Cohere v3 asymmetric `search_document` / `search_query` handling and fixed 1024-dimensional output. |

The harness embeds two documents and one query, checks vector dimensions and normalization,
then verifies the authentication query ranks the authentication document above the distractor.
It prints a table with per-model scores, norms, latency, role settings, and dimension-forwarding
mode.

To validate provider aliases or additional LiteLLM backends, save custom JSON cases:

```bash
export AZURE_API_KEY=...
export AZURE_API_BASE=https://example.openai.azure.com
export AZURE_API_VERSION=2024-02-01

cat > /tmp/litellm-azure-cases.json <<'JSON'
[
  {
    "name": "azure-text-embedding-3-small-512",
    "model": "azure/<deployment-name>",
    "dimensions": 512,
    "api_key_env": "AZURE_API_KEY",
    "forward_dimensions": true
  }
]
JSON

just test-litellm-live --cases-file /tmp/litellm-azure-cases.json
```

NVIDIA NIM retrieval models can be checked the same way:

```bash
export NVIDIA_NIM_API_KEY=...

cat > /tmp/litellm-nvidia-cases.json <<'JSON'
[
  {
    "name": "nvidia-embed-qa-4",
    "model": "nvidia_nim/nvidia/embed-qa-4",
    "dimensions": 1024,
    "api_key_env": "NVIDIA_NIM_API_KEY",
    "document_input_type": "passage",
    "query_input_type": "query"
  }
]
JSON

just test-litellm-live --cases-file /tmp/litellm-nvidia-cases.json
```

For repeatable local runs, put the same JSON array in a file and pass
`just test-litellm-live --cases-file path/to/litellm-cases.json`.

When switching providers, models, dimensions, or LiteLLM document/query input types,
rebuild embeddings:

```bash
bm reindex --embeddings
```

## Search Modes

### `text`

Full-text keyword search using FTS5 (SQLite) or tsvector (Postgres). Supports boolean operators (`AND`, `OR`, `NOT`), phrase matching, and prefix wildcards.

```python
bm_search("project AND planning", mode="text")
```

This is the default when semantic search is unavailable. Otherwise the default is hybrid.

### `semantic` (vector)

Pure semantic similarity search. Embeds your query and finds the nearest content vectors. Good for conceptual or paraphrase queries where exact keywords may not appear in the content.

```python
bm_search("how to speed up the app", mode="semantic")
```

Returns results ranked by cosine similarity. To include observations and relations as
first-class results, pass `items=["note", "observation", "relation"]`; the default is notes.

### `hybrid`

Combines FTS and vector results using score-based fusion. This is generally the best mode when you want both keyword precision and semantic recall.

```python
bm_search("authentication security", mode="hybrid")
```

Score-based fusion uses the formula `max(vec, fts) + bonus * min(vec, fts)` to preserve the dominant signal while rewarding results found by both methods.

When the full-text leg finds nothing at all, every fused score is a raw cosine similarity,
so a query with no real match would answer with its nearest neighbours. On the default
FastEmbed model (`bge-small-en-v1.5`) with the default `semantic_min_similarity`, hybrid
search drops vector rows below **0.65** in that case. Measured over 240 notes: gibberish
queries scored at most 0.6339, while a correct vector-only paraphrase of an indexed topic
scored 0.6820. The floor applies only when all of these hold:

- the embedding setup is exactly the shipped FastEmbed one (model, dimensions and
  prefixes); other models rank on their own scale, where the measured band means nothing,
- `semantic_min_similarity` is still the default (0.55); a value you tuned is left alone,
- the query passes no explicit `min_similarity` (a `0` included),
- full-text search returned no candidate, even after its relaxed OR fallback.

It is not a global cutoff. A hybrid search whose full-text leg finds anything keeps every
vector row, and `semantic` and `text` search are unchanged. Rows below the floor are
dropped, never rescored, so the ranking and pagination of the rows that remain are the
ones they had. On an English-only model it also does not make a cross-language query
work: such a query has no full-text leg and its nearest neighbours are noise, which the
floor drops rather than returns as an answer.

### When to Use Which

| Mode | Best For |
|---|---|
| `text` | Exact keyword matching, boolean queries, tag/category searches |
| `semantic` | Conceptual queries, paraphrase matching, exploratory searches |
| `hybrid` | General-purpose search combining precision and recall |

## Cross-Encoder Reranking

Reranking is an optional second stage for vector and hybrid search. Initial
retrieval finds a candidate pool efficiently; a cross-encoder then reads each
query and candidate together and replaces the leading candidates' scores with
more precise relevance scores.

Reranking is disabled by default. It requires semantic search and does not
change `text`, `title`, or `permalink` search behavior.

### Quick Start

Use the default local FastEmbed provider:

```bash
export BASIC_MEMORY_RERANKER_ENABLED=true
```

The first reranked search downloads the model when it is not already cached,
then loads `jinaai/jina-reranker-v1-tiny-en`. Later searches reuse the
process-wide model instance and cache.

To use a hosted reranker through LiteLLM, first [install the optional SDK](litellm-provider.md#install-the-optional-sdk), then configure it:

```bash
export BASIC_MEMORY_RERANKER_ENABLED=true
export BASIC_MEMORY_RERANKER_PROVIDER=litellm
export BASIC_MEMORY_RERANKER_MODEL=cohere/rerank-v3.5
export COHERE_API_KEY=...
```

LiteLLM model names must use explicit `provider/model` routing. Standard
provider environment variables, such as `COHERE_API_KEY`, work normally. You
can instead set `BASIC_MEMORY_RERANKER_API_KEY` to pass a credential directly
to LiteLLM.

### Providers

| Provider | Runs | Default model | Tradeoff |
|---|---|---|---|
| `fastembed` | Locally with ONNX | `jinaai/jina-reranker-v1-tiny-en` | No API key or per-query cost; downloads a model on first use and adds local inference latency. |
| `litellm` | Hosted or self-hosted API | No implicit hosted default | Supports LiteLLM rerank providers such as Cohere, Jina, and Voyage; adds network latency, provider cost, and credential requirements. |

### Configuration Reference

All settings use the `BASIC_MEMORY_` environment prefix:

| Config Field | Environment Variable | Default | Description |
|---|---|---|---|
| `reranker_enabled` | `BASIC_MEMORY_RERANKER_ENABLED` | `false` | Enable reranking for vector and hybrid search. Requires semantic search. |
| `reranker_provider` | `BASIC_MEMORY_RERANKER_PROVIDER` | `fastembed` | `fastembed` for a local ONNX cross-encoder or `litellm` for an API provider. |
| `reranker_model` | `BASIC_MEMORY_RERANKER_MODEL` | `jinaai/jina-reranker-v1-tiny-en` | Model identifier. LiteLLM requires explicit `provider/model` routing. |
| `reranker_candidates` | `BASIC_MEMORY_RERANKER_CANDIDATES` | `20` | Number of leading retrieval results rescored on every page. Larger values can improve recall but increase latency and provider usage. |
| `reranker_max_document_chars` | `BASIC_MEMORY_RERANKER_MAX_DOCUMENT_CHARS` | `2000` | Maximum characters sent per candidate. The default bounds worst-case latency on very long documents with no measured quality loss; `0` sends the full matched text. |
| `reranker_timeout` | `BASIC_MEMORY_RERANKER_TIMEOUT` | `30.0` | Maximum seconds for each LiteLLM rerank request. FastEmbed runs locally and ignores this setting. |
| `reranker_api_base` | `BASIC_MEMORY_RERANKER_API_BASE` | Unset | Optional custom endpoint for the LiteLLM provider. |
| `reranker_api_key` | `BASIC_MEMORY_RERANKER_API_KEY` | Unset | Optional credential passed directly to LiteLLM. When unset, LiteLLM resolves provider credentials from its normal environment variables. |

Configuration is validated at startup. Basic Memory rejects unsupported
providers, blank models, unavailable FastEmbed models or dependencies, a
LiteLLM model without a provider prefix, and reranking without semantic search.

### Ranking and Pagination Behavior

- Basic Memory reranks the same fixed leading candidate window on every
  non-empty page. Results outside that window retain retrieval order and are
  calibrated at or below the reranked floor. When that floor is zero, stable
  prefix-before-tail ordering breaks the tie.
- The matched chunk is placed before optional title context in the reranker
  document. A positive document-character cap therefore preserves the passage
  that caused the retrieval match.
- Reranker scores replace retrieval scores for the reranked prefix and remain
  within the public `[0, 1]` search score range.
- Multi-project MCP search reranks inside each project's search service, then
  merges the returned project-owned scores. It does not perform a second global
  rerank in the MCP process.

These rules keep independently fetched pages stable while still allowing
larger requests to expand the untouched retrieval tail.

### Failure Behavior

An enabled reranker is part of the requested ranking contract, so Basic Memory
does not silently return retrieval order when it fails:

- Temporary provider, rate-limit, connection, timeout, or first-download
  failures return HTTP 503. Retry the search after the provider recovers.
- Malformed or incomplete provider responses return HTTP 502.
- Authentication, model, dependency, and permanent configuration failures
  surface directly instead of being treated as transient.
- In multi-project search, a retryable failure from any project aborts the
  aggregate page instead of returning a partial result set whose ordering could
  change on retry.

### Tuning

Start with the defaults, then tune only if measurements justify it:

- Increase `reranker_candidates` when relevant results enter the retrieval set
  but remain outside the desired cutoff. This increases local inference time or
  hosted provider usage.
- To reduce rerank latency, lower `reranker_candidates` — per-query cost is
  candidate-count-driven. `reranker_max_document_chars` (default `2000`) only
  matters for very long documents: caps of 2000+ measured identical quality to
  unbounded on a full LoCoMo sweep, while `1000` cost about 1.4 points of
  recall@5. The matched chunk comes first, so the retained prefix carries the
  strongest retrieval signal. Set `0` to disable the cap entirely.
- Keep reranking disabled when retrieval latency matters more than the
  additional ranking pass.

Changing reranker providers, models, candidate counts, or document caps does
not change stored embeddings, so it does not require `bm reindex --embeddings`.

## Similar Notes on Write

When the project's server has semantic search enabled, `bm_write` checks the
vector index after it creates a note and appends a **Similar existing notes**
section when the index holds close neighbors:

```markdown
## Similar existing notes
This note looks similar to notes that already exist. Did you mean to write to one of these?
- Reference BU Product Mapping (`main/reference/reference-bu-product-mapping`)
- Product Catalog (`main/reference/product-catalog`)

| If it is... | Then |
|---|---|
| The same topic | `bm_read("main/reference/reference-bu-product-mapping")`, then `bm_edit(..., command="append", ...)` and `bm_delete("main/analysis/bu-mapping-analysis")` |
| Related but distinct | Add a relation here, e.g. `- relates_to [[Reference BU Product Mapping]]` |
| Unrelated | Nothing to do |
```

The probe is the new note's title and opening content, run as a vector-only
search with the new note's own row removed (vectors publish in the background,
so it may or may not be indexed yet). `output_format="json"` returns the same
list as `similar_notes`.

The advisory is deliberately a question, not a decision. On the default
`bge-small-en-v1.5` model a rewrite of an existing note and a merely related
note score in the same similarity band (roughly 0.78–0.94 on a 200-note vault
with no true duplicates), so no threshold separates them and no scores are
shown. Ranking is reliable — the note an agent probably meant is almost always
first — which is why the list is short and ordered. On the default model the probe
uses its own floor, 0.70, above search's `semantic_min_similarity`: notes on
unrelated topics scored at most 0.67 against their nearest neighbor, so below 0.70
the list was only noise (#1718). Other models keep `semantic_min_similarity`,
because their scores sit on a different scale. Only creates ask the index;
an overwrite already names its target. The probe is always attempted rather
than gated on local state, because a local MCP can route a write to a cloud
project whose server can run semantic search while the local install cannot; a
server that declines the probe (vector runtime unavailable, no embedding provider) or cannot complete it (a transport failure)
suppresses the section, and the write is still reported as successful.

## The Reindex Command

The `bm reindex` command rebuilds search indexes without dropping the database.

Plain `bm reindex` runs the project index before embeddings, so use it for a new project or for
files written directly to disk. `bm reindex --embeddings` intentionally skips file discovery and
only rebuilds vectors for entities already present in the database.

```bash
# Rebuild everything (FTS + embeddings)
bm reindex

# Only rebuild vector embeddings (notes must already be indexed)
bm reindex --embeddings

# Only rebuild the full-text search index
bm reindex --search

# Target a specific project
bm reindex -p my-project
```

### When You Need to Reindex

- **Upgrade note**: Migration now performs a one-time automatic embedding backfill on upgrade.
- **Provider change**: After switching between `fastembed`, `openai`, and `litellm`
- **Model change**: After changing `semantic_embedding_model`
- **Dimension change**: After changing `semantic_embedding_dimensions`
- **LiteLLM role change**: After changing `semantic_embedding_document_input_type` or `semantic_embedding_query_input_type`
- **Literal prefix change**: After changing `semantic_embedding_document_prefix` or `semantic_embedding_query_prefix`
- **Vector index change**: After completing the vector-store cleanup procedure below and changing `semantic_vector_index`

The reindex command shows progress with embedded/skipped/error counts:

```
Project: main
  Building vector embeddings...
  ✓ Embeddings complete: 142 entities embedded, 0 skipped, 0 errors, 0 with pending chunks

Reindex complete!
```

A note with more than 256 chunks is embedded in shards of 256. The reindex keeps
running passes until every shard is embedded. If a pass makes no progress, the
command reports `Embeddings incomplete` with the number of notes that still have
pending chunks and exits non-zero. Rerun `bm reindex --embeddings` without `--full`
to continue from the chunks already stored; `--full` clears them and starts over.

## How It Works

### Chunking

Each entity in the search index is split into semantic chunks before embedding:

- **Headers**: Markdown headers (`#`, `##`, etc.) start new chunks
- **Bullets**: Each bullet item (`-`, `*`) becomes its own chunk for granular fact retrieval
- **Prose sections**: Non-bullet text is merged up to ~900 characters per chunk
- **Long sections**: Oversized content is split with ~120 character overlap to preserve context at boundaries

Each search index item type (entity, observation, relation) is chunked independently, so observations and relations are embeddable as discrete facts.

### Deduplication

Each chunk has a `source_hash` (SHA-256 of the chunk text). On re-sync, unchanged chunks skip re-embedding entirely. This makes incremental updates fast — only modified content triggers API calls or model inference.

### Hybrid Fusion

Hybrid search uses score-based fusion to merge FTS and vector results:

1. Run FTS search to get keyword-ranked results; normalize scores to [0, 1]
2. Run vector search to get similarity-ranked results (already [0, 1])
3. For each result, compute: `fused = max(vec_score, fts_score) + 0.3 * min(vec_score, fts_score)`
4. Sort by fused score

The dominant signal (whichever source scored higher) is preserved, and dual-source agreement adds a bonus. Unlike rank-based fusion, this approach retains score magnitude — a strong vector match stays strong even without an FTS hit.

Before step 3, one narrow case drops rows instead of fusing them: when step 1 returned no
candidate at all and this server carries the measured floor, vector rows below 0.65 leave
the window (see [`hybrid`](#hybrid)). Everything else about the fused ranking is
unchanged, because the rows that remain keep their exact scores and order.

### Observation-Level Results

Vector and hybrid modes can return individual observations and relations as first-class
search results with `items=["note", "observation", "relation"]`, instead of only notes. This means a search for "water temperature for brewing" can surface the specific observation about 205°F without returning the entire "Coffee Brewing Methods" entity.

### Result Content

Search results include a `content` preview of up to 4,000 characters, with
`content_length` and `content_truncated` describing the indexed content. Vector
matches also include `matched_chunk`, containing the existing relevant passages.
Hybrid results found only by full-text search leave `matched_chunk` empty and use
the bounded preview. Use `bm_read` to retrieve the complete note when needed;
the preview is the beginning of the content, not a query-centered excerpt.

This response change requires no reindex. Existing cached responses can retain
their previous content until invalidation or expiry (search cache TTL: 30 minutes).

### Search Timing Spans

When Logfire is configured, search exposes these stages for latency breakdown:

| Span | Work measured |
|---|---|
| `search.fts` | Hybrid full-text candidate retrieval |
| `search.embed_query` | Query embedding |
| `search.vector_query` | Vector lookup and manifest hydration |
| `search.vector_manifest_hydration` | Resolve vector hits against the ready manifest |
| `search.fetch_candidate_rows` | Load candidate search rows |
| `search.filter_candidates` | Apply structured filters to vector candidates |
| `search.fusion` | Normalize and combine lexical and vector scores |
| `search.rerank` | Await the reranker and validate candidate scores |
| `search.hydrate_results` | Shape the public result page, including entity lookup |
| `read_cache.lookup` / `read_cache.store` | Cache backend operations |
| `read_cache.deserialize` / `read_cache.serialize` | Decode or encode cached response models |

These spans record counts and sizes without query or document text. Stages that
do no work, such as reranking on a cache hit, have no span. Nested span durations
overlap: manifest hydration is included in vector-query time. Deeper pages may
repeat retrieval to preserve the fixed reranked prefix, so inspect every stage
in the trace rather than assuming one span per search.

## Database Backends

### SQLite (local)

- **Vector storage**: [sqlite-vec](https://github.com/asg017/sqlite-vec) virtual table
- **Table creation**: At runtime when semantic search is first used — no migration needed
- **Embedding table**: `search_vector_embeddings` using `vec0(embedding float[N], +source_hash text)` where N is the configured dimensions
- **Chunk metadata**: `search_vector_chunks` table stores chunk text, keys, and source hashes

The sqlite-vec extension is loaded per-connection. Vector tables are created lazily on first use.

### Postgres (cloud)

- **Default vector storage**: [pgvector](https://github.com/pgvector/pgvector) with HNSW indexing
- **Local Docker**: use `docker-compose-postgres.yml` (`pgvector/pgvector:pg17`). Plain `postgres:17` lacks the extension; run `CREATE EXTENSION IF NOT EXISTS vector;` on any external instance before first migration.
- **Chunk metadata table**: Created via Alembic migration (`search_vector_chunks` with `BIGSERIAL` primary key)
- **Embedding table**: `search_vector_embeddings` created at runtime (dimension-dependent, same pattern as SQLite)
- **Index**: HNSW index on the embedding column for fast approximate nearest-neighbour queries

The Alembic migration creates the dimension-independent chunks table. The embeddings table and HNSW index are deferred to runtime because they depend on the configured vector dimensions.

## Milvus Vector Index

Postgres deployments can replace pgvector storage and nearest-neighbour lookup without
replacing Basic Memory's SQL repositories or embedding providers. Milvus is the first-party
optional provider:

```bash
pip install "basic-memory[milvus]"
```

```bash
export BASIC_MEMORY_SEMANTIC_VECTOR_INDEX=milvus
export BASIC_MEMORY_MILVUS_URI=http://localhost:19530
export BASIC_MEMORY_MILVUS_TOKEN=root:Milvus  # optional
export BASIC_MEMORY_MILVUS_TIMEOUT_SECONDS=30
```

Zilliz Cloud uses the same URI and token settings. On macOS or Linux, the optional extra also
includes Milvus Lite; set `BASIC_MEMORY_MILVUS_URI` to a local `.db` path. Milvus Lite does not
support Windows, but Windows installations can connect to Milvus Standalone, Milvus Distributed,
or Zilliz Cloud.

Basic Memory applies the configured finite timeout to every remote Milvus operation. Cancellation
waits for the active client call to terminate before releasing the project's SQL mutation lock,
preventing stale writes without letting a half-open connection block the project indefinitely.
Collections and repository reads use strong consistency so a search through a fresh client
observes writes already marked ready in Basic Memory's SQL manifest.

Each project receives one deterministic collection derived from the stable database namespace
and project ID. Collection identity deliberately excludes the embedding model and dimensions. If
an existing collection uses another dimension or an incompatible schema, Basic Memory preserves
it and fails initialization instead of deleting shared vectors during a rolling deployment.
Coordinate the exact collection migration, then run `bm reindex --embeddings`.

SQLite remains automatic in this version: local SQLite databases always select `sqlite-vec`, even
if `semantic_vector_index` is set. The selector controls Postgres-backed runtimes only.

Milvus implements Basic Memory's internal `SemanticVectorIndex` storage boundary. Basic Memory
continues to own chunking, embeddings, and the SQL manifest; Milvus owns only vector persistence,
nearest-neighbour lookup, and scoped orphan cleanup.

### SQL Manifest and Failure Recovery

`search_vector_chunks` remains the authoritative manifest even when vectors live in an external
store. Each row records the selected `vector_index`, embedding identity, stable chunk key, and an
`embedding_status` of `pending` or `ready`.

Writes and deletes commit `pending` before calling the vector index. A successful operation then
makes the manifest row ready or removes it. Vector writes are generation checked inside built-in
SQL adapter transactions; Milvus writes retain the manifest lock across client I/O. If the external
operation fails, the pending row is not searchable and the next sync safely retries the idempotent
operation. Adapter search results are hydrated only through current, ready manifest rows, so stale
or orphaned external matches fail closed.

Basic Memory deliberately refuses to mutate manifest rows owned by a different vector index.
Before switching `semantic_vector_index`, keep the old index configured and remove its
project-scoped vectors. Remove the corresponding
`search_vector_chunks` manifest rows only after the external cleanup succeeds. Then switch the
configured adapter and run `bm reindex --embeddings` to populate the new store. If configuration
was switched too early, restore the old index first; the ownership check will continue to fail
closed until cleanup is completed.
