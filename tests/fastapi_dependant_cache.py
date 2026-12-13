"""Memoize FastAPI's per-request ``Depends`` graph rebuild for tests.

FastAPI's ``solve_dependencies`` re-parses a route's whole dependency graph with
``get_dependant`` on every request as soon as ``app.dependency_overrides`` is
non-empty, even for the sub-dependencies nobody overrode. The shared test app
fixtures keep that table empty (see ``app_state_overrides.py``), which removes
the rebuild for MCP, API, CLI and integration requests entirely.

The test files that still override a dependency on purpose pay the parse on
every request instead, so this module memoizes it: the key is everything
``get_dependant`` reads, and the parsed ``Dependant`` depends on nothing else.
"""

from typing import Any, Callable, Literal

from fastapi.dependencies.utils import Dependant, get_dependant as _original_get_dependant

_DependantKey = tuple[object, ...]

_dependant_cache: dict[_DependantKey, Dependant] = {}


def _parse_dependant(
    *,
    path: str,
    call: Callable[..., Any],
    name: str | None,
    own_oauth_scopes: list[str] | None,
    parent_oauth_scopes: list[str] | None,
    use_cache: bool,
    scope: Literal["function", "request"] | None,
) -> Dependant:
    return _original_get_dependant(
        path=path,
        call=call,
        name=name,
        own_oauth_scopes=own_oauth_scopes,
        parent_oauth_scopes=parent_oauth_scopes,
        use_cache=use_cache,
        scope=scope,
    )


def cached_get_dependant(
    *,
    path: str,
    call: Callable[..., Any],
    name: str | None = None,
    own_oauth_scopes: list[str] | None = None,
    parent_oauth_scopes: list[str] | None = None,
    use_cache: bool = True,
    scope: Literal["function", "request"] | None = None,
) -> Dependant:
    """Return the ``Dependant`` for this dependency, parsing it at most once."""
    key: _DependantKey = (
        path,
        call,
        name,
        tuple(own_oauth_scopes or ()),
        tuple(parent_oauth_scopes or ()),
        use_cache,
        scope,
    )
    parse_arguments: dict[str, Any] = {
        "path": path,
        "call": call,
        "name": name,
        "own_oauth_scopes": own_oauth_scopes,
        "parent_oauth_scopes": parent_oauth_scopes,
        "use_cache": use_cache,
        "scope": scope,
    }

    try:
        return _dependant_cache[key]
    except KeyError:
        pass
    except TypeError:
        # Trigger: a dependency callable that is unhashable (it defines __eq__
        # and no __hash__), so it cannot be a dict key.
        # Why: only a cache key needs hashing; the parse itself does not.
        # Outcome: that callable is parsed on every request and never cached.
        return _parse_dependant(**parse_arguments)

    dependant = _parse_dependant(**parse_arguments)
    _dependant_cache[key] = dependant
    return dependant


def install() -> None:
    """Route FastAPI's dependency parses through the memo table."""
    import fastapi.dependencies.utils as fastapi_dependencies

    setattr(fastapi_dependencies, "get_dependant", cached_get_dependant)


def restore() -> None:
    """Put the real parser back, so a later session pays no test-only cache."""
    import fastapi.dependencies.utils as fastapi_dependencies

    setattr(fastapi_dependencies, "get_dependant", _original_get_dependant)


def clear() -> None:
    """Drop parsed graphs built for an earlier test's override lambdas."""
    _dependant_cache.clear()
