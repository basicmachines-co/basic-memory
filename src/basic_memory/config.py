"""Configuration persistence and the stable public configuration facade."""

import importlib as importlib
import importlib.util  # noqa: F401 - preserves the historical config.importlib.util seam
import json
import os
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import AbstractSet, Any, Dict, Mapping, Optional, Tuple, TypeVar

from filelock import FileLock
from loguru import logger

from basic_memory import __version__
from basic_memory import config_logging as _config_logging
from basic_memory.config_models import (
    APP_DATABASE_NAME as APP_DATABASE_NAME,
    CONFIG_DIR_MODE as CONFIG_DIR_MODE,
    CONFIG_FILE_MODE as CONFIG_FILE_MODE,
    CONFIG_FILE_NAME as CONFIG_FILE_NAME,
    DATABASE_NAME as DATABASE_NAME,
    DATA_DIR_NAME as DATA_DIR_NAME,
    WATCH_STATUS_JSON as WATCH_STATUS_JSON,
    BasicMemoryConfig as BasicMemoryConfig,
    CloudProjectConfig as CloudProjectConfig,
    DatabaseBackend as DatabaseBackend,
    Environment as Environment,
    ProjectConfig as ProjectConfig,
    ProjectEntry as ProjectEntry,
    ProjectMode as ProjectMode,
    _secure_config_dir,
    _secure_config_file,
    default_fastembed_cache_dir as default_fastembed_cache_dir,
    resolve_data_dir as resolve_data_dir,
)
from basic_memory.telemetry import configure_telemetry
from basic_memory.utils import generate_permalink, setup_logging

_T = TypeVar("_T")


# Cache state remains on the public module because long-lived callers and test
# fixtures deliberately reset these names between isolated config directories.
_CONFIG_CACHE: Optional[BasicMemoryConfig] = None
_CONFIG_MTIME: Optional[float] = None
_CONFIG_SIZE: Optional[int] = None


