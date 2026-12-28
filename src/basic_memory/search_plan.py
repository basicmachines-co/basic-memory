"""Request-local pgvector rollout control. Only a trusted host selects the plan."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from enum import StrEnum


class SearchPlan(StrEnum):
    LEGACY = "legacy"
    OPTIMIZED = "optimized"


_plan: ContextVar[SearchPlan] = ContextVar("pgvector_search_plan", default=SearchPlan.LEGACY)


def current_search_plan() -> SearchPlan:
    return _plan.get()


@contextmanager
def use_search_plan(plan: SearchPlan) -> Iterator[None]:
    """Keep one selection across a request's scans, including excerpt hydration."""
    token = _plan.set(plan)
    try:
        yield
    finally:
        _plan.reset(token)
