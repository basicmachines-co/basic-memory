"""MCP startup must not build the local FastAPI application.

Tool registration happens on every MCP startup, including forced-cloud servers that
never serve the local API. A fresh interpreter is the only honest way to see what
that startup imports, so these tests run one subprocess each.
"""

import ast
import os
import subprocess
import sys
from pathlib import Path

from tests.mcp.test_v1_registration import V1_TOOLS

REPO_ROOT = Path(__file__).resolve().parents[2]


def _run_in_fresh_process(code: str, tmp_path: Path) -> str:
    """Run `code` with an isolated config that forces cloud routing, and return stdout."""
    env = os.environ | {
        "HOME": str(tmp_path / "home"),
        "BASIC_MEMORY_CONFIG_DIR": str(tmp_path / "config"),
        "BASIC_MEMORY_HOME": str(tmp_path / "projects"),
        "BASIC_MEMORY_ENV": "test",
        "BASIC_MEMORY_FORCE_CLOUD": "1",
        "BASIC_MEMORY_EXPLICIT_ROUTING": "1",
    }
    env.pop("BASIC_MEMORY_FORCE_LOCAL", None)
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_tool_registration_imports_no_api_modules(tmp_path):
    """Trigger: importing the tool package is the forced-cloud startup path.
    Why: it used to reach the package attribute and build the app plus every router.
    Outcome: no `basic_memory.api` module is loaded at all.
    """
    loaded = _run_in_fresh_process(
        "import sys, basic_memory.mcp.tools; "
        'print(sorted(m for m in sys.modules if m == "basic_memory.api" '
        'or m.startswith("basic_memory.api.")))',
        tmp_path,
    )
    assert loaded.strip() == "[]"


def test_tool_registration_still_exposes_the_v1_tools(tmp_path):
    """The deferred import must not change which tools a cloud-routed server registers."""
    stdout = _run_in_fresh_process(
        "import asyncio, basic_memory.mcp.tools; "
        "from basic_memory.mcp.server import mcp; "
        "print(sorted(t.name for t in asyncio.run(mcp.list_tools())))",
        tmp_path,
    )
    assert set(ast.literal_eval(stdout)) == V1_TOOLS


def test_package_app_export_survives_a_submodule_import_first(tmp_path):
    """Importing the container builds the package, and the app export still resolves."""
    stdout = _run_in_fresh_process(
        "import basic_memory.api.container; "
        "from basic_memory.api import app; "
        "from fastapi import FastAPI; "
        "print(isinstance(app, FastAPI))",
        tmp_path,
    )
    assert stdout.strip() == "True"


def test_package_app_export_builds_the_application(tmp_path):
    """A fresh `from basic_memory.api import app` is the supported app contract."""
    stdout = _run_in_fresh_process(
        "import sys; "
        "from basic_memory.api import app; "
        "from fastapi import FastAPI; "
        "print(isinstance(app, FastAPI), len(app.routes) > 0, "
        '"basic_memory.api.v2.routers" in sys.modules)',
        tmp_path,
    )
    assert stdout.strip() == "True True True"