class ConfigManager:
    """Manage Basic Memory's persisted global configuration."""

    def __init__(self) -> None:
        self.config_dir = resolve_data_dir()
        self.config_file = self.config_dir / CONFIG_FILE_NAME
        self.config_dir.mkdir(parents=True, exist_ok=True)
        _secure_config_dir(self.config_dir)

    @property
    def config(self) -> BasicMemoryConfig:
        """Get configuration, loading it lazily if needed."""
        return self.load_config()

    def load_config(self) -> BasicMemoryConfig:
        """Load configuration with environment values taking file precedence."""
        global _CONFIG_CACHE, _CONFIG_MTIME, _CONFIG_SIZE

        if _CONFIG_CACHE is not None:
            try:
                stat_result = self.config_file.stat()
                current_mtime = stat_result.st_mtime
                current_size = stat_result.st_size
            except OSError:
                current_mtime = None
                current_size = None

            if (
                current_mtime is not None
                and current_mtime == _CONFIG_MTIME
                and current_size == _CONFIG_SIZE
            ):
                return _CONFIG_CACHE

            _CONFIG_CACHE = None
            _CONFIG_MTIME = None
            _CONFIG_SIZE = None

        if self.config_file.exists():
            try:
                file_data = json.loads(_read_text_with_windows_retry(self.config_file))
                stale_keys = {
                    "default_project_mode",
                    "project_modes",
                    "cloud_projects",
                    "cloud_mode",
                    "disable_permalinks",
                }
                needs_resave = bool(stale_keys & file_data.keys())

                projects_raw = file_data.get("projects", {})
                if projects_raw:
                    first_value = next(iter(projects_raw.values()), None)
                    if isinstance(first_value, str):
                        needs_resave = True

                if not needs_resave:
                    for entry_data in projects_raw.values():
                        if isinstance(entry_data, dict):
                            local_sync_path = entry_data.get("local_sync_path")
                            path = entry_data.get("path", "")
                            if local_sync_path and not os.path.isabs(path):
                                needs_resave = True
                                break

                merged_data = file_data.copy()
                for field_name in env_overridden_fields(file_data):
                    # BaseSettings only applies env precedence when the field
                    # is absent from constructor data.
                    merged_data.pop(field_name, None)

                _CONFIG_CACHE = BasicMemoryConfig(**merged_data)

                try:
                    stat_result = self.config_file.stat()
                    _CONFIG_MTIME = stat_result.st_mtime
                    _CONFIG_SIZE = stat_result.st_size
                except OSError:
                    _CONFIG_MTIME = None
                    _CONFIG_SIZE = None

                if needs_resave:
                    backup_path = self.config_file.with_suffix(".json.bak")
                    shutil.copy2(self.config_file, backup_path)
                    _secure_config_file(backup_path)
                    logger.info(f"Migrating config to current format (backup: {backup_path})")
                    save_basic_memory_config(self.config_file, _CONFIG_CACHE)

                return _CONFIG_CACHE
            except json.JSONDecodeError as error:  # pragma: no cover
                logger.error(f"Invalid JSON in config file {self.config_file}: {error}")
                raise SystemExit(
                    f"Error: config file is not valid JSON: {self.config_file}\n"
                    f"  {error}\n"
                    f"Fix or delete the file and re-run."
                )
            except Exception as error:  # pragma: no cover
                logger.error(f"Failed to load config from {self.config_file}: {error}")
                raise SystemExit(
                    f"Error: failed to load config from {self.config_file}\n"
                    f"  {error}\n"
                    f"Fix or delete the file and re-run."
                )

        config = BasicMemoryConfig()
        self.save_config(config)
        return config

    def save_config(
        self,
        config: BasicMemoryConfig,
        *,
        persist_env_keys: AbstractSet[str] = frozenset(),
    ) -> Exception | None:
        """Save configuration to file and invalidate the process cache.

        Returns the error the write swallowed, or None on success; see
        `save_basic_memory_config` for why it is a return rather than a raise.
        The cache is cleared either way, so a later read re-reads the file
        instead of serving a value that was never persisted.

        `persist_env_keys` names settings the caller is explicitly writing even
        though an environment variable overrides them; see
        `save_basic_memory_config`.
        """
        global _CONFIG_CACHE, _CONFIG_MTIME, _CONFIG_SIZE
        write_error = save_basic_memory_config(
            self.config_file, config, persist_env_keys=persist_env_keys
        )
        _CONFIG_CACHE = None
        _CONFIG_MTIME = None
        _CONFIG_SIZE = None
        return write_error

    def _mutate_config_locked(
        self,
        mutate: Callable[[BasicMemoryConfig], bool | None],
        *,
        persist_env_keys: AbstractSet[str] = frozenset(),
    ) -> Exception | None:
        """Reload, mutate, and write config while holding the inter-process lock."""
        global _CONFIG_CACHE, _CONFIG_MTIME, _CONFIG_SIZE
        with _config_write_lock(self.config_file):
            _CONFIG_CACHE = None
            _CONFIG_MTIME = None
            _CONFIG_SIZE = None
            try:
                # Copy and clear cache before mutating so concurrent in-process readers
                # cannot observe an uncommitted BasicMemoryConfig instance.
                config = self.load_config().model_copy(deep=True)
                _CONFIG_CACHE = None
                _CONFIG_MTIME = None
                _CONFIG_SIZE = None
                if mutate(config) is False:
                    return None
                return self.save_config(config, persist_env_keys=persist_env_keys)
            finally:
                _CONFIG_CACHE = None
                _CONFIG_MTIME = None
                _CONFIG_SIZE = None

    def update_config(
        self,
        mutate: Callable[[BasicMemoryConfig], bool | None],
        *,
        persist_env_keys: AbstractSet[str] = frozenset(),
    ) -> Exception | None:
        """Reload, mutate, and persist configuration under the inter-process lock."""
        try:
            return self._mutate_config_locked(mutate, persist_env_keys=persist_env_keys)
        except Exception as error:
            logger.error(f"Failed to update config: {error}")
            return error

    @property
    def projects(self) -> Dict[str, str]:
        """Return the legacy name-to-path project mapping."""
        return {name: entry.path for name, entry in self.config.projects.items()}

    @property
    def default_project(self) -> Optional[str]:
        return self.config.default_project

    def add_project(self, name: str, path: str) -> ProjectConfig:
        project_path = Path(path)

        def _mutate(config: BasicMemoryConfig) -> None:
            project_name, _ = self._find_project_in_config(config, name)
            if project_name:  # pragma: no cover
                raise ValueError(f"Project '{name}' already exists")
            config.projects[name] = ProjectEntry(path=str(project_path))

        self._mutate_config_locked(_mutate)
        return ProjectConfig(name=name, home=project_path)

    def remove_project(self, name: str) -> None:
        def _mutate(config: BasicMemoryConfig) -> None:
            project_name, _ = self._find_project_in_config(config, name)
            if not project_name:  # pragma: no cover
                raise ValueError(f"Project '{name}' not found")
            if project_name == config.default_project:  # pragma: no cover
                raise ValueError(f"Cannot remove the default project '{name}'")
            del config.projects[project_name]

        self._mutate_config_locked(_mutate)

    def set_default_project(self, name: str) -> None:
        def _mutate(config: BasicMemoryConfig) -> None:
            project_name, _ = self._find_project_in_config(config, name)
            if not project_name:  # pragma: no cover
                raise ValueError(f"Project '{name}' not found")
            config.default_project = project_name

        self._mutate_config_locked(_mutate, persist_env_keys={"default_project"})

    @staticmethod
    def _find_project_in_config(
        config: BasicMemoryConfig, name: str
    ) -> Tuple[str, str] | Tuple[None, None]:
        project_permalink = generate_permalink(name)
        for project_name, entry in config.projects.items():
            if project_permalink == generate_permalink(project_name):
                return project_name, entry.path
        return None, None

    def get_project(self, name: str) -> Tuple[str, str] | Tuple[None, None]:
        """Look up a project by display name or permalink."""
        return self._find_project_in_config(self.config, name)


