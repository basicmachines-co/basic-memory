"""The short-lived on-disk discovery cache a contextless CLI run reads.

Every test runs under ``config_home`` (HOME is a tmp dir), so the cache path is a
throwaway ``<tmp>/.basic-memory/cache/cloud-discovery.json`` — a test can never
write into a developer's real data dir.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from types import SimpleNamespace
from typing import Any

import pytest

from basic_memory.config import BasicMemoryConfig, CONFIG_FILE_MODE
from basic_memory.mcp import discovery_cache
from basic_memory.mcp.discovery_cache import (
    DISCOVERY_CACHE_TTL_SECONDS,
    cache_identity,
    clear_cached_workspaces,
    clear_discovery_cache,
    discovery_cache_path,
    read_cached_projects,
    read_cached_workspaces,
    write_cached_projects,
    write_cached_workspaces,
)
from basic_memory.schemas.cloud import WorkspaceInfo
from basic_memory.schemas.project_info import ProjectItem


def _config(
    *, cloud_host: str = "https://cloud.basicmemory.com", api_key: str = "bmc_test123"
) -> BasicMemoryConfig:
    return BasicMemoryConfig(env="test", projects={}, cloud_host=cloud_host, cloud_api_key=api_key)


def _workspace(tenant_id: str, slug: str, *, is_default: bool = False) -> WorkspaceInfo:
    return WorkspaceInfo(
        tenant_id=tenant_id,
        workspace_type="organization",
        slug=slug,
        name=slug.title(),
        role="owner",
        is_default=is_default,
    )


def _project(name: str, external_id: str, *, is_default: bool = False) -> ProjectItem:
    return ProjectItem(
        id=1, external_id=external_id, name=name, path=f"/{name}", is_default=is_default
    )


def _write_raw(payload: object) -> None:
    path = discovery_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def _read_raw() -> dict[str, Any]:
    return json.loads(discovery_cache_path().read_text(encoding="utf-8"))


def _age_section(section: str, age: float) -> None:
    payload = _read_raw()
    payload[section]["fetched_at"] = time.time() - age
    _write_raw(payload)


@pytest.mark.asyncio
async def test_workspaces_round_trip_through_the_cache(config_home):
    config = _config()
    workspaces = [_workspace("ws-tenant", "ws"), _workspace("team-tenant", "team")]

    await write_cached_workspaces(config, workspaces)

    assert discovery_cache_path() == (
        config_home / ".basic-memory" / "cache" / "cloud-discovery.json"
    )
    cached = await read_cached_workspaces(config)
    assert cached is not None
    assert [workspace.slug for workspace in cached] == ["ws", "team"]
    assert [workspace.tenant_id for workspace in cached] == ["ws-tenant", "team-tenant"]


@pytest.mark.asyncio
async def test_projects_round_trip_per_workspace(config_home):
    config = _config()
    ws_main = _project("main", "11111111-1111-1111-1111-111111111111", is_default=True)
    team_docs = _project("docs", "22222222-2222-2222-2222-222222222222")

    await write_cached_projects(config, "ws-tenant", [ws_main])
    await write_cached_projects(config, "team-tenant", [team_docs])

    cached_ws = await read_cached_projects(config, "ws-tenant")
    cached_team = await read_cached_projects(config, "team-tenant")
    assert cached_ws == (ws_main,)
    assert cached_team == (team_docs,)
    # A workspace that was never cached is a miss, not somebody else's list.
    assert await read_cached_projects(config, "other-tenant") is None


@pytest.mark.asyncio
async def test_writing_one_section_keeps_the_other(config_home):
    """Both sections are written by separate calls in one discovery run."""
    config = _config()

    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])
    await write_cached_projects(
        config, "ws-tenant", [_project("main", "11111111-1111-1111-1111-111111111111")]
    )

    assert await read_cached_workspaces(config) is not None
    assert await read_cached_projects(config, "ws-tenant") is not None


@pytest.mark.asyncio
async def test_clearing_the_workspaces_keeps_the_project_listings(config_home):
    """A stale workspace list costs one re-list, not every workspace's projects."""
    config = _config()
    ws_main = _project("main", "11111111-1111-1111-1111-111111111111")
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])
    await write_cached_projects(config, "ws-tenant", [ws_main])

    await clear_cached_workspaces(config)

    assert await read_cached_workspaces(config) is None
    assert await read_cached_projects(config, "ws-tenant") == (ws_main,)


