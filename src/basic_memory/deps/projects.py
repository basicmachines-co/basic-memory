"""Project dependency injection for basic-memory.

This module provides project-related dependencies:
- Project resolution from the external UUID in the URL path
- Project config resolution
- Project repository

The v2 API is the only public surface, and it addresses projects exclusively by
external UUID; the name-based (v1) and integer-id resolution tiers were removed
with the v1 routers (#1109).
"""

from dataclasses import dataclass
import pathlib
from typing import Annotated

from fastapi import Depends, HTTPException, status

from basic_memory import db
from basic_memory.config import ProjectConfig
from basic_memory.deps.db import SessionMakerDep
from basic_memory.repository.project_repository import ProjectRepository


# --- Project Repository ---


async def get_project_repository() -> ProjectRepository:
    """Get the project repository."""
    return ProjectRepository()


ProjectRepositoryDep = Annotated[ProjectRepository, Depends(get_project_repository)]


# --- V2 API: External UUID Project ID from Path ---


@dataclass(frozen=True, slots=True)
class ValidatedProject:
    """The immutable scalars of the route project, read once per request.

    Only values that cannot change under an open session are copied: the row is
    looked up once and the request's other dependencies derive from this value
    instead of opening a second session to read the same project again.
    """

    id: int
    external_id: str
    name: str
    home: pathlib.Path


async def get_validated_project(
    session_maker: SessionMakerDep,
    project_id: str,
    project_repository: ProjectRepositoryDep,
) -> ValidatedProject:
    """Resolve the project addressed by the external_id (UUID) in the URL path.

    This is the single project read for a v2 request that needs both the
    internal ID and the project config.

    Args:
        project_id: The external UUID from the URL path (named project_id for URL consistency)
        project_repository: Repository for project operations

    Returns:
        The validated project's immutable scalars

    Raises:
        HTTPException: If project with that external_id is not found
    """
    async with db.scoped_session(session_maker) as session:
        project_obj = await project_repository.get_by_external_id(session, project_id)
        if not project_obj:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Project with external_id '{project_id}' not found.",
            )
        # Trigger: the scoped session commits on exit, which expires the ORM row.
        # Why: a detached row would force a refresh (a second read) on first use.
        # Outcome: copy the scalars while the session is still open.
        return ValidatedProject(
            id=project_obj.id,
            external_id=project_obj.external_id,
            name=project_obj.name,
            home=pathlib.Path(project_obj.path),
        )


ValidatedProjectDep = Annotated[ValidatedProject, Depends(get_validated_project)]


async def validate_project_external_id(project: ValidatedProjectDep) -> int:
    """Return the internal numeric project ID (for use by repositories).

    Args:
        project: The route project resolved once from the external_id
    """
    return project.id


ProjectExternalIdPathDep = Annotated[int, Depends(validate_project_external_id)]


async def get_project_config_v2_external(project: ValidatedProjectDep) -> ProjectConfig:
    """Get the project config for v2 API (uses external_id UUID from path).

    Args:
        project: The route project resolved once from the external_id
    """
    return ProjectConfig(name=project.name, home=project.home)


ProjectConfigV2ExternalDep = Annotated[ProjectConfig, Depends(get_project_config_v2_external)]
