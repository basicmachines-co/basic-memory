"""The pinned project an MCP server may enforce instead of merely applying.

``BASIC_MEMORY_MCP_PROJECT`` pins every MCP call to one project: a call that
names another project is routed to the pin, and the caller never learns that
what it named was ignored (#2215). That is the convenient behavior for a
single-project server, so it stays the default.

``--strict-project`` (``BASIC_MEMORY_MCP_PROJECT_STRICT=true``) turns the
silence into a refusal: a supplied selector is accepted only when it provably
names the pinned project, and a selector that does not is refused before any
read, write or lookup, rather than being resolved to find out what it meant.

This module holds the environment reads and the spelling comparison, so the
routing layers (``project_resolver`` and ``mcp.project_context``) refuse with
one message and one set of rules.
"""

import os
from collections.abc import Collection
from uuid import UUID

from basic_memory.utils import generate_permalink

# The project every MCP call is pinned to; set by `bm mcp --project`.
PROJECT_CONSTRAINT_ENV = "BASIC_MEMORY_MCP_PROJECT"
# Opt in to refusing selectors that are not provably the pinned project.
STRICT_PROJECT_ENV = "BASIC_MEMORY_MCP_PROJECT_STRICT"


def constrained_project() -> str | None:
    """The project this server is pinned to, or None when it is not pinned."""
    project = os.environ.get(PROJECT_CONSTRAINT_ENV, "").strip()
    return project or None


def strict_project_selection() -> bool:
    """True when the pin is enforced instead of applied silently."""
    # Same truthy spelling as BASIC_MEMORY_FORCE_LOCAL, so env conventions match.
    return os.environ.get(STRICT_PROJECT_ENV, "").lower() in ("true", "1", "yes")


class ProjectConstraintError(ValueError):
    """A supplied project selector is not provably the project this server pins."""


def project_aliases(name: str) -> set[str]:
    """Every spelling that provably means one project.

    Both permalink forms are included because the routing layer accepts both:
    ``generate_permalink`` drops a real file extension, while the
    ``split_extension=False`` form preserves a project literally named
    ``docs.md``.
    """
    return {name, generate_permalink(name), generate_permalink(name, split_extension=False)}


def project_uuid(selector: str) -> str | None:
    """The canonical UUID spelling of a selector, or None when it is not a UUID.

    Canonical form matters: the same id written in upper case, or without its
    hyphens, is the same project, and comparing the strings as typed would
    refuse a selector that names the pin.
    """
    try:
        return str(UUID(selector.strip()))
    except ValueError:
        return None


def selector_names_bound_project(
    selector: str,
    *,
    names: Collection[str],
    permalinks: Collection[str],
    external_ids: Collection[str],
) -> bool:
    """True when `selector` spells one of the projects those identifiers describe.

    Comparison is spelling only: nothing is looked up and no project is
    resolved, so a False answer means "not provably this project", never "this
    is a different project".
    """
    candidate = selector.strip()
    if not candidate:
        return False
    if candidate in external_ids or candidate in names or candidate in permalinks:
        return True
    candidate_spellings = {
        generate_permalink(candidate),
        generate_permalink(candidate, split_extension=False),
    }
    return bool(candidate_spellings & set(permalinks))


def spelling_claimants(
    selector: str,
    *,
    projects: Collection[tuple[str, str]],
) -> list[str]:
    """The names of the addressable projects whose name or permalink spells `selector`.

    Two projects can share a spelling — 'My Docs' and 'my-docs' normalize to one
    permalink — so a selector that spells the pin may still name another
    project. Whole names and permalinks are compared, so the answer needs no
    lookup and no resolution: the caller supplies what it can already address.
    """
    candidate = selector.strip()
    return sorted({name for name, permalink in projects if candidate in (name, permalink)})


def project_constraint_message(pinned: str, selector: str) -> str:
    """The refusal for a selector that is not provably the pinned project.

    Names the pin (what the call will reach instead) and the way out, so the
    caller can act without a second round-trip.
    """
    return (
        f"This MCP server is pinned to project '{pinned}', so it cannot address "
        f"'{selector}'. Omit `project` to use '{pinned}', or pass project='{pinned}'. "
        "To address other projects, start the server without --strict-project."
    )


def ambiguous_constraint_message(pinned: str, selector: str, matches: Collection[str]) -> str:
    """The refusal for a selector that spells more than one addressable project."""
    spelled = ", ".join(sorted(f"'{match}'" for match in matches))
    return (
        f"'{selector}' names more than one addressable project ({spelled}), so it is not "
        f"provably the pinned project '{pinned}'. Omit `project` to use '{pinned}', or pass "
        f"project='{pinned}'."
    )


__all__ = [
    "PROJECT_CONSTRAINT_ENV",
    "STRICT_PROJECT_ENV",
    "ProjectConstraintError",
    "ambiguous_constraint_message",
    "constrained_project",
    "project_aliases",
    "project_constraint_message",
    "project_uuid",
    "selector_names_bound_project",
    "spelling_claimants",
    "strict_project_selection",
]