def get_project_config(project_name: Optional[str] = None) -> ProjectConfig:
    """Get the requested or default project configuration."""
    actual_project_name = None
    app_config = ConfigManager().load_config()

    os_project_name = os.environ.get("BASIC_MEMORY_PROJECT")
    if os_project_name:  # pragma: no cover
        logger.warning(
            "BASIC_MEMORY_PROJECT is not supported anymore. Set the default project "
            f"in the config instead. Setting default project to {os_project_name}"
        )
        actual_project_name = project_name
    elif not project_name:
        actual_project_name = app_config.default_project
    else:  # pragma: no cover
        actual_project_name = project_name

    assert actual_project_name is not None, "actual_project_name cannot be None"
    project_permalink = generate_permalink(actual_project_name)
    for name, entry in app_config.projects.items():
        if project_permalink == generate_permalink(name):
            return ProjectConfig(name=name, home=Path(entry.path))

    raise ValueError(f"Project '{actual_project_name}' not found")  # pragma: no cover


def has_cloud_credentials(config: BasicMemoryConfig) -> bool:
    """Return whether API-key or OAuth cloud credentials are available."""
    if config.cloud_api_key:
        return True
    from basic_memory.cli.auth import CLIAuth

    auth = CLIAuth(client_id=config.cloud_client_id, authkit_domain=config.cloud_domain)
    return auth.load_tokens() is not None


def env_overridden_fields(file_data: Mapping[str, Any]) -> frozenset[str]:
    """Return the config fields whose effective value comes from the environment.

    This is the one place that decides env-over-file precedence: `load_config`
    drops these fields from the file data so the env value wins, and
    `save_basic_memory_config` keeps their env values out of the file.
    """
    return frozenset(env_override_sources(file_data))


