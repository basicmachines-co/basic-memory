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


def matches_pin(selector: str, pinned: str) -> bool:
    """Accept a name or permalink, keeping any extension the caller actually typed."""
    spelling = generate_permalink(selector.strip(), split_extension=False)
    return bool(spelling) and spelling in project_aliases(pinned)


def check_pin_alias(selector: str, pinned: str, projects: Collection[tuple[str, str]]) -> None:
    """Require a unique owner for aliases, preserving the configured pin's exact name."""
    spelling = generate_permalink(selector, split_extension=False)
    matches = [
        name
        for name, permalink in projects
        if spelling == permalink or spelling in project_aliases(name)
    ]
    if len(matches) > 1:
        raise ProjectConstraintError(ambiguous_constraint_message(pinned, selector, matches))
    if matches and not matches_pin(pinned, matches[0]):
        raise ProjectConstraintError(project_constraint_message(pinned, selector))


def _recovery_advice(pinned: str, external_id: str | None) -> str:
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
    external_id: str | None = None,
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
    external_id: str | None = None,
) -> str:
    """The refusal for a selector that spells more than one addressable project."""
    spelled = ", ".join(sorted(f"'{match}'" for match in matches))
    return (
        f"'{selector}' names more than one addressable project ({spelled}), so it is not "
        f"provably the pinned project '{pinned}'. " + _recovery_advice(pinned, external_id)
    )
