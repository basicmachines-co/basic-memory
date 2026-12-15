"""Unified project resolution across MCP, API, and CLI."""

import os
from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional

from loguru import logger

from basic_memory.project_constraint import (
    PROJECT_CONSTRAINT_ENV,
    ProjectConstraintError,
    check_pin_alias,
    matches_pin,
    project_constraint_message,
    project_uuid,
    strict_project_selection,
)
from basic_memory.utils import generate_permalink


class ResolutionMode(Enum):
    """How the project was resolved."""

    ENV_CONSTRAINT = auto()  # BASIC_MEMORY_MCP_PROJECT env var
    EXPLICIT = auto()  # Explicit project parameter
    DEFAULT = auto()  # default_project from config
    NONE = auto()  # No resolution possible


@dataclass(frozen=True)
class ResolvedProject:
    """Result of project resolution."""

    project: Optional[str]
    mode: ResolutionMode
    reason: str

    @property
    def is_resolved(self) -> bool:
        return self.project is not None


@dataclass
class ProjectResolver:
    """Unified project resolution logic."""

    default_project: Optional[str] = None
    constrained_project: Optional[str] = None
    # Opt-in: refuse a supplied selector that is provably not the pinned project.
    strict: bool = False

    @classmethod
    def from_env(
        cls,
        default_project: Optional[str] = None,
    ) -> "ProjectResolver":
        """Create resolver with constrained_project from environment."""
        return cls(
            default_project=default_project,
            constrained_project=os.environ.get(PROJECT_CONSTRAINT_ENV),
            strict=strict_project_selection(),
        )

    def resolve(self, project: Optional[str] = None) -> ResolvedProject:
        """Resolve project using a unified linear priority chain."""
        if self.constrained_project:
            self.refuse_other_project(project)
            logger.debug(f"Using constrained project from env: {self.constrained_project}")
            return ResolvedProject(
                project=self.constrained_project,
                mode=ResolutionMode.ENV_CONSTRAINT,
                reason=f"Environment constraint: BASIC_MEMORY_MCP_PROJECT={self.constrained_project}",
            )

        if project:
            logger.debug(f"Using explicit project parameter: {project}")
            return ResolvedProject(
                project=project,
                mode=ResolutionMode.EXPLICIT,
                reason=f"Explicit parameter: {project}",
            )

        if self.default_project:
            logger.debug(f"Using default project from config: {self.default_project}")
            return ResolvedProject(
                project=self.default_project,
                mode=ResolutionMode.DEFAULT,
                reason=f"Default project: {self.default_project}",
            )

        logger.debug("No project resolution possible")
        return ResolvedProject(
            project=None,
            mode=ResolutionMode.NONE,
            reason="No project specified and no default project configured",
        )

    def refuse_other_project(self, project: str | None = None) -> None:
        """Check local names here. UUIDs and workspace identities require the MCP session."""
        pinned = self.constrained_project
        if not self.strict or not project or not pinned:
            return
        selector = project.strip()
        if selector == pinned or "/" in selector or "/" in pinned or project_uuid(selector):
            return
        if not matches_pin(selector, pinned):
            raise ProjectConstraintError(project_constraint_message(pinned, selector))
        check_pin_alias(selector, pinned, local_config_spellings())

    def require_project(
        self,
        project: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> ResolvedProject:
        """Resolve project, raising an error if not resolved."""
        result = self.resolve(project)
        if not result.is_resolved:
            msg = error_message or no_project_selected_message()
            raise ValueError(msg)
        return result


def no_project_selected_message() -> str:
    """The actionable error for a call that omitted its project and has no default.

    Local config is read only on this failure path, to name the projects the
    caller could pass. Nothing is inferred from it: the list is an aid to the
    person choosing, never a candidate the resolver would pick on its own.
    """
    available = ", ".join(sorted(name for name, _ in local_config_spellings()))
    return (
        "No project specified and no default project configured. Pass a project "
        f"(available: {available or 'none configured'}) with 'project=' or '--project', "
        "or run `bm project default <name>`."
    )


def local_config_spellings() -> list[tuple[str, str]]:
    """The (name, permalink) pairs this process's config can address locally.

    Strict mode is set only by an MCP server started with `--strict-project`, and
    the routing layer has already checked the session's own project listing
    before the resolver runs. This is the config set, the second line of
    defense, and it is readable without a lookup.
    """
    # Deferred import: config pulls in the settings stack the resolver does not
    # otherwise need, and this read happens only in strict mode.
    from basic_memory.config import ConfigManager

    return [(name, generate_permalink(name)) for name in ConfigManager().config.projects]


__all__ = [
    "ProjectResolver",
    "ResolvedProject",
    "ResolutionMode",
    "local_config_spellings",
]