def env_override_sources(file_data: Mapping[str, Any]) -> dict[str, str]:
    """Map each env-sourced config field to the environment variable that sets it.

    A field is env-sourced when `BASIC_MEMORY_<FIELD>` is set in any letter
    case: pydantic-settings matches env names case-insensitively, so a
    lowercase name must win over the file just as it wins over the default.
    When several spellings are set, the last one in `os.environ` order is
    reported, because pydantic-settings folds the environment into a
    lower-cased dict and the last spelling overwrites the earlier ones.

    A field renamed from a legacy sync key is also env-sourced when its legacy
    env var is set and the file does not spell the new name, because that is
    exactly when `migrate_legacy_sync_fields` lets the legacy env var win. That
    migration reads the exact upper-case legacy name, so this does too.
    """
    env_prefix = str(BasicMemoryConfig.model_config["env_prefix"])
    env_names_by_upper = {env_name.upper(): env_name for env_name in os.environ}

    sources: dict[str, str] = {}
    for field_name in BasicMemoryConfig.model_fields:
        expected = f"{env_prefix}{field_name.upper()}"
        if expected in env_names_by_upper:
            sources[field_name] = env_names_by_upper[expected]
    for new_field, legacy_key in BasicMemoryConfig._LEGACY_SYNC_FIELDS.items():
        legacy_env_name = f"{env_prefix}{legacy_key.upper()}"
        if (
            new_field not in sources
            and new_field not in file_data
            and legacy_env_name in os.environ
        ):
            sources[new_field] = legacy_env_name
    return sources


def _file_config_dict(
    file_path: Path,
    config: BasicMemoryConfig,
    persist_env_keys: AbstractSet[str],
) -> dict[str, Any]:
    """Build the JSON that belongs in config.json: file values plus this change.

    The in-memory config holds env overrides merged over the file. Writing it
    as-is would make a one-off `BASIC_MEMORY_LOG_LEVEL=DEBUG bm project add ...`
    permanent (#1631), and a stray `BASIC_MEMORY_PROJECT_ROOT` would keep
    refusing slash project names after the variable is unset (#1598). So every
    env-sourced field gets back the value the file had on disk, or is left out
    when the file never had it.
    """
    config_dict = config.model_dump(mode="json")
    file_data: dict[str, Any] = (
        json.loads(file_path.read_text(encoding="utf-8")) if file_path.exists() else {}
    )

    # Trigger: `bm config set KEY` (or another command that writes one named
    #          setting) while BASIC_MEMORY_KEY is set.
    # Why: the user asked for that value in the file; the env var still wins at
    #      load time, and the command warns about it.
    # Outcome: only the named keys keep their in-memory value.
    for field_name in env_overridden_fields(file_data) - persist_env_keys:
        legacy_key = BasicMemoryConfig._LEGACY_SYNC_FIELDS.get(field_name)
        if field_name in file_data:
            config_dict[field_name] = file_data[field_name]
        elif legacy_key is not None and legacy_key in file_data:
            # The dump never carries legacy key names, so the file's legacy
            # value moves to the new name instead of being dropped.
            config_dict[field_name] = file_data[legacy_key]
        else:
            config_dict.pop(field_name, None)
    return config_dict


CONFIG_LOCK_TIMEOUT_SECONDS = 10.0

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[Path, threading.RLock] = {}
_HELD_LOCKS = threading.local()


def _config_lock_path(file_path: Path) -> Path:
    return file_path.with_name(f"{file_path.name}.lock")


def _get_thread_lock(resolved_lock_path: Path) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(resolved_lock_path)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[resolved_lock_path] = lock
        return lock


@contextmanager
def _config_write_lock(file_path: Path) -> Iterator[None]:
    """Serialize config read-modify-replace across threads and OS processes."""
    file_path.parent.mkdir(parents=True, exist_ok=True)
    _secure_config_dir(file_path.parent)
    lock_path = _config_lock_path(file_path).resolve()
    thread_lock = _get_thread_lock(lock_path)
    held: set[Path] | None = getattr(_HELD_LOCKS, "paths", None)
    if held is None:
        held = set()
        _HELD_LOCKS.paths = held

    with thread_lock:
        if lock_path in held:
            # Avoid opening a second FileLock on the same path within the same call stack
            # (for example, when update_config invokes load_config on first run/migration).
            yield
            return
        with FileLock(str(lock_path), timeout=CONFIG_LOCK_TIMEOUT_SECONDS):
            held.add(lock_path)
            try:
                yield
            finally:
                held.discard(lock_path)


