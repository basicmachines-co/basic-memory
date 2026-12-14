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
from typing import Optional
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


def describes_same_project(name: str, pinned: str) -> bool:
    """True when `name` and `pinned` are one project's name in different case.

    Case is the only difference routing folds for free: a pin written `MAIN` and
    the configured project `main` are one project. Permalink equality is
    deliberately *not* enough — 'My Docs' and 'my-docs' normalize to one
    permalink and stay two addressable projects (#2215) — so a possessive or a
    separator difference is never folded here.
    """
    return name.strip().casefold() == pinned.strip().casefold()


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


def canonical_pin_name(pinned: str, projects: Collection[tuple[str, str]]) -> str:
    """The configured name routing gives the pin, mirroring its own canonicalization.

    Routing (``canonicalize_project_name``) answers an exact configured name
    first and only then the first name sharing the pin's permalink. It re-supplies
    that name internally, and a pin written as a permalink — 'my-docs' for the
    project 'My Docs' — must accept it or the pin's own calls fail (#2215
    review). Nothing is resolved here: the caller passes the names and permalinks
    it can already address.
    """
    for name, _permalink in projects:
        if name == pinned:
            return pinned
    permalink = generate_permalink(pinned)
    for name, candidate in projects:
        if candidate == permalink:
            return name
    return pinned


def claimant_is_the_pin(selector: str, claimant: str, pinned: str) -> bool:
    """True when one claimant of `selector` is provably the pinned project.

    A claimant is an addressable project whose name or permalink spells the
    selector. Two facts prove it without a lookup:

    - its name is the pin's name in another case (`MAIN` / `main`), or
    - its name is *not* the selector, so the caller used that project's
      permalink, and the pin answers to the same spelling. When a second project
      shared the permalink it would be a second claimant, and this function is
      only consulted for the sole claimant.

    A claimant whose exact name *is* the selector is a project the caller typed
    by name; accepting the pin for it is the substitution #2215 forbids.
    """
    if describes_same_project(claimant, pinned):
        return True
    return claimant != selector.strip()


def _recovery_advice(pinned: str, external_id: Optional[str]) -> str:
    """How to reach the pinned project, and how to reach a different one.

    Every tool that can raise this requires `project`, so leaving it out is not
    offered as a way to reach the pin: that call fails argument validation
    before it is routed. Passing the pin works, and so does a server pinned to
    the other project, or no pin at all. Removing only --strict-project keeps
    using the pin too — it just stops saying so.
    """
    accepted = f"project='{pinned}'"
    if external_id is not None:
        accepted = f"{accepted} or '{external_id}'"
    return (
        f"Pass {accepted} to use the pinned project. "
        "To reach another project, start the server pinned to it "
        "(`bm mcp --project <that project>`) or without `--project`. "
        "Removing --strict-project alone keeps using the pin."
    )


def project_constraint_message(
    pinned: str,
    selector: str,
    *,
    external_id: Optional[str] = None,
) -> str:
    """The refusal for a selector that is not provably the pinned project.

    Names the pin (what the call will reach instead) and the way out, so the
    caller can act without a second round-trip. `external_id` is included when
    the pin's identity is already resolved, and left out when it is not, so
    answering a refusal never costs a lookup of its own.
    """
    return (
        f"This MCP server is pinned to project '{pinned}', so it cannot address "
        f"'{selector}'. " + _recovery_advice(pinned, external_id)
    )


def ambiguous_constraint_message(
    pinned: str,
    selector: str,
    matches: Collection[str],
    *,
    external_id: Optional[str] = None,
) -> str:
    """The refusal for a selector that spells more than one addressable project."""
    spelled = ", ".join(sorted(f"'{match}'" for match in matches))
    return (
        f"'{selector}' names more than one addressable project ({spelled}), so it is not "
        f"provably the pinned project '{pinned}'. " + _recovery_advice(pinned, external_id)
    )


__all__ = [
    "PROJECT_CONSTRAINT_ENV",
    "STRICT_PROJECT_ENV",
    "ProjectConstraintError",
    "ambiguous_constraint_message",
    "canonical_pin_name",
    "claimant_is_the_pin",
    "constrained_project",
    "describes_same_project",
    "project_aliases",
    "project_constraint_message",
    "project_uuid",
    "selector_names_bound_project",
    "spelling_claimants",
    "strict_project_selection",
]
