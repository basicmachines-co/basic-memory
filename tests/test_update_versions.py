from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "update_versions.py"
SPEC = importlib.util.spec_from_file_location("update_versions", MODULE_PATH)
assert SPEC is not None
assert SPEC.loader is not None
update_versions = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(update_versions)


@pytest.mark.parametrize(
    ("version", "expected"),
    [
        ("0.21.3", "0.21.3"),
        ("0.21.3b1", "0.21.3-beta.1"),
        ("0.21.3rc1", "0.21.3-rc.1"),
    ],
)
def test_npm_package_version_maps_python_prereleases(version: str, expected: str) -> None:
    assert update_versions.npm_package_version(version) == expected


def test_parse_version_preserves_python_prerelease_for_non_npm_manifests() -> None:
    assert update_versions.parse_version("v0.21.3b1") == "0.21.3b1"


_SCRIPT_SEED = (
    "#!/usr/bin/env -S uv run --quiet --script\n"
    "# /// script\n"
    '# requires-python = ">=3.12"\n'
    "# dependencies = [\n"
    '#     "basic-memory==0.0.0",\n'
    '#     "fastmcp==4.0.0b1",\n'
    "# ]\n"
    "# ///\n"
    # Mirrors the real scripts: the docstring mentions a launcher spelling
    # without a version spec, which the anchored updater pattern must skip.
    '"""Launcher seed; BM_BIN may be a launcher like uvx "basic-memory"."""\n'
)


def _bumped_script(version: str) -> str:
    return _SCRIPT_SEED.replace("basic-memory==0.0.0", f"basic-memory=={version}")


def _pi_lock_manifest(version: str) -> dict[str, object]:
    return {
        "name": "@basicmemory/pi-basic-memory",
        "version": version,
        "packages": {"": {"version": version}},
    }


# Every path _seed_repo writes, for dry-run byte-identity checks.
_SEEDED_PATHS = (
    "src/basic_memory/__init__.py",
    "server.json",
    ".claude-plugin/marketplace.json",
    "plugins/claude-code/.claude-plugin/plugin.json",
    "plugins/claude-code/.claude-plugin/marketplace.json",
    "integrations/hermes/plugin.yaml",
    "integrations/hermes/__init__.py",
    "integrations/openclaw/package.json",
    "integrations/pi/package.json",
    "integrations/pi/package-lock.json",
    "plugins/codex/.codex-plugin/plugin.json",
    *update_versions.HOOK_SCRIPTS,
)


def test_update_versions_writes_npm_semver_prerelease(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    def write(path: str, content: str) -> None:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    package_manifest = {"version": "0.0.0"}
    marketplace_manifest = {
        "metadata": {"version": "0.0.0"},
        "plugins": [{"name": "basic-memory", "version": "0.0.0"}],
    }

    monkeypatch.setattr(update_versions, "ROOT", tmp_path)
    write("src/basic_memory/__init__.py", '__version__ = "0.0.0"\n')
    write(
        "server.json",
        json.dumps(
            {
                "version": "0.0.0",
                "packages": [{"identifier": "basic-memory", "version": "0.0.0"}],
            }
        )
        + "\n",
    )
    write(".claude-plugin/marketplace.json", json.dumps(marketplace_manifest) + "\n")
    write("plugins/claude-code/.claude-plugin/plugin.json", json.dumps(package_manifest) + "\n")
    write(
        "plugins/claude-code/.claude-plugin/marketplace.json",
        json.dumps(marketplace_manifest) + "\n",
    )
    write("integrations/hermes/plugin.yaml", "version: 0.0.0\n")
    write("integrations/hermes/__init__.py", '__version__ = "0.0.0"\n')
    write("integrations/openclaw/package.json", json.dumps(package_manifest) + "\n")
    write("integrations/pi/package.json", json.dumps(package_manifest) + "\n")
    write("integrations/pi/package-lock.json", json.dumps(_pi_lock_manifest("0.0.0")) + "\n")
    write("plugins/codex/.codex-plugin/plugin.json", json.dumps(package_manifest) + "\n")
    for script in update_versions.HOOK_SCRIPTS:
        write(script, _SCRIPT_SEED)

    update_versions.update_versions("v0.21.3b1", dry_run=False)

    assert (tmp_path / "src/basic_memory/__init__.py").read_text() == ('__version__ = "0.21.3b1"\n')
    assert (tmp_path / "integrations/hermes/__init__.py").read_text() == (
        '__version__ = "0.21.3b1"\n'
    )
    openclaw_package = json.loads((tmp_path / "integrations/openclaw/package.json").read_text())
    assert openclaw_package["version"] == "0.21.3-beta.1"
    codex_plugin = json.loads((tmp_path / "plugins/codex/.codex-plugin/plugin.json").read_text())
    assert codex_plugin["version"] == "0.21.3-beta.1"
    pi_package = json.loads((tmp_path / "integrations/pi/package.json").read_text())
    assert pi_package["version"] == "0.21.3-beta.1"
    pi_lock = json.loads((tmp_path / "integrations/pi/package-lock.json").read_text())
    assert pi_lock["version"] == "0.21.3-beta.1"
    assert pi_lock["packages"][""]["version"] == "0.21.3-beta.1"
    # The script pin is a pip requirement spec: Python prerelease form, not npm.
    for script in update_versions.HOOK_SCRIPTS:
        assert (tmp_path / script).read_text() == _bumped_script("0.21.3b1")


def _seed_repo(tmp_path: Path) -> None:
    """Write all version-bearing manifests at 0.0.0 under a fake repo root."""

    def write(path: str, content: str) -> None:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)

    package_manifest = {"version": "0.0.0"}
    marketplace_manifest = {
        "metadata": {"version": "0.0.0"},
        "plugins": [{"name": "basic-memory", "version": "0.0.0"}],
    }
    write("src/basic_memory/__init__.py", '__version__ = "0.0.0"\n')
    write(
        "server.json",
        json.dumps(
            {"version": "0.0.0", "packages": [{"identifier": "basic-memory", "version": "0.0.0"}]}
        )
        + "\n",
    )
    write(".claude-plugin/marketplace.json", json.dumps(marketplace_manifest) + "\n")
    write("plugins/claude-code/.claude-plugin/plugin.json", json.dumps(package_manifest) + "\n")
    write(
        "plugins/claude-code/.claude-plugin/marketplace.json",
        json.dumps(marketplace_manifest) + "\n",
    )
    write("integrations/hermes/plugin.yaml", "version: 0.0.0\n")
    write("integrations/hermes/__init__.py", '__version__ = "0.0.0"\n')
    write("integrations/openclaw/package.json", json.dumps(package_manifest) + "\n")
    write("integrations/pi/package.json", json.dumps(package_manifest) + "\n")
    write("integrations/pi/package-lock.json", json.dumps(_pi_lock_manifest("0.0.0")) + "\n")
    write("plugins/codex/.codex-plugin/plugin.json", json.dumps(package_manifest) + "\n")
    for script in update_versions.HOOK_SCRIPTS:
        write(script, _SCRIPT_SEED)