@pytest.mark.asyncio
async def test_a_missing_cache_is_a_miss(config_home):
    config = _config()

    assert not discovery_cache_path().exists()
    assert await read_cached_workspaces(config) is None
    assert await read_cached_projects(config, "ws-tenant") is None


@pytest.mark.asyncio
async def test_another_credential_is_a_miss(config_home):
    """Switching accounts must never serve the previous account's discovery."""
    await write_cached_workspaces(_config(api_key="bmc_first"), [_workspace("ws-tenant", "ws")])

    assert await read_cached_workspaces(_config(api_key="bmc_second")) is None


@pytest.mark.asyncio
async def test_the_cache_identity_follows_the_token_not_the_account(config_home):
    """Two keys for one account can carry different permissions.

    Isolation therefore has to follow the whole credential: keying the
    fingerprint on a shared user or a token's `sub` claim would serve one key's
    project list to another.
    """
    read_key = _config(api_key="bmc_same_account_read")
    write_key = _config(api_key="bmc_same_account_write")

    read_identity = await cache_identity(read_key)
    write_identity = await cache_identity(write_key)
    assert read_identity["host"] == write_identity["host"]
    assert read_identity["credential"] != write_identity["credential"]
    # Pinned to the slow PBKDF2 derivation: CodeQL reads a fast hash of a
    # credential as weak password hashing (py/weak-sensitive-data-hashing).
    expected = hashlib.pbkdf2_hmac(
        "sha256",
        b"bmc_same_account_read",
        discovery_cache._FINGERPRINT_SALT,
        discovery_cache._FINGERPRINT_ITERATIONS,
        dklen=discovery_cache._FINGERPRINT_KEY_BYTES,
    ).hex()
    assert read_identity["credential"] == expected

    await write_cached_workspaces(read_key, [_workspace("ws-tenant", "ws")])
    # The raw credential never lands on disk, only its fingerprint.
    assert "bmc_same_account_read" not in discovery_cache_path().read_text(encoding="utf-8")
    assert await read_cached_workspaces(write_key) is None


@pytest.mark.asyncio
async def test_another_cloud_host_is_a_miss(config_home):
    await write_cached_workspaces(
        _config(cloud_host="https://cloud.basicmemory.com"), [_workspace("ws-tenant", "ws")]
    )

    other_host = _config(cloud_host="https://cloud.example.test")
    assert await read_cached_workspaces(other_host) is None


@pytest.mark.asyncio
async def test_a_new_account_starts_a_fresh_payload(config_home):
    """A write after a credential change replaces the old account's sections."""
    await write_cached_workspaces(
        _config(api_key="bmc_first"), [_workspace("first-tenant", "first")]
    )
    await write_cached_workspaces(
        _config(api_key="bmc_second"), [_workspace("second-tenant", "second")]
    )

    cached = await read_cached_workspaces(_config(api_key="bmc_second"))
    assert cached is not None
    assert [workspace.tenant_id for workspace in cached] == ["second-tenant"]
    assert await read_cached_workspaces(_config(api_key="bmc_first")) is None


@pytest.mark.asyncio
async def test_an_expired_section_is_a_miss(config_home):
    config = _config()
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    _age_section("workspaces", DISCOVERY_CACHE_TTL_SECONDS + 1)

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_a_section_inside_the_ttl_is_a_hit(config_home):
    config = _config()
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    _age_section("workspaces", DISCOVERY_CACHE_TTL_SECONDS - 1)

    assert await read_cached_workspaces(config) is not None


