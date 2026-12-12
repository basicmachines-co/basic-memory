"""API persistence of whitespace in the Markdown note body."""

from pathlib import Path

import pytest
from httpx import AsyncClient

from basic_memory.models.project import Project


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["create", "replace"])
@pytest.mark.parametrize(
    ("frontmatter", "separator"),
    [
        pytest.param("", "\n", id="body-only"),
        pytest.param("---\ntitle: Example\n---\n\n", "\n", id="blank-separator"),
        pytest.param("---\ntitle: Example\n---\n", "", id="no-separator"),
        pytest.param("---\r\ntitle: Example\r\n---\r\n\r\n", "\r\n", id="crlf-separator"),
    ],
)
async def test_api_write_preserves_note_body_whitespace(
    client: AsyncClient,
    test_project: Project,
    v2_project_url: str,
    operation: str,
    frontmatter: str,
    separator: str,
) -> None:
    notes_url = f"{v2_project_url}/knowledge/entities"
    body = "    indented code\r\n    more\r\n\r\nText.  \r\n\r\n"
    request = {"title": "Example", "directory": "notes", "content": frontmatter + body}

    if operation == "create":
        response = await client.post(notes_url, json=request, params={"fast": False})
    else:
        created = await client.post(notes_url, json={**request, "content": "Original"})
        assert created.status_code == 202, created.text
        note_url = f"{notes_url}/{created.json()['external_id']}"
        response = await client.put(note_url, json=request, params={"fast": False})

    assert response.status_code == 202, response.text
    note_path = Path(test_project.path) / response.json()["file_path"]
    _, stored_body = note_path.read_bytes().split(b"\n---\n", 1)
    assert stored_body == (separator + body).encode("utf-8")