def _plugin_version(tmp_path: Path) -> str:
    path = tmp_path / "plugins/claude-code/.claude-plugin/plugin.json"
    return json.loads(path.read_text())["version"]


def _codex_plugin_version(tmp_path: Path) -> str:
    path = tmp_path / "plugins/codex/.codex-plugin/plugin.json"
    return json.loads(path.read_text())["version"]


def test_scope_packages_leaves_core_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(update_versions, "ROOT", tmp_path)
    _seed_repo(tmp_path)

    update_versions.update_versions("v0.21.6", scope="packages", dry_run=False)

    # Core stays put; only the agent/plugin artifacts move.
    assert (tmp_path / "src/basic_memory/__init__.py").read_text() == '__version__ = "0.0.0"\n'
    assert json.loads((tmp_path / "server.json").read_text())["version"] == "0.0.0"
    assert _plugin_version(tmp_path) == "0.21.6"
    assert _codex_plugin_version(tmp_path) == "0.21.6"


def test_scope_packages_leaves_hook_scripts_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Regression: the scripts' PEP 723 pin selects the *server* runtime, so it
    # must follow the core release. Bumping it on a packages-only release would
    # raise the hook runtime above an older installed server (#2302).
    monkeypatch.setattr(update_versions, "ROOT", tmp_path)
    _seed_repo(tmp_path)

    update_versions.update_versions("v0.21.6", scope="packages", dry_run=False)

    for script in update_versions.HOOK_SCRIPTS:
        assert (tmp_path / script).read_text() == _SCRIPT_SEED


def test_scope_core_bumps_dependency_pin_in_every_hook_script(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Seeding the full realistic shape also pins the anchored pattern against
    # the docstring's version-less launcher mention.
    monkeypatch.setattr(update_versions, "ROOT", tmp_path)
    _seed_repo(tmp_path)

    update_versions.update_versions("v0.21.6", scope="core", dry_run=False)

    for script in update_versions.HOOK_SCRIPTS:
        assert (tmp_path / script).read_text() == _bumped_script("0.21.6")


def test_scope_core_keeps_python_prerelease_form_in_hook_scripts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # The pin is a pip requirement spec, so a beta keeps the Python form.
    monkeypatch.setattr(update_versions, "ROOT", tmp_path)
    _seed_repo(tmp_path)

    update_versions.update_versions("v0.21.3b1", scope="core", dry_run=False)

    for script in update_versions.HOOK_SCRIPTS:
        assert (tmp_path / script).read_text() == _bumped_script("0.21.3b1")


def test_scope_core_dry_run_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(update_versions, "ROOT", tmp_path)
    _seed_repo(tmp_path)
    seeded = {path: (tmp_path / path).read_text() for path in _SEEDED_PATHS}

    update_versions.update_versions("v0.21.6", scope="core", dry_run=True)

    for path, text in seeded.items():
        assert (tmp_path / path).read_text() == text
    output = capsys.readouterr().out
    assert "preview" in output
    # write_if_changed prints path.relative_to(ROOT), whose separator is the
    # platform's, so compare through Path rather than a POSIX literal.
    assert f"update    {Path(update_versions.HOOK_SCRIPTS[0])}" in output


def test_scope_core_leaves_packages_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(update_versions, "ROOT", tmp_path)
    _seed_repo(tmp_path)

    update_versions.update_versions("v0.21.6", scope="core", dry_run=False)

    assert (tmp_path / "src/basic_memory/__init__.py").read_text() == '__version__ = "0.21.6"\n'
    assert _plugin_version(tmp_path) == "0.0.0"
    assert _codex_plugin_version(tmp_path) == "0.0.0"


def test_invalid_scope_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(update_versions, "ROOT", tmp_path)
    with pytest.raises(SystemExit):
        update_versions.update_versions("v0.21.6", scope="nonsense", dry_run=True)
