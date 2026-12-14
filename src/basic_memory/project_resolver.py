"""Unified project resolution across MCP, API, and CLI."""

import os
from dataclasses import dataclass
from enum import Enum, auto
from typing import Optional

from loguru import logger

from basic_memory.project_constraint import (
    PROJECT_CONSTRAINT_ENV,
    ProjectConstraintError,
    ambiguous_constraint_message,
    canonical_pin_name,
    claimant_is_the_pin,
    project_aliases,
    project_constraint_message,
    project_uuid,
    selector_names_bound_project,
    spelling_claimants,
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

    def refuse_other_project(self, project: Optional[str] = None) -> None:
        """Refuse a selector that provably names a project other than the pin.

        Only spelling is compared, so this resolves nothing. A UUID is deferred
        to the MCP routing layer, which can prove it against the pinned
        project's external id; a qualified 'workspace/project' spelling needs
        the session's project list, so it is deferred there too. So is any bare
        selector while the pin itself is qualified: only the pin's own route
        knows the project's bare name, and refusing it here would contradict the
        MCP layer, which has just proved it. Deferral leaves the pin applying as
        it does today — never a guess.

        A selector spelled like the pin is still refused when another configured
        project claims that spelling: 'My Docs' and 'my-docs' normalize to one
        permalink, and answering for the pin would substitute it for the project
        the caller named (#2215). The name routing gives the pin is the
        exception — it re-supplies that name itself after applying the pin, so
        refusing it would refuse the pin's own calls.
        """
        if not self.strict or not project or not self.constrained_project:
            return
        pinned = self.constrained_project
        if not selector_names_bound_project(
            project,
            names={pinned},
            permalinks=project_aliases(pinned),
            external_ids=(),
        ):
            # Trigger: the selector's identity needs the MCP layer, or the pin
            #   is qualified so its bare name is only known to its own route.
            # Why: this layer compares spelling only, and would refuse a name
            #   the MCP layer proved is the pin.
            # Outcome: deferred; the pin applies exactly as it does today.
            if project_uuid(project) is not None or "/" in project.strip() or "/" in pinned:
                return
            raise ProjectConstraintError(project_constraint_message(pinned, project))
        # Trigger: the selector is the name routing gives the pin.
        # Why: routing re-supplies the pin's configured name internally after
        #   applying it, and a pin written as a permalink ('my-docs' for the
        #   project 'My Docs') is re-supplied under the project's own name.
        # Outcome: accepted without a claimant comparison.
        if project.strip() in {
            pinned,
            canonical_pin_name(pinned, local_config_spellings()),
        }:
            return
        claimants = spelling_claimants(project, projects=local_config_spellings())
        if len(claimants) > 1:
            raise ProjectConstraintError(ambiguous_constraint_message(pinned, project, claimants))
        if claimants and not claimant_is_the_pin(project, claimants[0], pinned):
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