@pytest.mark.asyncio
async def test_a_timestamp_in_the_future_is_a_miss(config_home):
    """A clock change or a hand-edited file makes the age untrustworthy."""
    config = _config()
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    _age_section("workspaces", -60)

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_a_non_numeric_timestamp_is_a_miss(config_home):
    config = _config()
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    payload = _read_raw()
    payload["workspaces"]["fetched_at"] = "yesterday"
    _write_raw(payload)

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_a_boolean_timestamp_is_a_miss(config_home):
    """``True`` is an int in Python; it must not read as a timestamp of 1."""
    config = _config()
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    payload = _read_raw()
    payload["workspaces"]["fetched_at"] = True
    _write_raw(payload)

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_corrupt_json_is_a_miss(config_home):
    config = _config()
    path = discovery_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_invalid_utf8_bytes_are_a_miss_and_rediscovery_replaces_them(config_home):
    """Bytes that are not UTF-8 are a miss, not a UnicodeDecodeError.

    The decode happens before the JSON parse, so a mangled file escaped the
    corrupt-payload handler and turned a working `bm tool` call into a failure.
    A miss is also what makes the next write atomically overwrite the bad file.
    """
    config = _config()
    path = discovery_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xff\xfe{not utf-8")

    assert await read_cached_workspaces(config) is None
    assert await read_cached_projects(config, "ws-tenant") is None

    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    rewritten = json.loads(path.read_bytes().decode("utf-8"))
    assert [item["tenant_id"] for item in rewritten["workspaces"]["items"]] == ["ws-tenant"]
    cached = await read_cached_workspaces(config)
    assert cached is not None
    assert [workspace.slug for workspace in cached] == ["ws"]


@pytest.mark.asyncio
async def test_a_payload_that_is_not_an_object_is_a_miss(config_home):
    config = _config()
    _write_raw([])

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "section",
    [
        {"fetched_at": time.time()},  # no items
        {"fetched_at": time.time(), "items": "not a list"},
        {"fetched_at": time.time(), "items": ["not a workspace"]},
        "not a section",
    ],
)
async def test_a_malformed_section_is_a_miss(config_home, section):
    config = _config()
    identity = await cache_identity(config)
    _write_raw({**identity, "workspaces": section})

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_a_malformed_projects_section_is_a_miss(config_home):
    config = _config()
    identity = await cache_identity(config)
    _write_raw(
        {
            **identity,
            "projects": {
                "ws-tenant": {"fetched_at": time.time(), "items": ["not a project"]},
            },
        }
    )

    assert await read_cached_projects(config, "ws-tenant") is None


@pytest.mark.asyncio
async def test_projects_section_that_is_not_an_object_is_a_miss(config_home):
    config = _config()
    identity = await cache_identity(config)
    _write_raw({**identity, "projects": "not a mapping"})

    assert await read_cached_projects(config, "ws-tenant") is None


@pytest.mark.asyncio
async def test_an_unreadable_cache_file_is_a_miss(config_home):
    """A directory in the cache file's place raises OSError, not a failure."""
    config = _config()
    discovery_cache_path().mkdir(parents=True)

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_an_unwritable_cache_does_not_fail_the_write(config_home):
    """A read-only data dir costs the next run a fetch, never this run a call."""
    config = _config()
    # A file where the cache directory belongs: mkdir cannot succeed.
    cache_dir = discovery_cache_path().parent
    cache_dir.parent.mkdir(parents=True, exist_ok=True)
    cache_dir.write_text("blocked", encoding="utf-8")

    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_the_cache_file_is_owner_only(config_home):
    config = _config()
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    if os.name == "nt":  # pragma: no cover
        pytest.skip("Windows has no owner-only file mode")

    assert discovery_cache_path().stat().st_mode & 0o777 == CONFIG_FILE_MODE


@pytest.mark.asyncio
async def test_a_windows_host_skips_the_chmod_guard(config_home, monkeypatch):
    """``os.name == 'nt'`` has no comparable owner-only mode; the write goes on."""
    config = _config()
    monkeypatch.setattr(discovery_cache, "os", SimpleNamespace(name="nt", replace=os.replace))

    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    assert await read_cached_workspaces(config) is not None


@pytest.mark.asyncio
async def test_clear_removes_the_file(config_home):
    config = _config()
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])

    await clear_discovery_cache()

    assert not discovery_cache_path().exists()


@pytest.mark.asyncio
async def test_clear_without_a_cache_file_is_a_no_op(config_home):
    assert not discovery_cache_path().exists()

    await clear_discovery_cache()

    assert not discovery_cache_path().exists()


