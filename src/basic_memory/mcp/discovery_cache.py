"""Short-lived on-disk cache for cloud workspace/project discovery.

This exists only for contextless CLI runs: ``bm tool`` calls a tool with
``context=None`` (``cli/commands/tool.py``), so there is no FastMCP session
state to hold discovery results and every invocation used to re-run
``GET /workspaces/`` and one ``GET /v2/projects/`` per workspace before the
project it named could be routed to (#2251).

The cache is deliberately small and boring:

- account-scoped — every read is keyed by ``cloud_host`` plus a fingerprint of
  the resolved token, so switching accounts or rotating a key is a miss, never
  another account's project list;
- short-lived — ``DISCOVERY_CACHE_TTL_SECONDS`` bounds how long a project a
  teammate just created stays invisible; ``invalidate_project_caches`` clears
  it on a create/delete, and a lookup miss retries with a forced refresh;
- best-effort — an unreadable, unwritable or corrupt file degrades to a cache
  miss. Discovery is a network call we are avoiding, never a new failure.

Nothing here is used by a hosted runtime: every caller gates on
``context is None and not is_factory_mode()``.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from loguru import logger

from basic_memory.config import (
    CONFIG_DIR_MODE,
    CONFIG_FILE_MODE,
    BasicMemoryConfig,
    resolve_data_dir,
)
from basic_memory.schemas.cloud import WorkspaceInfo
from basic_memory.schemas.project_info import ProjectItem

DISCOVERY_CACHE_TTL_SECONDS = 300.0
CACHE_DIR_NAME = "cache"
DISCOVERY_CACHE_FILE_NAME = "cloud-discovery.json"

# Sections of the payload, each an object with its own ``fetched_at``.
_WORKSPACES_SECTION = "workspaces"
_PROJECTS_SECTION = "projects"


def discovery_cache_path() -> Path:
    """The cache file, beside the config and database it belongs to."""
    return resolve_data_dir() / CACHE_DIR_NAME / DISCOVERY_CACHE_FILE_NAME


# Public, non-secret salt for the derivation below. It separates these
# fingerprints from any other PBKDF2 use of the same token; it is NOT what
# separates accounts. It is fixed rather than per-install because the next
# process has to recompute the same fingerprint.
_FINGERPRINT_SALT = b"basic-memory cloud discovery cache fingerprint v1"

# Deliberately slow, because the input is a credential. A discovery run derives
# it once and passes the result down; nothing here remembers the token.
_FINGERPRINT_ITERATIONS = 200_000
_FINGERPRINT_KEY_BYTES = 16


def _credential_fingerprint(token: str) -> str:
    """A one-way label for one credential, stable for the life of that token.

    PBKDF2-HMAC-SHA256 rather than a fast digest: CodeQL reads a plain or HMAC
    hash of a credential as weak password hashing
    (py/weak-sensitive-data-hashing), and a slow derivation is the documented
    remedy. Isolation comes from the input, not the salt: the whole resolved
    token is derived, never the host, a user id, or a token's `sub` claim, which
    two keys with different permissions can share.

    A pure function, deliberately: the expensive input is a secret, so there is
    no process-wide memo holding it. Callers that need the identity more than
    once in a run derive it once with ``cache_identity`` and pass it down.
    """
    return hashlib.pbkdf2_hmac(
        "sha256",
        token.encode("utf-8"),
        _FINGERPRINT_SALT,
        _FINGERPRINT_ITERATIONS,
        dklen=_FINGERPRINT_KEY_BYTES,
    ).hex()


async def cache_identity(config: BasicMemoryConfig) -> dict[str, str]:
    """The account a cache payload belongs to: cloud host plus token fingerprint.

    The token itself is never written. A fingerprint is enough to separate
    accounts and to notice a rotated key, and it cannot be replayed. It is also
    the only trace of the credential that outlives this call: the derived
    identity is safe to hold for a run, the token is not.
    """
    from basic_memory.mcp.async_client import _resolve_cloud_token

    token = await _resolve_cloud_token(config)
    return {
        "host": config.cloud_host.rstrip("/"),
        "credential": _credential_fingerprint(token),
    }


def _read_payload(identity: dict[str, str]) -> dict[str, Any]:
    """Read the payload this identity may use; ``{}`` when there is none."""
    try:
        raw = discovery_cache_path().read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        # Trigger: the cache file exists but cannot be read as text — permissions,
        #   a directory in its place, an I/O error on a network home, or bytes
        #   that are not UTF-8 (a truncated or hand-mangled file).
        # Why: discovery is an optimization; a broken cache must not turn a
        #   working `bm tool` call into a failure. UnicodeDecodeError subclasses
        #   ValueError, so it has to be caught here, around the decode, and not
        #   with the JSON handler below.
        # Outcome: report a miss; the next write atomically replaces the file.
        logger.debug(f"Cloud discovery cache is unreadable: {exc}")
        return {}

    try:
        payload = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}

    # Trigger: the payload was written for another host or another credential.
    # Why: a switched account must never be served the previous account's
    #   workspace or project list — that would route the call into a tenant the
    #   current credential cannot even see.
    # Outcome: treat the file as absent; the next write replaces it.
    if (
        payload.get("host") != identity["host"]
        or payload.get("credential") != identity["credential"]
    ):
        logger.debug("Cloud discovery cache belongs to another account; ignoring it")
        return {}
    return payload


def _is_fresh(section: object) -> bool:
    """Whether a section was fetched within the TTL, and not in the future."""
    if not isinstance(section, dict):
        return False
    fetched_at = section.get("fetched_at")
    if isinstance(fetched_at, bool) or not isinstance(fetched_at, (int, float)):
        return False
    age = time.time() - fetched_at
    # A future timestamp means the clock moved or the file was hand-edited;
    # either way its age cannot be trusted, so it is a miss.
    return 0 <= age <= DISCOVERY_CACHE_TTL_SECONDS


def _load_items(section: object) -> Optional[list[Any]]:
    if not isinstance(section, dict) or not _is_fresh(section):
        return None
    items = section.get("items")
    return items if isinstance(items, list) else None


def _section(items: list[dict[str, Any]]) -> dict[str, Any]:
    return {"fetched_at": time.time(), "items": items}


def _secure(path: Path, mode: int) -> None:
    if os.name != "nt":  # Windows has no comparable owner-only mode
        path.chmod(mode)


def _write_payload(identity: dict[str, str], payload: dict[str, Any]) -> None:
    """Publish ``payload`` atomically, owner-only, swallowing OSError."""
    target = discovery_cache_path()
    tmp = target.with_name(f"{target.name}.tmp")
    payload["host"] = identity["host"]
    payload["credential"] = identity["credential"]
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        _secure(resolve_data_dir(), CONFIG_DIR_MODE)
        _secure(target.parent, CONFIG_DIR_MODE)
        # tmp + replace in the same directory: a crash mid-write leaves a
        # `*.json.tmp` straggler that no reader picks up, never a half-written
        # payload. Locking the tmp before the rename publishes it owner-only,
        # because os.replace keeps the source's mode.
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        _secure(tmp, CONFIG_FILE_MODE)
        os.replace(tmp, target)
    except OSError as exc:
        # Trigger: the data dir is read-only (a container, a locked-down home).
        # Why: failing here would break a call that had already succeeded at
        #   discovering projects; the only loss is the next call paying again.
        # Outcome: log at debug and return, leaving the previous file in place.
        logger.debug(f"Cloud discovery cache is unwritable: {exc}")


def _with_section(identity: dict[str, str], name: str, section: dict[str, Any]) -> dict[str, Any]:
    """The payload to write: the new section, plus the other one if it still fits.

    Both sections are written by separate calls in one discovery run, and a
    warm run serves them from the same file, so replacing the whole payload
    would make one section evict the other. The other section is carried over
    only when it belongs to this identity — a switched account starts fresh.
    """
    payload = _read_payload(identity)
    payload.pop(name, None)
    payload[name] = section
    return payload


async def read_cached_workspaces(
    config: BasicMemoryConfig, *, identity: dict[str, str] | None = None
) -> Optional[list[WorkspaceInfo]]:
    """Cached workspaces for this account, or None on any miss.

    ``identity`` is the result of ``cache_identity`` when the caller already
    derived it for this discovery run; deriving again would pay the slow
    credential derivation a second time for the same token.
    """
    payload_identity = identity if identity is not None else await cache_identity(config)
    items = _load_items(_read_payload(payload_identity).get(_WORKSPACES_SECTION))
    if items is None:
        return None
    try:
        return [WorkspaceInfo.model_validate(item) for item in items]
    except (TypeError, ValueError):
        return None


async def write_cached_workspaces(
    config: BasicMemoryConfig,
    workspaces: Sequence[WorkspaceInfo],
    *,
    identity: dict[str, str] | None = None,
) -> None:
    """Remember this account's workspaces for the next contextless run."""
    payload_identity = identity if identity is not None else await cache_identity(config)
    _write_payload(
        payload_identity,
        _with_section(
            payload_identity,
            _WORKSPACES_SECTION,
            _section([workspace.model_dump(mode="json") for workspace in workspaces]),
        ),
    )


