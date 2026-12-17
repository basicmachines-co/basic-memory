"""Typed client for project API operations.

Encapsulates project-level endpoints.
"""

from typing import Any

from httpx import AsyncClient, HTTPStatusError

# call_* helpers live in basic_memory.mcp.api_calls; importing that at module
# level loads fastmcp.exceptions and the mcp SDK during CLI startup,
# so each method defers the import to call time instead (#886).
from basic_memory.schemas import ProjectIndexStatusResponse, ProjectInfoResponse
from basic_memory.schemas.project_info import ProjectItem, ProjectList, ProjectStatusResponse
from basic_memory.schemas.v2 import ProjectLookupKind, ProjectResolveResponse
from basic_memory.schemas.v2.project_changes import (
    CursorAheadOfHeadDetail,
    ProjectChangesResponse,
)
from basic_memory.schemas.doctor import ProjectDoctorReport


class ProjectClient:
    """Typed client for project management operations.

    Centralizes:
    - API path construction for project endpoints
    - Response validation via Pydantic models
    - Consistent error handling through call_* utilities

    Note: This client does not require a project_id since it operates
    across projects.

    Usage:
        async with get_client() as http_client:
            client = ProjectClient(http_client)
            projects = await client.list_projects()
    """

    def __init__(self, http_client: AsyncClient):
        """Initialize the project client.

        Args:
            http_client: HTTPX AsyncClient for making requests
        """
        self.http_client = http_client

    async def list_projects(self) -> ProjectList:
        """List all available projects.

        Returns:
            ProjectList with all projects and default project name

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_get

        response = await call_get(
            self.http_client,
            "/v2/projects/",
        )
        return ProjectList.model_validate(response.json())

    async def get_project(self, project_external_id: str) -> ProjectItem:
        """Get one project by its external ID.

        The cross-project mover reads this to learn the project's own mutation
        policy: the project answers for itself, so a Cloud or older server that
        does not report the field validates with the default (off).

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_get

        response = await call_get(
            self.http_client,
            f"/v2/projects/{project_external_id}",
        )
        return ProjectItem.model_validate(response.json())

    async def create_project(self, project_data: dict[str, Any]) -> ProjectStatusResponse:
        """Create a new project.

        Args:
            project_data: Project creation data (name, path, set_default)

        Returns:
            ProjectStatusResponse with creation result

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_post

        response = await call_post(
            self.http_client,
            "/v2/projects/",
            json=project_data,
        )
        return ProjectStatusResponse.model_validate(response.json())

    async def delete_project(
        self, project_external_id: str, delete_notes: bool = False
    ) -> ProjectStatusResponse:
        """Delete a project by its external ID.

        Args:
            project_external_id: Project external ID (UUID)
            delete_notes: If True, also delete project files from disk

        Returns:
            ProjectStatusResponse with deletion result

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_delete

        url = f"/v2/projects/{project_external_id}"
        if delete_notes:
            url += "?delete_notes=true"
        response = await call_delete(
            self.http_client,
            url,
        )
        return ProjectStatusResponse.model_validate(response.json())

    async def resolve_project(self, identifier: str) -> ProjectResolveResponse:
        """Resolve a project name/permalink/external id to its full project record.

        This sends the compatibility body ``{"identifier": identifier}``, which
        every released server understands.

        Args:
            identifier: Project external id, name or permalink

        Returns:
            ProjectResolveResponse with project metadata

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_query

        response = await call_query(
            self.http_client,
            "/v2/projects/resolve",
            json={"identifier": identifier},
        )
        return ProjectResolveResponse.model_validate(response.json())

    async def resolve_project_by_kind(
        self, kind: ProjectLookupKind, value: str
    ) -> ProjectResolveResponse:
        """Resolve a project by an identifier whose kind the caller already knows.

        Rollout boundary: a server released before the typed contract answers 422,
        and Basic Memory Cloud forwards only the legacy body until
        basic-memory-cloud#12690 authorizes the typed shape, so no call site uses
        this yet. Callers on the same revision (local ASGI) may.

        Args:
            kind: Which identifier ``value`` is: external_id, permalink or name
            value: The identifier, looked up as exactly that kind

        Returns:
            ProjectResolveResponse with project metadata

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_query

        response = await call_query(
            self.http_client,
            "/v2/projects/resolve",
            json={"kind": kind, "value": value},
        )
        return ProjectResolveResponse.model_validate(response.json())

    async def set_default(self, project_external_id: str) -> ProjectStatusResponse:
        """Set a project as the default.

        Args:
            project_external_id: Project external ID (UUID)

        Returns:
            ProjectStatusResponse with result

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_put

        response = await call_put(
            self.http_client,
            f"/v2/projects/{project_external_id}/default",
        )
        return ProjectStatusResponse.model_validate(response.json())

    async def update_project(
        self, project_external_id: str, data: dict[str, Any]
    ) -> ProjectStatusResponse:
        """Update a project's configuration (e.g. path).

        Args:
            project_external_id: Project external ID (UUID)
            data: Fields to update

        Returns:
            ProjectStatusResponse with update result

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_patch

        response = await call_patch(
            self.http_client,
            f"/v2/projects/{project_external_id}",
            json=data,
        )
        return ProjectStatusResponse.model_validate(response.json())

    async def index(
        self,
        project_external_id: str,
        force_full: bool = False,
        run_in_background: bool = True,
    ) -> dict[str, Any]:
        """Trigger a project indexing operation.

        Args:
            project_external_id: Project external ID (UUID)
            force_full: If True, request a full project index run
            run_in_background: If True, return immediately; if False, wait for completion

        Returns:
            Raw response dict — background mode returns {"message": ...},
            foreground mode returns a project-index run summary.

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_post

        url = f"/v2/projects/{project_external_id}/index"
        params = []
        if force_full:
            params.append("force_full=true")
        if not run_in_background:
            params.append("run_in_background=false")
        if params:
            url += "?" + "&".join(params)
        response = await call_post(self.http_client, url)
        return response.json()

    async def get_status(self, project_external_id: str) -> ProjectIndexStatusResponse:
        """Get the current project-index observation for a project.

        Args:
            project_external_id: Project external ID (UUID)

        Returns:
            ProjectIndexStatusResponse describing observed indexable files

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_get

        response = await call_get(
            self.http_client,
            f"/v2/projects/{project_external_id}/status",
        )
        return ProjectIndexStatusResponse.model_validate(response.json())

    async def list_changes(
        self, project_external_id: str, *, after: int, limit: int
    ) -> ProjectChangesResponse | CursorAheadOfHeadDetail:
        """Read one page of the project's change journal after a position.

        A cursor past the journal's head is an answer, not a failure: the journal it
        came from is gone (a restored database), and the caller resets to the head.

        Raises:
            ToolError: If the request fails for any other reason
        """
        from fastmcp.exceptions import ToolError

        from basic_memory.mcp.api_calls import call_get

        try:
            response = await call_get(
                self.http_client,
                f"/v2/projects/{project_external_id}/changes",
                params={"after": after, "limit": limit},
                client_name="project",
                operation="list_changes",
                path_template="/v2/projects/{project_id}/changes",
            )
        except ToolError as error:
            cause = error.__cause__
            if isinstance(cause, HTTPStatusError) and cause.response.status_code == 409:
                return CursorAheadOfHeadDetail.model_validate(cause.response.json()["detail"])
            raise
        return ProjectChangesResponse.model_validate(response.json())

    async def get_doctor_report(self, project_external_id: str) -> ProjectDoctorReport:
        """Report a project's problems and their repairs without changing the project."""
        from basic_memory.mcp.api_calls import call_get

        response = await call_get(self.http_client, f"/v2/projects/{project_external_id}/doctor")
        return ProjectDoctorReport.model_validate(response.json())

    async def get_info(self, project_external_id: str) -> ProjectInfoResponse:
        """Get detailed project information and statistics.

        Args:
            project_external_id: Project external ID (UUID)

        Returns:
            ProjectInfoResponse with project details

        Raises:
            ToolError: If the request fails
        """
        from basic_memory.mcp.api_calls import call_get

        response = await call_get(
            self.http_client,
            f"/v2/projects/{project_external_id}/info",
        )
        return ProjectInfoResponse.model_validate(response.json())
