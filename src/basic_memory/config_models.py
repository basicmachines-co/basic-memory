"""Configuration management for basic-memory."""

import os
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import override, TYPE_CHECKING, Annotated, Any, ClassVar, Dict, Literal, Optional, List

from loguru import logger
from pydantic import AliasChoices, BaseModel, Field, TypeAdapter, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from basic_memory.config_migrations import (
    migrate_legacy_projects,
    migrate_legacy_sync_fields,
)
from basic_memory.embedding_models import (
    DEFAULT_FASTEMBED_EMBEDDING_MODEL,
    DEFAULT_SEMANTIC_MIN_SIMILARITY,
    MIN_SIMILARITY_BY_MODEL,
    normalized_embedding_model_name,
)
from basic_memory.utils import generate_permalink


DATABASE_NAME = "memory.db"
APP_DATABASE_NAME = "memory.db"  # Using the same name but in the app directory
DATA_DIR_NAME = "basic-memory"
CONFIG_FILE_NAME = "config.json"
WATCH_STATUS_JSON = "watch-status.json"
CONFIG_DIR_MODE = 0o700
CONFIG_FILE_MODE = 0o600

Environment = Literal["test", "dev", "user"]


def _secure_config_dir(path: Path) -> None:
    """Restrict config directory permissions on platforms with POSIX modes."""
    if os.name != "nt":
        path.chmod(CONFIG_DIR_MODE)


def _secure_config_file(path: Path) -> None:
    """Restrict config file permissions because config can contain cloud credentials."""
    if os.name != "nt":
        path.chmod(CONFIG_FILE_MODE)


class ProjectMode(str, Enum):
    """Per-project routing mode."""

    LOCAL = "local"
    CLOUD = "cloud"


class DatabaseBackend(str, Enum):
    """Supported database backends."""

    SQLITE = "sqlite"
    POSTGRES = "postgres"


# Default reranker model — a small local fastembed cross-encoder.
# LiteLLM cannot route this name, so the litellm provider requires an explicit override.
DEFAULT_FASTEMBED_RERANK_MODEL = "jinaai/jina-reranker-v1-tiny-en"
DEFAULT_FASTEMBED_EMBEDDING_BATCH_SIZE = 2
DEFAULT_REMOTE_EMBEDDING_BATCH_SIZE = 64

# How long an accepted note write waits on a database lock before giving up.
DEFAULT_NOTE_WRITE_LOCK_TIMEOUT_SECONDS = 10.0
NOTE_WRITE_LOCK_TIMEOUT_ENV = "BASIC_MEMORY_NOTE_WRITE_LOCK_TIMEOUT_SECONDS"
NoteWriteLockTimeoutSeconds = Annotated[float, Field(ge=0, allow_inf_nan=False)]


def note_write_lock_timeout_seconds_from_environment() -> float:
    """The note write lock timeout from the process environment, else the default.

    A host that builds the note-content mutation service without passing its
    config still honours ``BASIC_MEMORY_NOTE_WRITE_LOCK_TIMEOUT_SECONDS``, so the
    limit can be turned off with an environment change alone. The name matches
    in any letter case, as pydantic-settings matches it for the config field, and
    the value is validated by the same rules as the field.
    """
    raw: str | None = None
    for name, value in os.environ.items():
        if name.upper() == NOTE_WRITE_LOCK_TIMEOUT_ENV:
            raw = value
    if raw is None:
        return DEFAULT_NOTE_WRITE_LOCK_TIMEOUT_SECONDS
    return TypeAdapter(NoteWriteLockTimeoutSeconds).validate_python(raw)


def resolve_data_dir() -> Path:
    """Resolve the Basic Memory data directory.

    Single source of truth for the per-user state directory. Honors
    ``BASIC_MEMORY_CONFIG_DIR`` so each process/worktree can isolate config
    and database state; otherwise falls back to ``<user home>/.basic-memory``,
    and then to ``XDG_CONFIG_HOME``.

    Cross-platform: ``Path.home()`` reads ``$HOME`` on POSIX and
    ``%USERPROFILE%`` on Windows, so there's no need to check ``$HOME``
    explicitly here.
    """
    if basic_memory_dir := os.getenv("BASIC_MEMORY_CONFIG_DIR"):
        return Path(basic_memory_dir)
    if xdg_config := os.getenv("XDG_CONFIG_HOME"):
        return Path(xdg_config) / DATA_DIR_NAME
    return Path.home() / ("." + DATA_DIR_NAME)


def default_fastembed_cache_dir() -> str:
    """Return the default cache directory used for FastEmbed model artifacts.

    Resolution order:
      1. ``FASTEMBED_CACHE_PATH`` env var — honors FastEmbed's own convention
         so users who already configure it through the environment keep working.
      2. ``<basic-memory data dir>/fastembed_cache`` — the same stable,
         user-writable directory Basic Memory already uses for config and
         the default SQLite database. Honors ``BASIC_MEMORY_CONFIG_DIR``.

    Why not ``tempfile.gettempdir()``?
      FastEmbed's own default is ``<system tmp>/fastembed_cache``, which is
      ephemeral in many sandboxed MCP runtimes (e.g. Codex CLI wipes /tmp
      between invocations). The model then disappears and every subsequent
      ONNX load raises ``NO_SUCHFILE``. Persisting the cache under the
      per-user data directory works identically on macOS, Linux, and Windows.
    """
    if env_override := os.getenv("FASTEMBED_CACHE_PATH"):
        return env_override
    return str(resolve_data_dir() / "fastembed_cache")


@dataclass
class ProjectConfig:
    """Configuration for a specific basic-memory project."""

    name: str
    home: Path
    mode: ProjectMode = ProjectMode.LOCAL

    @property
    def project(self):
        return self.name  # pragma: no cover

    @property
    def project_url(self) -> str:  # pragma: no cover
        return f"/{generate_permalink(self.name)}"


