"""Install a test's config and database through the host seam the app already reads.

The FastAPI app is a module-level singleton. Tests used to hand it their config
and engine with ``app.dependency_overrides``, which makes FastAPI rebuild the
route's whole ``Depends`` graph with ``get_dependant`` on every request. They now
use the seam the API lifespan itself uses — ``app.state.container`` and
``app.state.engine``/``session_maker`` — so the override table stays empty and
the parsed graph is reused. A test that installs an override for real still gets
it removed again at teardown. See ``fastapi_dependant_cache.py`` for the test
files that override a dependency on purpose.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from basic_memory.api.container import ApiContainer
from basic_memory.config import BasicMemoryConfig
from basic_memory.runtime.mode import resolve_runtime_mode

_MISSING_STATE_VALUE = object()

_TEST_STATE_ATTRIBUTES = ("container", "engine", "session_maker")


def _restore_state_attribute(app: FastAPI, name: str, previous_value: object) -> None:
    """Put a captured app.state value back, or remove the attribute it added."""
    if previous_value is _MISSING_STATE_VALUE:
        if hasattr(app.state, name):
            delattr(app.state, name)
    else:
        setattr(app.state, name, previous_value)


@contextmanager
def override_app_state_attribute(app: FastAPI, name: str, value: object) -> Iterator[None]:
    """Set one app.state attribute for one test and restore what was there."""
    previous_value = getattr(app.state, name, _MISSING_STATE_VALUE)
    setattr(app.state, name, value)
    try:
        yield
    finally:
        _restore_state_attribute(app, name, previous_value)


@contextmanager
def install_test_app_state(
    app: FastAPI,
    *,
    app_config: BasicMemoryConfig,
    engine_factory: tuple[AsyncEngine, async_sessionmaker[AsyncSession]],
) -> Iterator[None]:
    """Point the shared app at this test's config and database, then restore it."""
    engine, session_maker = engine_factory
    previous_values = {
        name: getattr(app.state, name, _MISSING_STATE_VALUE) for name in _TEST_STATE_ATTRIBUTES
    }
    previous_dependency_overrides = dict(app.dependency_overrides)

    app.state.container = ApiContainer(
        config=app_config,
        mode=resolve_runtime_mode(is_test_env=app_config.is_test_env),
        engine=engine,
        session_maker=session_maker,
    )
    app.state.engine = engine
    app.state.session_maker = session_maker

    try:
        yield
    finally:
        # Trigger: the FastAPI app is a module-level singleton shared across tests.
        # Why: state that captures a per-test engine can leak into later CLI/MCP
        # tests and open connections no fixture owns, and this fixture no longer
        # puts config or the engine in the override table itself — but a test that
        # signs a request in as a person still installs its own override there and
        # must not attribute the next test's writes to that person.
        # Outcome: each test leaves the shared app exactly as it found it.
        for name, previous_value in previous_values.items():
            _restore_state_attribute(app, name, previous_value)
        app.dependency_overrides = previous_dependency_overrides
