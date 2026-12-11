"""Which project a BasicMemory reference names (basic_memory.integrations.pydantic_ai).

No server here: the rows are `bm_project_list`'s JSON shape, and the rules are
`split_project_permalink_prefix`'s, so these are the whole routing decision.
"""

from typing import Any

import pytest

from basic_memory.integrations.pydantic_ai import (
    AmbiguousReferenceProject,
    reference_project,
)

CONFIGURED = "board"


def row(name: str, qualified_name: str | None = None) -> dict[str, Any]:
    return {"name": name, "qualified_name": qualified_name, "external_id": f"id-{name}"}


def test_a_leading_project_segment_reads_from_that_project():
    projects = [row(CONFIGURED), row("specs")]

    assert reference_project("specs/notes/spec-94", projects, CONFIGURED) == "specs"
    assert reference_project("memory://specs/notes/spec-94", projects, CONFIGURED) == "specs"


def test_a_workspace_qualified_name_routes_by_its_qualified_spelling():
    projects = [row(CONFIGURED), row("specs", "acme/specs")]

    assert reference_project("acme/specs/notes/spec-94", projects, CONFIGURED) == "acme/specs"
    # A bare name is unique only inside one workspace, so it routes qualified too.
    assert reference_project("specs/notes/spec-94", projects, CONFIGURED) == "acme/specs"


def test_the_longest_project_permalink_wins():
    projects = [row(CONFIGURED), row("research"), row("research/2026")]

    assert reference_project("research/2026/notes/plan", projects, CONFIGURED) == "research/2026"
    assert reference_project("research/notes/plan", projects, CONFIGURED) == "research"


def test_an_unqualified_reference_reads_from_the_configured_project():
    projects = [row(CONFIGURED), row("specs")]

    assert reference_project("notes/spec-94", projects, CONFIGURED) == CONFIGURED
    assert reference_project("memory://notes/spec-94", projects, CONFIGURED) == CONFIGURED


def test_a_bare_project_name_is_a_note_title_not_a_route():
    projects = [row(CONFIGURED), row("specs")]

    assert reference_project("specs", projects, CONFIGURED) == CONFIGURED
    assert reference_project("memory://specs", projects, CONFIGURED) == CONFIGURED


def test_a_bare_name_two_workspaces_hold_is_refused():
    projects = [row(CONFIGURED), row("specs", "acme/specs"), row("specs", "other/specs")]

    with pytest.raises(AmbiguousReferenceProject, match="acme/specs, other/specs"):
        reference_project("specs/notes/spec-94", projects, CONFIGURED)

    # Spelling the workspace picks one, so the refusal names a way forward.
    assert reference_project("acme/specs/notes/spec-94", projects, CONFIGURED) == "acme/specs"