class CloudProjectConfig(BaseModel):
    """Sync configuration for a cloud project.

    This tracks the local working directory and sync state for a project
    that is synced with Basic Memory Cloud.

    DEPRECATED: Kept for backward-compatible migration only. New code should
    use ProjectEntry fields (cloud_sync_path, bisync_initialized, last_sync).
    """

    local_path: str = Field(description="Local working directory path for this cloud project")
    last_sync: Optional[datetime] = Field(
        default=None, description="Timestamp of last successful sync operation"
    )
    bisync_initialized: bool = Field(
        default=False,
        description="Whether rclone bisync baseline has been established (bisync is deprecated)",
    )


class ProjectEntry(BaseModel):
    """Unified project configuration entry.

    Replaces the old triple of projects (Dict[str, str]), project_modes
    (Dict[str, ProjectMode]), and cloud_projects (Dict[str, CloudProjectConfig])
    with a single structure per project.
    """

    path: str = Field(description="Local filesystem path for the project")
    mode: ProjectMode = Field(
        default=ProjectMode.LOCAL,
        description="Routing mode: local (in-process ASGI) or cloud (remote API)",
    )
    workspace_id: Optional[str] = Field(
        default=None,
        description="Cloud workspace tenant_id. Set by 'bm project set-cloud --workspace'.",
    )
    # Cloud sync state (replaces CloudProjectConfig)
    local_sync_path: Optional[str] = Field(
        default=None,
        description="Local working directory for bisync",
        validation_alias=AliasChoices("local_sync_path", "cloud_sync_path"),
    )
    bisync_initialized: bool = Field(
        default=False,
        description="Whether rclone bisync baseline has been established (bisync is deprecated)",
    )
    last_sync: Optional[datetime] = Field(
        default=None,
        description="Timestamp of last successful sync operation",
    )
    # Off by default: an agent can write any note, so serving a project's notes as
    # skills is a trust decision the user makes per project.
    serve_skills: bool = Field(
        default=False,
        description=(
            "Serve this project's `type: skill` notes as MCP skills. Set by 'bm project skills'."
        ),
    )