async def clear_cached_workspaces(
    config: BasicMemoryConfig, *, identity: dict[str, str] | None = None
) -> None:
    """Forget the cached workspace list, keeping every cached project listing.

    A qualified name whose workspace is missing from a cached list re-lists the
    account's workspaces once (#2305 review). Only this section goes: the project
    listings of the workspaces that list named are still right, and re-fetching
    them is the fan-out #2251 removed.
    """
    payload_identity = identity if identity is not None else await cache_identity(config)
    payload = _read_payload(payload_identity)
    payload.pop(_WORKSPACES_SECTION, None)
    _write_payload(payload_identity, payload)


async def read_cached_projects(
    config: BasicMemoryConfig, tenant_id: str, *, identity: dict[str, str] | None = None
) -> Optional[tuple[ProjectItem, ...]]:
    """Cached projects for one workspace, or None on any miss."""
    payload_identity = identity if identity is not None else await cache_identity(config)
    projects = _read_payload(payload_identity).get(_PROJECTS_SECTION)
    if not isinstance(projects, dict):
        return None
    items = _load_items(projects.get(tenant_id))
    if items is None:
        return None
    try:
        return tuple(ProjectItem.model_validate(item) for item in items)
    except (TypeError, ValueError):
        return None


async def write_cached_projects(
    config: BasicMemoryConfig,
    tenant_id: str,
    projects: Sequence[ProjectItem],
    *,
    identity: dict[str, str] | None = None,
) -> None:
    """Remember one workspace's projects, keeping the other workspaces' entries."""
    payload_identity = identity if identity is not None else await cache_identity(config)
    payload = _read_payload(payload_identity)
    by_tenant = payload.get(_PROJECTS_SECTION)
    if not isinstance(by_tenant, dict):
        by_tenant = {}
    by_tenant[tenant_id] = _section([project.model_dump(mode="json") for project in projects])
    _write_payload(payload_identity, _with_section(payload_identity, _PROJECTS_SECTION, by_tenant))


async def clear_discovery_cache() -> None:
    """Drop the cached discovery; a missing file is not an error."""
    try:
        discovery_cache_path().unlink()
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.debug(f"Cloud discovery cache could not be cleared: {exc}")
