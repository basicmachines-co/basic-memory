"""Unified project resolution across MCP, API, and CLI."""

import os
from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional

from loguru import logger

from basic_memory.project_constraint import (
    PROJECT_CONSTRAINT_ENV,
    ProjectConstraintError,
    project_aliases,
    project_constraint_message,
    project_uuid,
    selector_names_bound_project,
    strict_project_selection,
)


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

    def refuse_other_project(self, project: Optional[str] = None) -> None:
        """Refuse a selector that provably names a project other than the pin.

        Only spelling is compared, so this needs no lookup. A UUID is deferred
        to the MCP routing layer, which can prove it against the pinned
        project's external id; a qualified 'workspace/project' spelling needs
        the session's project list, so it is deferred there too. Deferral
        leaves the pin applying as it does today — never a guess.
        """
        if not self.strict or not project or not self.constrained_project:
            return
        pinned = self.constrained_project
        if selector_names_bound_project(
            project,
            names={pinned},
            permalinks=project_aliases(pinned),
            external_ids=(),
        ):
            return
        if project_uuid(project) is not None or "/" in project.strip():
            return
        raise ProjectConstraintError(project_constraint_message(pinned, project))

    def require_project(
        self,
        project: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> ResolvedProject:
        """Resolve project, raising an error if not resolved."""
        result = self.resolve(project)
        if not result.is_resolved:
            msg = error_message or (
                "No project specified. Either set 'default_project' in config, "
                "or provide a 'project' argument."
            )
            raise ValueError(msg)
        return result


__all__ = [
    "ProjectResolver",
    "ResolvedProject",
    "ResolutionMode",
]
