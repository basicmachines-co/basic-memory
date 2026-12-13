"""Basic Memory API module.

The FastAPI application is built on first access, not at package import.

Trigger: `from basic_memory.api import app` used to run at package import time, so
every importer of the package (MCP tool registration included) built the whole
application and its routers, about 1.3s of a ~3s forced-cloud MCP startup that
never serves the local API (#1731).
Why: the package attribute is the only supported way to reach the app; the module
path `basic_memory.api.app` stays importable and unchanged for uvicorn.
Outcome: `from basic_memory.api import app` returns the FastAPI object and caches it
in the package globals, so later lookups skip this hook.

Supported orderings are a fresh `from basic_memory.api import app` and importing
`basic_memory.api.container` (or any submodule) first. Importing the submodule
`basic_memory.api.app` *before* reading the package attribute binds the name `app`
on the package to that module, so a later `from basic_memory.api import app` returns
the module rather than the FastAPI object. Use `from basic_memory.api.app import app`
there; that module path is the canonical one (uvicorn uses it).
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastapi import FastAPI

__all__ = ["app"]


def __getattr__(name: str) -> "FastAPI":
    if name == "app":
        from basic_memory.api.app import app as fastapi_app

        globals()["app"] = fastapi_app
        return fastapi_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