def _retry_windows_permission_error(operation: Callable[[], _T]) -> _T:
    """Retry transient Windows sharing-violation PermissionError across concurrent readers/writers."""
    if os.name != "nt":
        return operation()
    delay = 0.002
    for attempt in range(8):
        try:
            return operation()
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.05)


def _read_text_with_windows_retry(file_path: Path) -> str:
    """Read UTF-8 text from `file_path`, retrying briefly on Windows sharing locks."""
    return _retry_windows_permission_error(lambda: file_path.read_text(encoding="utf-8"))


def _replace_with_windows_retry(src: Path, dst: Path) -> None:
    """Replace `dst` with `src`, retrying briefly on transient Windows reader sharing locks."""
    _retry_windows_permission_error(lambda: os.replace(src, dst))


def _write_config_locked(
    file_path: Path,
    config: BasicMemoryConfig,
    persist_env_keys: AbstractSet[str],
) -> None:
    config_dict = _file_config_dict(file_path, config, persist_env_keys)
    temp_path = file_path.parent / f"{file_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        temp_path.write_text(json.dumps(config_dict, indent=2), encoding="utf-8")
        _secure_config_file(temp_path)
        _replace_with_windows_retry(temp_path, file_path)
    finally:
        temp_path.unlink(missing_ok=True)


def save_basic_memory_config(
    file_path: Path,
    config: BasicMemoryConfig,
    *,
    persist_env_keys: AbstractSet[str] = frozenset(),
) -> Exception | None:
    """Atomically save configuration so concurrent readers see complete JSON.

    Env-overridden settings keep their on-disk value; only the fields named in
    `persist_env_keys` are written from `config` despite an env override.

    Returns the error it swallowed, or None when the write landed.

    The swallow stays because most callers are genuinely best effort -- recording
    that a promo was shown, stamping an auto-update check -- and failing their
    command over a config write would be worse than the missing write. But it
    also turned a failed write into a silent success for callers that must know:
    `bm project add` builds a recovery path for exactly this failure, and could
    never reach it (#1440 review). Returning the error is how a caller that
    cares finds out, without changing what happens to the ones that do not.
    """
    try:
        with _config_write_lock(file_path):
            _write_config_locked(file_path, config, persist_env_keys)
        return None
    except Exception as error:
        logger.error(f"Failed to save config: {error}")
        return error


def _configure_logfire_for_entrypoint(entrypoint: str) -> None:
    _config_logging.configure_logfire_for_entrypoint(
        entrypoint,
        config=ConfigManager().config,
        service_version=__version__,
        configure_telemetry=configure_telemetry,
    )


def init_cli_logging() -> None:
    """Initialize CLI logging without writing protocol output to stdout."""
    log_level = os.getenv("BASIC_MEMORY_LOG_LEVEL", "INFO")
    _configure_logfire_for_entrypoint("cli")
    _config_logging.initialize_file_logging(
        log_level=log_level,
        setup_logging=setup_logging,
    )


def init_mcp_logging() -> None:
    """Initialize MCP logging without corrupting the JSON-RPC stream."""
    log_level = os.getenv("BASIC_MEMORY_LOG_LEVEL", "INFO")
    _configure_logfire_for_entrypoint("mcp")
    _config_logging.initialize_file_logging(
        log_level=log_level,
        setup_logging=setup_logging,
    )


def init_api_logging() -> None:
    """Initialize local file logging or structured Cloud stderr logging."""
    log_level = os.getenv("BASIC_MEMORY_LOG_LEVEL", "INFO")
    _configure_logfire_for_entrypoint("api")
    cloud_mode = os.getenv("BASIC_MEMORY_CLOUD_MODE", "").lower() in ("1", "true")
    _config_logging.initialize_api_logging(
        log_level=log_level,
        cloud_mode=cloud_mode,
        setup_logging=setup_logging,
    )
