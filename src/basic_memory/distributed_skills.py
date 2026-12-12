"""Where the installed distribution keeps the Basic Memory skills.

The wheel ships the release skill set (skills/memory-*) under
``basic_memory/data/skills``: pyproject's force-include list decides what lands
there, and tests/test_skills_dist.py pins it. The MCP server serves these skills
as ``skill://`` resources, and agent integrations hand the directory to their
host's skill loader. This module stays free of server imports so both can use it.
"""

from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

SKILLS_RESOURCE_PATH = "basic_memory/data/skills"


def distributed_skills_root() -> Path:
    """Locate the skills the installed distribution ships.

    Both the wheel and the editable install materialize force-included files on
    disk, so this resolves to a real directory in every supported install. An
    editable install copies them at install time: edits under `skills/` show up
    here only after a reinstall.
    """
    # Trigger: no package metadata (a `PYTHONPATH=src` run, a vendored copy).
    # Why: the skills exist only as force-included files of an install.
    # Outcome: the caller fails with the same message as a missing directory.
    try:
        root = distribution("basic-memory").locate_file(SKILLS_RESOURCE_PATH)
    except PackageNotFoundError as error:  # pragma: no cover
        raise RuntimeError(
            "Basic Memory skills are missing: basic-memory is not installed"
        ) from error
    # Trigger: a zipped or partial install. Why: an empty provider would silently
    # advertise no skills. Outcome: the caller fails instead.
    if not isinstance(root, Path) or not root.is_dir():  # pragma: no cover
        raise RuntimeError(f"Basic Memory skills are missing from the install: {root}")
    return root