@pytest.mark.asyncio
async def test_a_discovery_run_derives_the_identity_once(config_home, monkeypatch):
    """A run reads and writes both sections: four cache calls, one derivation.

    The derivation is deliberately slow, so one discovery run derives it once
    and passes the derived identity into every cache call. Nothing remembers the
    token: the module holds no memo, and the cache file holds no credential.
    """
    config = _config()
    derived: list[str] = []
    real_pbkdf2 = hashlib.pbkdf2_hmac

    def counting(hash_name, password, salt, iterations, dklen=None):
        derived.append(password.decode("utf-8"))
        return real_pbkdf2(hash_name, password, salt, iterations, dklen=dklen)

    monkeypatch.setattr(discovery_cache.hashlib, "pbkdf2_hmac", counting)

    identity = await cache_identity(config)
    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")], identity=identity)
    await read_cached_workspaces(config, identity=identity)
    await write_cached_projects(
        config,
        "ws-tenant",
        [_project("main", "11111111-1111-1111-1111-111111111111")],
        identity=identity,
    )
    await read_cached_projects(config, "ws-tenant", identity=identity)

    assert derived == ["bmc_test123"]
    # The derived identity is the only trace left behind: no module global and
    # no byte of the cache file carries the raw credential.
    assert "bmc_test123" not in repr(discovery_cache.__dict__)
    assert b"bmc_test123" not in discovery_cache_path().read_bytes()


@pytest.mark.asyncio
async def test_a_rotated_key_never_sees_the_previous_cache(config_home):
    """Rotation cuts both ways: neither key is served the other's discovery."""
    key_a = _config(api_key="bmc_test123")
    key_b = _config(api_key="bmc_rotated")

    await write_cached_workspaces(key_a, [_workspace("a-tenant", "a")])
    assert await read_cached_workspaces(key_b) is None

    await write_cached_workspaces(key_b, [_workspace("b-tenant", "b")])
    assert await read_cached_workspaces(key_a) is None
    cached_b = await read_cached_workspaces(key_b)
    assert cached_b is not None
    assert [workspace.tenant_id for workspace in cached_b] == ["b-tenant"]

    raw = discovery_cache_path().read_bytes()
    for token in (b"bmc_test123", b"bmc_rotated"):
        assert token not in raw
    assert "bmc_rotated" not in repr(discovery_cache.__dict__)


@pytest.mark.asyncio
async def test_a_payload_from_the_old_hmac_fingerprint_is_a_miss(config_home):
    """No migration branch: the format changed, so an old file is a plain miss."""
    config = _config()
    old_fingerprint = "0123456789abcdef"  # the width the HMAC fingerprint had
    _write_raw(
        {
            "host": config.cloud_host.rstrip("/"),
            "credential": old_fingerprint,
            "workspaces": {
                "fetched_at": time.time(),
                "items": [_workspace("ws-tenant", "ws").model_dump(mode="json")],
            },
        }
    )

    assert await read_cached_workspaces(config) is None

    await write_cached_workspaces(config, [_workspace("ws-tenant", "ws")])
    assert _read_raw()["credential"] != old_fingerprint
    assert await read_cached_workspaces(config) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", [12345, ["bmc_test123"], None])
async def test_a_malformed_credential_is_a_miss(config_home, credential):
    config = _config()
    identity = await cache_identity(config)
    _write_raw(
        {
            **identity,
            "credential": credential,
            "workspaces": {
                "fetched_at": time.time(),
                "items": [_workspace("ws-tenant", "ws").model_dump(mode="json")],
            },
        }
    )

    assert await read_cached_workspaces(config) is None


@pytest.mark.asyncio
async def test_a_payload_without_a_host_is_a_miss(config_home):
    config = _config()
    identity = await cache_identity(config)
    identity.pop("host")
    _write_raw(
        {
            **identity,
            "workspaces": {
                "fetched_at": time.time(),
                "items": [_workspace("ws-tenant", "ws").model_dump(mode="json")],
            },
        }
    )

    assert await read_cached_workspaces(config) is None