class BasicMemoryConfig(BaseSettings):
    """Pydantic model for Basic Memory global configuration."""

    if TYPE_CHECKING:
        # Pydantic accepts raw constructor data and validates/coerces it at runtime.
        # Model attributes remain strongly typed after initialization.
        def __init__(self, **data: Any) -> None: ...

    env: Environment = Field(default="dev", description="Environment name")

    projects: Dict[str, ProjectEntry] = Field(
        default_factory=lambda: (
            {
                "main": ProjectEntry(
                    path=str(Path(os.getenv("BASIC_MEMORY_HOME", Path.home() / "basic-memory")))
                )
            }
            if os.getenv("BASIC_MEMORY_HOME")
            else {}
        ),
        description="Mapping of project names to their ProjectEntry configuration",
    )
    default_project: Optional[str] = Field(
        default=None,
        description=(
            "Name of the project to use when a call omits one. Only a value the user "
            "configured locally is honored; nothing is selected automatically, and null "
            "means a call without a project fails with a project selection error."
        ),
    )

    @field_validator("default_project", mode="before")
    @classmethod
    def _normalize_blank_default_project(cls, value: Any) -> Any:
        """Read a blank default as "no default" rather than an unaddressable name."""
        # Trigger: default_project is an empty or whitespace-only string.
        # Why: a blank value can never name a project, and leaving it in place would
        #      surface as a lookup miss instead of an honest "no default configured".
        # Outcome: blank loads as None; a non-blank stale name is left untouched.
        if isinstance(value, str) and not value.strip():
            return None
        return value

    # overridden by ~/.basic-memory/config.json
    log_level: str = "INFO"

    # Optional Logfire telemetry (disabled by default)
    logfire_enabled: bool = Field(
        default=False,
        description="Enable Logfire instrumentation for local development or managed deployments.",
    )
    logfire_send_to_logfire: bool = Field(
        default=False,
        description="When true, allow Logfire to export telemetry to the configured backend.",
    )
    logfire_service_name: str = Field(
        default="basic-memory",
        description="Base service name used when constructing entrypoint-specific Logfire service names.",
    )
    logfire_environment: str | None = Field(
        default=None,
        description="Optional override for Logfire environment. Defaults to env when unset.",
    )

    # Database configuration
    database_backend: DatabaseBackend = Field(
        default=DatabaseBackend.SQLITE,
        description="Database backend to use (sqlite or postgres)",
    )

    database_url: Optional[str] = Field(
        default=None,
        description="Database connection URL. For Postgres, use postgresql+asyncpg://user:pass@host:port/db. If not set, SQLite will use default path.",
    )

    redis_url: Optional[str] = Field(
        default=None,
        description="Optional Redis URL for standalone MCP read caching. Bare hostnames are accepted.",
    )
    redis_max_connections: int = Field(
        default=20,
        description="Maximum Redis connections used by standalone MCP read caching.",
        gt=0,
    )

    note_write_lock_timeout_seconds: NoteWriteLockTimeoutSeconds = Field(
        default=DEFAULT_NOTE_WRITE_LOCK_TIMEOUT_SECONDS,
        description=(
            "Seconds an accepted note write waits on a PostgreSQL lock before it fails "
            "with a retryable 503 instead of waiting for a client timeout. 0 turns the "
            "limit off. SQLite ignores it."
        ),
    )

    # Semantic search configuration
    semantic_vector_index: Literal["pgvector", "milvus"] = Field(
        default="pgvector",
        description=(
            "Semantic vector index backend for Postgres deployments. Use 'pgvector' or "
            "'milvus' through the optional basic-memory[milvus] extra. SQLite continues "
            "to use sqlite-vec."
        ),
    )
    milvus_uri: str | None = Field(
        default=None,
        description=(
            "Milvus, Milvus Lite, or Zilliz Cloud connection URI used when "
            "semantic_vector_index='milvus'."
        ),
    )
    milvus_token: str | None = Field(
        default=None,
        description="Optional Milvus or Zilliz Cloud authentication token.",
    )
    milvus_timeout_seconds: float = Field(
        default=30.0,
        description="Maximum seconds allowed for each Milvus or Zilliz client operation.",
        gt=0,
        allow_inf_nan=False,
    )
    milvus_collection_prefix: str = Field(
        default="basic_memory",
        description="Prefix for project-isolated Milvus collections.",
        min_length=1,
        max_length=128,
    )
    milvus_database: str = Field(
        default="default",
        description="Milvus database name.",
        min_length=1,
    )
    semantic_embedding_provider: str = Field(
        default="fastembed",
        description="Embedding provider for local semantic indexing/search.",
    )
    semantic_embedding_model: str = Field(
        default=DEFAULT_FASTEMBED_EMBEDDING_MODEL,
        description="Embedding model identifier used by the local provider.",
    )
    semantic_embedding_api_base: str | None = Field(
        default=None,
        description=(
            "Optional custom API base URL for the openai or litellm embedding "
            "provider. Use this for OpenAI-compatible local or self-hosted "
            "embedding servers (llama.cpp, vLLM, TEI, LM Studio, Ollama)."
        ),
    )
    semantic_embedding_api_key: str | None = Field(
        default=None,
        description=(
            "Optional API key passed directly to the openai or litellm embedding "
            "provider. When unset, the openai provider falls back to OPENAI_API_KEY "
            "and litellm resolves provider credential environment variables."
        ),
    )
    semantic_embedding_dimensions: int | None = Field(
        default=None,
        description=(
            "Embedding vector dimensions. Uses provider defaults when unset "
            "(384 for FastEmbed, 1536 for OpenAI and LiteLLM OpenAI default); "
            "required for custom LiteLLM models."
        ),
    )
    semantic_embedding_forward_dimensions: bool | None = Field(
        default=None,
        description=(
            "LiteLLM-only override for sending semantic_embedding_dimensions as a "
            "provider-side output-size request parameter. When unset, Basic Memory "
            "auto-detects model strings such as text-embedding-3."
        ),
    )
    # Trigger: full local rebuilds spend most of their time waiting behind shared
    # embed flushes, not constructing vectors themselves, whereas remote HTTP APIs
    # pay per-request round-trip overhead.
    # Why: smaller FastEmbed batches (2) cut local ONNX queue wait far more than
    # they increase write overhead (#731), while remote providers (OpenAI, LiteLLM)
    # need larger batches (64) to avoid 32x request amplification (#2156).
    # Outcome: leave the raw config field None by default and resolve the
    # provider-appropriate batch size at runtime unless explicitly overridden.
    semantic_embedding_batch_size: int | None = Field(
        default=None,
        description=(
            "Batch size for embedding generation. Uses provider defaults when unset "
            "(2 for FastEmbed, 64 for OpenAI and LiteLLM)."
        ),
        gt=0,
    )
    semantic_embedding_request_concurrency: int = Field(
        default=4,
        description="Maximum number of concurrent provider requests for batched embedding generation when the active provider supports request-level concurrency.",
        gt=0,
    )
    semantic_embedding_timeout: float = Field(
        default=30.0,
        description="Maximum seconds allowed for each OpenAI or LiteLLM embedding request. "
        "FastEmbed runs locally and ignores this setting.",
        gt=0,
    )
    semantic_embedding_document_input_type: str | None = Field(
        default=None,
        description=(
            "Optional LiteLLM input_type for indexed document/passages. "
            "Use with asymmetric embedding models such as Cohere or NVIDIA retrieval models."
        ),
    )
    semantic_embedding_query_input_type: str | None = Field(
        default=None,
        description=(
            "Optional LiteLLM input_type for search queries. "
            "Use with asymmetric embedding models such as Cohere or NVIDIA retrieval models."
        ),
    )
    semantic_embedding_document_prefix: str | None = Field(
        default=None,
        description=(
            "Optional literal text prefix prepended to indexed document chunks before "
            "embedding. Use with prefix-sensitive asymmetric embedding models."
        ),
    )
    semantic_embedding_query_prefix: str | None = Field(
        default=None,
        description=(
            "Optional literal text prefix prepended to search queries before embedding. "
            "Use with prefix-sensitive asymmetric embedding models."
        ),
    )
    semantic_embedding_sync_batch_size: int | None = Field(
        default=None,
        description=(
            "Batch size for vector sync orchestration flushes. Uses provider defaults "
            "when unset (2 for FastEmbed, 64 for OpenAI and LiteLLM)."
        ),
        gt=0,
    )
    semantic_postgres_prepare_concurrency: int = Field(
        default=4,
        description="Number of Postgres entity prepare tasks to run concurrently during vector sync. Postgres only; keep this low to avoid overdriving the database connection pool.",
        gt=0,
        le=16,
    )
    semantic_embedding_cache_dir: str | None = Field(
        default=None,
        description=(
            "Optional override for the FastEmbed model cache directory. "
            "When unset, Basic Memory resolves this at runtime to "
            "<basic-memory data dir>/fastembed_cache (or FASTEMBED_CACHE_PATH "
            "when that env var is set) so the model persists across runs "
            "without hardcoding a path into config.json."
        ),
    )
    semantic_embedding_threads: int | None = Field(
        default=None,
        description="Optional FastEmbed runtime thread count override.",
        gt=0,
    )
    semantic_embedding_parallel: int | None = Field(
        default=None,
        description="Optional FastEmbed embed() parallelism override.",
        gt=0,
    )
    import_upload_max_bytes: int = Field(
        default=100 * 1024 * 1024,
        description="Maximum uploaded JSON export size accepted by API import endpoints.",
        gt=0,
    )
    semantic_vector_k: int = Field(
        default=100,
        description="Vector candidate count for vector and hybrid retrieval.",
        gt=0,
    )
    semantic_min_similarity: float = Field(
        default=DEFAULT_SEMANTIC_MIN_SIMILARITY,
        description="Minimum similarity score for vector search results. Results below this threshold are filtered out. 0.0 disables filtering. When unset, a model with a calibrated floor uses that floor instead.",
        ge=0.0,
        le=1.0,
    )
    default_search_type: Literal["text", "vector", "hybrid"] | None = Field(
        default=None,
        description="Default search mode for bm_search when not specified per-query. "
        "Valid values: text, vector, hybrid. "
        "When unset, defaults to 'hybrid' if semantic search is enabled, otherwise 'text'.",
    )

    # Reranker configuration (cross-encoder rescoring of the top vector/hybrid candidates)
    reranker_enabled: bool = Field(
        default=False,
        description="Enable cross-encoder reranking of vector/hybrid search candidates. "
        "Off by default: adds latency and a first-run model download. Requires semantic search.",
    )
    reranker_provider: str = Field(
        default="fastembed",
        description="Reranker provider: 'fastembed' (local ONNX cross-encoder) or 'litellm' "
        "(Cohere/Jina/Voyage/etc. via API), or 'jev' (multilingual hybrid via Pydantic Gateway).",
    )
    reranker_model: str = Field(
        default=DEFAULT_FASTEMBED_RERANK_MODEL,
        description="Reranker model identifier. For litellm use the 'provider/model' form, "
        "e.g. 'cohere/rerank-v3.5'.",
    )
    reranker_max_document_chars: int = Field(
        default=2000,
        description="Max characters of each candidate's text passed to the cross-encoder. "
        "The default of 2000 bounds worst-case rerank latency on very long documents with no "
        "measured quality loss (issue #1234 LoCoMo sweep: caps >= 2000 score identically to "
        "unbounded); the most-relevant matched chunk leads the text, so the retained prefix "
        "carries the signal. 0 sends the full matched text — the model still truncates to its "
        "own token limit. To reduce rerank latency generally, lower reranker_candidates; the "
        "cap only matters for long documents.",
        ge=0,
    )
    reranker_timeout: float = Field(
        default=30.0,
        description="Maximum seconds allowed for each LiteLLM rerank request. "
        "FastEmbed runs locally and ignores this setting.",
        gt=0,
    )
    reranker_api_base: str | None = Field(
        default=None,
        description="Optional custom API base URL for the litellm reranker provider "
        "(self-hosted OpenAI-compatible rerank endpoints).",
    )
    reranker_api_key: str | None = Field(
        default=None,
        description="Optional API key passed to the litellm reranker provider. When unset, "
        "litellm resolves credentials from provider environment variables.",
    )
    reranker_candidates: int = Field(
        default=20,
        description="Number of top retrieval candidates to rescore with the reranker before "
        "returning the requested page. Larger widens recall at the cost of latency.",
        gt=0,
    )

    # Database connection pool configuration (Postgres only)
    db_pool_size: int = Field(
        default=20,
        description="Number of connections to keep in the pool (Postgres only)",
        gt=0,
    )
    db_pool_overflow: int = Field(
        default=40,
        description="Max additional connections beyond pool_size under load (Postgres only)",
        gt=0,
    )
    db_pool_recycle: int = Field(
        default=180,
        description="Recycle connections after N seconds to prevent stale connections. Default 180s works well with Neon's ~5 minute scale-to-zero (Postgres only)",
        gt=0,
    )

    # Background materialization (local runtime)
    materialization_workers: int = Field(
        default=4,
        description="Number of in-process workers that materialize accepted note "
        "writes (write the markdown file + index it) off the accept path. Bounds "
        "concurrent materializations so they don't contend en masse for the DB "
        "writer under high write load (local runtime; cloud uses queue workers).",
        gt=0,
    )

    # SQLite tuning. The index DB is a cache rebuildable from the markdown files
    # (the source of truth), so durability *could* be traded for throughput — but
    # benchmarks showed OFF buys nothing over the NORMAL default (WAL + NORMAL
    # already skips the per-commit fsync), so the safe default stays.
    sqlite_synchronous: Literal["OFF", "NORMAL", "FULL", "EXTRA"] = Field(
        default="NORMAL",
        description="SQLite `PRAGMA synchronous`. Default NORMAL — safe with WAL "
        "(survives app crashes; only an OS crash/power loss can lose the last "
        "transactions). OFF showed no measurable write-throughput gain in "
        "benchmarks (WAL+NORMAL already avoids the per-commit fsync), so it is only "
        "worth setting for callers that knowingly trade durability — the index DB "
        "rebuilds from the markdown files via sync — e.g. a one-off bulk import.",
    )
    sqlite_mmap_size: int = Field(
        default=268435456,  # 256 MB
        description="SQLite `PRAGMA mmap_size` in bytes (0 disables memory-mapped "
        "I/O). Speeds reads — including the lookups inside writes (link/permalink "
        "resolution, FTS).",
        ge=0,
    )
    sqlite_wal_autocheckpoint: int = Field(
        default=1000,
        description="SQLite `PRAGMA wal_autocheckpoint` in pages (0 disables "
        "automatic checkpoints). Higher values checkpoint less often, reducing "
        "writer stalls under sustained bursts at the cost of a larger WAL.",
        ge=0,
    )
    sqlite_page_size: int = Field(
        default=4096,
        description="SQLite `PRAGMA page_size` in bytes (power of two, 512-65536). "
        "Only takes effect on a freshly created database (or after VACUUM).",
        ge=512,
        le=65536,
    )
    sqlite_secure_delete: bool = Field(
        default=False,
        description="Zero deleted note text out of the local SQLite index file "
        "(#2405). When True, every connection runs `PRAGMA secure_delete=ON` and "
        "each batch of note deletions is followed by one FTS5 'optimize' merge "
        "plus a TRUNCATE WAL checkpoint, so deleted text does not stay readable "
        "in the memory.db/-wal bytes. Text deleted before enabling stays in the "
        "file until `bm reset --reindex` rebuilds it. Text removed by editing a "
        "note stays in the file until the next delete or `bm reset --reindex`.",
    )

    # Watch service configuration
    index_delay: int = Field(
        default=1000, description="Milliseconds to wait after changes before indexing", gt=0
    )

    watch_project_reload_interval: int = Field(
        default=300,
        description="Seconds between reloading project list in watch service. Higher values reduce CPU usage by minimizing watcher restarts. Default 300s (5 min) balances efficiency with responsiveness to new projects.",
        gt=0,
    )

    # update permalinks on move
    update_permalinks_on_move: bool = Field(
        default=False,
        description="Whether to update permalinks when files are moved or renamed. default (False)",
    )

    index_changes: bool = Field(
        default=True,
        description="Whether to index local file changes in real time. default (True)",
    )
    index_batch_size: int = Field(
        default=32,
        description="Maximum number of changed files to load into one indexing batch.",
        gt=0,
    )
    index_batch_max_bytes: int = Field(
        default=8 * 1024 * 1024,
        description="Maximum total bytes to load into one indexing batch. Large files still run as single-file batches.",
        gt=0,
    )
    index_parse_max_concurrent: int = Field(
        default=8,
        description="Maximum number of markdown parse tasks to run concurrently inside one indexing batch.",
        gt=0,
    )
    index_entity_max_concurrent: int = Field(
        default=4,
        description="Maximum number of entity create/update tasks to run concurrently inside one indexing batch.",
        gt=0,
    )
    index_metadata_update_max_concurrent: int = Field(
        default=4,
        description="Maximum number of metadata/search refresh tasks to run concurrently inside one indexing batch.",
        gt=0,
    )

    # Spelled as a bare Literal rather than the `DateOrder` alias so `bm config set`
    # keeps discovering it: CONFIGURABLE_FIELDS reads model_fields annotations, and a
    # PEP 695 alias arrives there unresolved. `temporal.DateOrder` is the same union,
    # and a test pins the two together.
    date_order: Literal["YMD", "DMY", "MDY"] = Field(
        default="YMD",
        description="Component order used to read an ambiguous slash-formatted date in an authored temporal qualifier (e.g. '@10/07/2026'). YMD and DMY read that as 10 July 2026, MDY as 7 October 2026. ISO dates like '2026-07-10' are never re-guessed.",
    )

    kebab_filenames: bool = Field(
        default=False,
        description="Format for generated filenames. False preserves spaces and special chars, True converts them to hyphens for consistency with permalinks",
    )

    write_note_overwrite_default: bool = Field(
        default=False,
        description=(
            "Default value for bm_write's overwrite parameter. "
            "When False (default), bm_write errors if note already exists. "
            "Set to True to restore pre-v0.20 upsert behavior. "
            "Env: BASIC_MEMORY_WRITE_NOTE_OVERWRITE_DEFAULT"
        ),
    )

    require_note_checksum: bool = Field(
        default=False,
        description=(
            "Require a caller-supplied expected_checksum for edits, replacements, "
            "single-note moves and deletes of existing notes. Creates need none. "
            "Env: BASIC_MEMORY_REQUIRE_NOTE_CHECKSUM"
        ),
    )

    mcp_events_poll_interval_ms: int = Field(
        default=5000,
        ge=1000,
        description=(
            "How long MCP Events clients that poll note.changed wait between polls, in "
            "milliseconds. Push clients get each event as it is written. "
            "Env: BASIC_MEMORY_MCP_EVENTS_POLL_INTERVAL_MS"
        ),
    )

    mcp_events_redis_url: Optional[str] = Field(
        default=None,
        description=(
            "Keep the MCP Events log in Redis (a stream per event type) instead of in "
            "this process's memory. Every process pointed at the same Redis shares one "
            "log, and subscription cursors survive restarts. Needs the redis extra. "
            "Env: BASIC_MEMORY_MCP_EVENTS_REDIS_URL"
        ),
    )

    mcp_events_max_events: int = Field(
        default=10_000,
        ge=1,
        description=(
            "How many recent events the MCP Events log keeps, across all projects. A "
            "client away for longer resumes with truncated=true and catches up with "
            "bm_changes. Env: BASIC_MEMORY_MCP_EVENTS_MAX_EVENTS"
        ),
    )

    mcp_events_webhooks: bool = Field(
        default=False,
        description=(
            "Offer webhook delivery (events/subscribe) for MCP Events. Off by default. "
            "Webhook subscriptions need an MCP auth provider, and this server keeps them "
            "in memory. Env: BASIC_MEMORY_MCP_EVENTS_WEBHOOKS"
        ),
    )

    enable_posix_tools: bool = Field(
        default=True,
        description=(
            "Deprecated no-op retained so existing configurations continue to load. "
            "Legacy POSIX MCP registrations were removed; this cannot restore them. "
            "Env: BASIC_MEMORY_ENABLE_POSIX_TOOLS"
        ),
    )

    enable_project_delete: bool = Field(
        default=False,
        description=(
            "Offer the bm_project_delete tool to MCP clients. Off by default, so an "
            "assistant cannot remove a project unless you turn this on. "
            "Env: BASIC_MEMORY_ENABLE_PROJECT_DELETE"
        ),
    )

    read_only: bool = Field(
        default=False,
        description=(
            "Offer only the tools annotated readOnlyHint: true, hiding writes such as "
            "bm_write, bm_edit, bm_move, bm_delete and bm_project_create. Indexing keeps "
            "running, so notes written on disk still appear in search. Because indexing "
            "keeps running, a read-only instance can still write to disk: the indexer "
            "stamps permalink: frontmatter during sync, and it starts its own file watcher "
            "and startup scan. When several MCP clients share one vault and only one of "
            "them should write, also set BASIC_MEMORY_INDEX_CHANGES=false on the read-only "
            "ones so only the primary client indexes. "
            "Env: BASIC_MEMORY_READ_ONLY"
        ),
    )

    cli_output_style: Literal["rich", "plain"] = Field(
        default="rich",
        description=(
            "Default human-readable output style for interactive `bm tool` commands "
            "(search, read, context, recent) when stdout is a TTY. "
            "'rich' (default) renders colored Panel/Table/Tree/Markdown output; "
            "'plain' renders undecorated greppable text with no ANSI colors or box-drawing. "
            "Overridden per-invocation by --json (raw JSON) or --plain (forces plain). "
            "Env: BASIC_MEMORY_CLI_OUTPUT_STYLE"
        ),
    )

    ensure_frontmatter_on_sync: bool = Field(
        default=True,
        description="Ensure markdown files have complete frontmatter during sync by adding derived title and type when missing. Canonical permalinks are always added.",
    )

    permalinks_include_project: bool = Field(
        default=True,
        description="When True, generated permalinks are prefixed with the project slug (e.g., 'specs/search'). Existing permalinks remain unchanged unless explicitly updated.",
    )

    skip_initialization_sync: bool = Field(
        default=False,
        description="Skip expensive initialization synchronization. Useful for cloud/stateless deployments where project reconciliation is not needed.",
    )

    # Project path constraints
    project_root: Optional[str] = Field(
        default=None,
        description="If set, all projects must be created underneath this directory. Paths will be sanitized and constrained to this root. If not set, projects can be created anywhere (default behavior).",
    )

    # Cloud configuration
    cloud_client_id: str = Field(
        default="client_01K6KWQPW6J1M8VV7R3TZP5A6M",
        description="OAuth client ID for Basic Memory Cloud",
    )

    cloud_domain: str = Field(
        default="https://eloquent-lotus-05.authkit.app",
        description="AuthKit domain for Basic Memory Cloud",
    )

    cloud_host: str = Field(
        default_factory=lambda: os.getenv(
            "BASIC_MEMORY_CLOUD_HOST", "https://cloud.basicmemory.com"
        ),
        description="Basic Memory Cloud host URL",
    )

    cloud_promo_opt_out: bool = Field(
        default=False,
        description="Disable CLI cloud promo messages when true.",
    )

    cloud_promo_first_run_shown: bool = Field(
        default=False,
        description="Tracks whether the first-run cloud promo message has been shown.",
    )

    cloud_promo_last_version_shown: Optional[str] = Field(
        default=None,
        description="Most recent cloud promo version shown in CLI.",
    )

    auto_update: bool = Field(
        default=True,
        description="Enable automatic CLI update checks and installs when supported.",
    )

    update_check_interval: int = Field(
        default=86400,
        description="Seconds between automatic update checks.",
        gt=0,
    )

    auto_update_last_checked_at: Optional[datetime] = Field(
        default=None,
        description="Timestamp of the last attempted automatic update check.",
    )

    cloud_api_key: Optional[str] = Field(
        default=None,
        description="API key for cloud access (bmc_ prefixed). Account-level, not per-project.",
    )

    default_workspace: Optional[str] = Field(
        default=None,
        description="Default cloud workspace tenant_id. Set by 'bm cloud workspace set-default'.",
    )

    # Legacy config keys / env vars mapped to their renamed fields.
    _LEGACY_SYNC_FIELDS: ClassVar[dict[str, str]] = {
        "index_changes": "sync_changes",
        "index_delay": "sync_delay",
    }

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_sync_fields(cls, data: Any) -> Any:
        """Honor legacy ``sync_changes``/``sync_delay`` after their rename to
        ``index_changes``/``index_delay``.

        Existing configs that set ``"sync_changes": false`` (disable realtime
        indexing) or a custom ``"sync_delay"`` debounce must keep that behavior
        across the rename. ``extra="ignore"`` would otherwise drop the unknown
        keys and fall back to the new defaults (True / 1000ms), silently
        restarting the watcher or speeding up indexing for users who tuned it.
        The new field takes precedence when both are present.

        Both surfaces must migrate: config.json ships the legacy *dict keys*,
        while env-var users set ``BASIC_MEMORY_SYNC_CHANGES`` /
        ``BASIC_MEMORY_SYNC_DELAY``. pydantic-settings ignores those env vars
        (they aren't model fields), and ConfigManager's env-merge loop only
        probes ``BASIC_MEMORY_{new field}`` — so without this the env-var
        rename is silently dropped. Env overrides the legacy file key to match
        normal env > file precedence; the new field name always wins.
        """
        return migrate_legacy_sync_fields(
            data,
            legacy_fields=cls._LEGACY_SYNC_FIELDS,
            env_prefix=str(cls.model_config["env_prefix"]),
        )

    @model_validator(mode="before")
    @classmethod
    def migrate_legacy_projects(cls, data: Any) -> Any:
        """Migrate old-format config (Dict[str, str]) to new ProjectEntry format.

        Old format stored projects as three separate dicts:
          projects:      {"name": "/path"}
          project_modes: {"name": "cloud"}
          cloud_projects: {"name": {"local_path": "...", ...}}

        New format unifies them into:
          projects: {"name": {"path": "/path", "mode": "cloud", ...}}

        Also removes stale keys (default_project_mode, permalinks_include_project)
        that are no longer part of the config model.
        """
        return migrate_legacy_projects(data)

    @property
    def is_test_env(self) -> bool:
        """Check if running in a test environment.

        Returns True if any of:
        - env field is set to "test"
        - BASIC_MEMORY_ENV environment variable is "test"
        - PYTEST_CURRENT_TEST environment variable is set (pytest is running)

        Used to disable features like file watchers during tests.
        """
        return (
            self.env == "test"
            or os.getenv("BASIC_MEMORY_ENV", "").lower() == "test"
            or os.getenv("PYTEST_CURRENT_TEST") is not None
        )

    @property
    def cloud_mode(self) -> bool:
        """Whether this process runs as a cloud deployment.

        In-repo cloud containers build BasicMemoryConfig via ConfigManager (not
        for_cloud_tenant), so they signal cloud mode through the environment
        rather than skip_initialization_sync. Mirrors the detection in setup_logging.
        """
        return os.getenv("BASIC_MEMORY_CLOUD_MODE", "").lower() in ("1", "true")

    @property
    def skip_local_initialization(self) -> bool:
        """Whether to skip local project seeding / reconciliation / path creation.

        True for any cloud or stateless deployment: for_cloud_tenant sets
        skip_initialization_sync, while in-repo cloud containers set
        BASIC_MEMORY_CLOUD_MODE. A LOCAL Postgres install matches neither, so it
        still initializes like SQLite. Gating these paths on the Postgres *backend*
        caught local Postgres (wrong); gating only on skip_initialization_sync
        missed BASIC_MEMORY_CLOUD_MODE deployments, letting reconcile delete tenant
        project rows (also wrong).
        """
        return self.skip_initialization_sync or self.cloud_mode

    def project_entry(self, project_name: str) -> Optional["ProjectEntry"]:
        """Return the config entry for a project, matched by name or by permalink.

        Startup reconciliation rewrites config keys to permalinks while the
        database keeps the display name, so `My Research` is stored under
        `my-research`. Every lookup by a project's name goes through here so
        the two spellings cannot disagree (#1624).
        """
        entry = self.projects.get(project_name)
        if entry is not None:
            return entry
        project_permalink = generate_permalink(project_name)
        for configured_name, configured_entry in self.projects.items():
            if generate_permalink(configured_name) == project_permalink:
                return configured_entry
        return None

    def get_project_mode(self, project_name: str) -> ProjectMode:
        """Get the routing mode for a project.

        Returns the per-project mode if set.
        Unknown projects (not in local config) default to CLOUD —
        local projects are always registered in config.
        """
        entry = self.project_entry(project_name)
        return entry.mode if entry else ProjectMode.CLOUD

    def is_locally_syncable(self, project_name: str, project_path: str) -> bool:
        """Whether a project should be synced/watched on the local filesystem.

        Both conditions are required (issue #949):

          * The project is present in config. Config is the source of truth, so a
            stale database row that was removed from config — but whose deletion
            has not yet been reconciled, or whose reconciliation failed — must
            not be synced even though it still has a real directory on disk.
          * Its path is absolute. An empty or relative path resolves against the
            process cwd, so syncing it would adopt whatever directory the server
            was launched from as the project root and mutate unrelated files.

        Cloud-only projects (empty/slug path) and cloud projects with a real
        local bisync copy (absolute path) are handled correctly by these two
        conditions, so no separate mode check is needed.
        """
        entry = self.project_entry(project_name)
        return entry is not None and Path(project_path).is_absolute()

    def set_project_mode(self, project_name: str, mode: ProjectMode) -> None:
        """Set the routing mode for a project.

        Creates a minimal ProjectEntry if the project doesn't already exist,
        preserving backward compatibility with code that sets mode before
        adding a full project entry.
        """
        if project_name in self.projects:
            self.projects[project_name].mode = mode
        else:
            self.projects[project_name] = ProjectEntry(path="", mode=mode)

    @classmethod
    def for_cloud_tenant(
        cls,
        database_url: str,
        projects: Optional[Dict[str, "ProjectEntry"]] = None,
        *,
        semantic_embedding_model: str | None = None,
        semantic_embedding_dimensions: int | None = None,
        semantic_embedding_query_prefix: str | None = None,
        semantic_embedding_document_prefix: str | None = None,
    ) -> "BasicMemoryConfig":
        """Create config for cloud tenant - no config.json, database is source of truth.

        This factory method creates a BasicMemoryConfig suitable for cloud deployments
        where:
        - Database is Postgres (Neon), not SQLite
        - Projects are discovered from the database, not config file
        - Path validation is skipped (no local filesystem in cloud)
        - Initialization sync is skipped (stateless deployment)

        Args:
            database_url: Postgres connection URL for tenant database
            projects: Optional project mapping (usually empty, discovered from DB)
            semantic_embedding_model: Embedding model for this tenant, overriding the
                environment default
            semantic_embedding_dimensions: Fixed vector dimensions for that model
            semantic_embedding_query_prefix: Literal text prefixed to embedded queries
            semantic_embedding_document_prefix: Literal text prefixed to embedded documents

        Returns:
            BasicMemoryConfig configured for cloud mode
        """
        # Trigger: a caller passes embedding settings explicitly (a tenant whose model
        # differs from the environment default).
        # Why: ``None`` means "keep the environment/default value", so only supplied
        # arguments may appear in the overrides; passing ``None`` through would clobber
        # the environment default with ``None``.
        # Outcome: exactly the requested fields change, and every other field resolves
        # as it did before this parameter existed.
        overrides: Dict[str, Any] = {}
        if semantic_embedding_model is not None:
            overrides["semantic_embedding_model"] = semantic_embedding_model
        if semantic_embedding_dimensions is not None:
            overrides["semantic_embedding_dimensions"] = semantic_embedding_dimensions
        if semantic_embedding_query_prefix is not None:
            overrides["semantic_embedding_query_prefix"] = semantic_embedding_query_prefix
        if semantic_embedding_document_prefix is not None:
            overrides["semantic_embedding_document_prefix"] = semantic_embedding_document_prefix
        return cls(
            database_backend=DatabaseBackend.POSTGRES,
            database_url=database_url,
            projects=projects or {},
            skip_initialization_sync=True,
            **overrides,
        )

    model_config = SettingsConfigDict(
        env_prefix="BASIC_MEMORY_",
        extra="ignore",
    )

    def get_project_path(self, project_name: Optional[str] = None) -> Path:  # pragma: no cover
        """Get the path for a specific project or the default project."""
        name = project_name or self.default_project

        if name not in self.projects:
            raise ValueError(f"Project '{name}' not found in configuration")

        return Path(self.projects[name].path)

    @override
    def model_post_init(self, __context: Any) -> None:
        """Ensure configuration is valid after initialization.

        No default project is ever chosen here: the preference is opt-in and
        local, so an unconfigured config simply has none.
        """
        # Skip default-project seeding only for cloud/stateless deployments, where
        # projects are discovered from the database per tenant. See
        # skip_local_initialization for why this is not gated on the Postgres
        # backend (caught local Postgres) nor on skip_initialization_sync alone
        # (missed BASIC_MEMORY_CLOUD_MODE deployments).
        if self.skip_local_initialization:
            return

    @property
    def app_database_path(self) -> Path:
        """Get the path to the app-level database.

        This is the single database that will store all knowledge data
        across all projects.

        Uses BASIC_MEMORY_CONFIG_DIR when set so each process/worktree can
        isolate both config and database state.
        """
        database_path = self.data_dir_path / APP_DATABASE_NAME
        if not database_path.exists():  # pragma: no cover
            database_path.parent.mkdir(parents=True, exist_ok=True)
            database_path.touch()
        return database_path

    @property
    def database_path(self) -> Path:
        """Get SQLite database path.

        Rreturns the app-level database path
        for backward compatibility in the codebase.
        """

        # Load the app-level database path from the global config
        from basic_memory.config import ConfigManager

        config_manager = ConfigManager()
        config = config_manager.load_config()  # pragma: no cover
        return config.app_database_path  # pragma: no cover

    @property
    def project_list(self) -> List[ProjectConfig]:  # pragma: no cover
        """Get all configured projects as ProjectConfig objects."""
        return [
            ProjectConfig(name=name, home=Path(entry.path), mode=entry.mode)
            for name, entry in self.projects.items()
        ]

    @model_validator(mode="after")
    def validate_reranker_config(self) -> "BasicMemoryConfig":
        """Fail fast on reranker configs that cannot work.

        - FastEmbed exposes a finite registered model catalog, so reject typos while
          loading config instead of deferring them to the first search request.
        - The default model is a local fastembed cross-encoder that litellm cannot
          route, so the litellm provider needs an explicit provider/model model id.
        """
        if not self.reranker_enabled:
            return self
        provider = self.reranker_provider.strip().lower()
        if provider not in {"fastembed", "litellm", "jev"}:
            raise ValueError("reranker_provider must be one of: fastembed, litellm, jev")
        model = self.reranker_model.strip()
        if not model:
            raise ValueError("reranker_model must not be blank when reranker_enabled=True")
        self.reranker_provider = provider
        self.reranker_model = model
        if provider == "jev":
            if model != "jev-latest":
                raise ValueError("Set reranker_model='jev-latest' for Jev")
            if self.reranker_api_base or self.reranker_api_key:
                raise ValueError("Jev uses the jev Gateway route and PYDANTIC_AI_GATEWAY_API_KEY")
        if provider == "fastembed":
            try:
                from fastembed.rerank.cross_encoder import TextCrossEncoder
            except ImportError as exc:
                raise ValueError(
                    "reranker_provider='fastembed' requires the fastembed package. "
                    "Install/update basic-memory to include semantic dependencies."
                ) from exc

            supported_models = {
                entry["model"] for entry in TextCrossEncoder.list_supported_models()
            }
            if model not in supported_models:
                supported_names = ", ".join(sorted(supported_models))
                raise ValueError(
                    f"Unsupported FastEmbed reranker model {model!r}. "
                    f"Supported models: {supported_names}"
                )
        if provider == "litellm" and model == DEFAULT_FASTEMBED_RERANK_MODEL:
            raise ValueError(
                "reranker_provider='litellm' requires an explicit reranker_model in "
                "'provider/model' form (e.g. 'cohere/rerank-v3.5'); the default "
                f"{DEFAULT_FASTEMBED_RERANK_MODEL!r} is a local fastembed model "
                "litellm cannot route."
            )
        if provider == "litellm":
            provider_name, separator, model_name = model.partition("/")
            if not separator or not provider_name or not model_name:
                raise ValueError(
                    "reranker_provider='litellm' requires an explicit reranker_model in "
                    "'provider/model' form (e.g. 'cohere/rerank-v3.5')."
                )
        return self

    @model_validator(mode="after")
    def ensure_project_paths_exists(self) -> "BasicMemoryConfig":  # pragma: no cover
        """Ensure project paths exist.

        Skips path creation for cloud/stateless deployments, whose tenants don't
        use local filesystem paths. A local Postgres install still needs its
        project directories created like SQLite, so gate on
        skip_local_initialization, not the backend — otherwise the seeded default's
        directory is never created and the sync/watch path hits a non-existent
        directory.
        """
        if self.skip_local_initialization:
            return self

        for name, entry in self.projects.items():
            path = Path(entry.path)
            # Skip cloud-only projects whose path is a slug, not a local directory
            if not path.is_absolute():
                continue
            if not path.exists():
                try:
                    # Another process (a second server, an xdist worker) can create the
                    # path between the exists() check and here.
                    path.mkdir(parents=True, exist_ok=True)
                except Exception as e:
                    logger.error(f"Failed to create project path: {e}")
                    raise e
        return self

    @property
    def data_dir_path(self) -> Path:
        """Get app state directory for config and default SQLite database."""
        return resolve_data_dir()

    def _default_provider_embedding_batch_size(self) -> int:
        provider_name = self.semantic_embedding_provider.strip().lower()
        if provider_name == "fastembed":
            return DEFAULT_FASTEMBED_EMBEDDING_BATCH_SIZE
        return DEFAULT_REMOTE_EMBEDDING_BATCH_SIZE

    def resolved_embedding_batch_size(self) -> int:
        """Return the effective embedding batch size for the configured provider."""
        if self.semantic_embedding_batch_size is not None:
            return self.semantic_embedding_batch_size
        return self._default_provider_embedding_batch_size()

    def resolved_embedding_sync_batch_size(self) -> int:
        """Return the effective vector sync flush batch size for the configured provider."""
        if self.semantic_embedding_sync_batch_size is not None:
            return self.semantic_embedding_sync_batch_size
        return self._default_provider_embedding_batch_size()

    def resolved_semantic_min_similarity(self) -> float:
        """Return the vector similarity floor this config's embedding model implies.

        ``DEFAULT_SEMANTIC_MIN_SIMILARITY`` was measured on the default model, and
        another model's scores sit on a different scale, so a model with a
        calibrated floor gets that floor. A per-query ``query.min_similarity``
        still wins over this value: ``SearchService.prepare_query`` applies it.
        """
        # Trigger: the configured floor differs from the default, whether it came from
        # a constructor argument, config.json, or an assignment after construction.
        # Why: an explicit floor is the user's measurement of their own model and must
        # never be overridden. Presence in model_fields_set cannot mean "explicit" here:
        # every save writes the full dump, so a loaded config always carries the field
        # even when the user never chose a value.
        # Outcome: the configured value applies unchanged.
        if self.semantic_min_similarity != DEFAULT_SEMANTIC_MIN_SIMILARITY:
            return self.semantic_min_similarity
        if self.semantic_embedding_provider.strip().lower() != "fastembed":
            return self.semantic_min_similarity
        return MIN_SIMILARITY_BY_MODEL.get(
            normalized_embedding_model_name(self.semantic_embedding_model),
            self.semantic_min_similarity,
        )


def bootstrap_default_project(config: BasicMemoryConfig) -> None:
    """Seed the ``main`` project into a config that has no projects at all.

    A first run needs somewhere to write notes, so ``main`` is created from
    BASIC_MEMORY_HOME (or ``~/basic-memory``). This is deliberately not part of
    ``model_post_init``: doing it there would resurrect ``main`` on the next load
    after a person deleted their last project. Only the no-config-file bootstrap
    in ``ConfigManager.load_config`` seeds it, and the seeded config carries no
    default project.
    """
    if config.projects:
        return
    config.projects["main"] = ProjectEntry(
        path=str(Path(os.getenv("BASIC_MEMORY_HOME", Path.home() / "basic-memory")))
    )
