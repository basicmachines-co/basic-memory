"""Utilities for converting between markdown and entity models."""

import uuid
from pathlib import Path
from typing import Optional

from basic_memory.file_utils import (
    build_post,
    dump_frontmatter,
    has_frontmatter,
    parse_frontmatter,
    remove_frontmatter,
)
from basic_memory.markdown import EntityMarkdown
from basic_memory.markdown.entity_parser import normalize_frontmatter_metadata
from basic_memory.models import Entity
from basic_memory.models import Observation as ObservationModel
from basic_memory.schemas.base import Entity as EntitySchema
from basic_memory.schemas.document import derive_document_note_external_id


def entity_model_from_markdown(
    file_path: Path,
    markdown: EntityMarkdown,
    entity: Optional[Entity] = None,
    project_id: Optional[int] = None,
) -> Entity:
    """
    Convert markdown entity to model. Does not include relations.

    Args:
        file_path: Path to the markdown file
        markdown: Parsed markdown entity
        entity: Optional existing entity to update
        project_id: Project ID for new observations (uses entity.project_id if not provided)

    Returns:
        Entity model populated from markdown

    Raises:
        ValueError: If required datetime fields are missing from markdown
    """

    if not markdown.created or not markdown.modified:  # pragma: no cover
        raise ValueError("Both created and modified dates are required in markdown")

    # Create or update entity
    model = entity or Entity()

    # Ensure external_id is set for new entities
    # SQLAlchemy's Python-side default may not always evaluate,
    # so we explicitly set it here for reliability (fixes #512)
    if not model.external_id:
        # Generated document ledgers refer to an identity derived from the source.
        # Validate its source identity before constructing the indexed representation;
        # ordinary notes retain random IDs and existing entities keep their identity.
        if markdown.frontmatter.metadata.get("schema") == "schema/document-extraction":
            match markdown.frontmatter.metadata.get("source"):
                case {"entity_external_id": str(source_id)}:
                    model.external_id = derive_document_note_external_id(uuid.UUID(source_id))
                case _:
                    raise ValueError("Generated document is missing its source entity identity")
        else:
            model.external_id = str(uuid.uuid4())

    # Update basic fields
    model.title = markdown.frontmatter.title
    model.note_type = markdown.frontmatter.type
    # Only update permalink if it exists in frontmatter, otherwise preserve existing
    if markdown.frontmatter.permalink is not None:
        model.permalink = markdown.frontmatter.permalink
    model.file_path = file_path.as_posix()
    model.content_type = "text/markdown"
    model.created_at = markdown.created
    model.updated_at = markdown.modified

    # Handle metadata - normalize values and filter None (preserve structured data)
    metadata = normalize_frontmatter_metadata(markdown.frontmatter.metadata or {})
    model.entity_metadata = {k: v for k, v in metadata.items() if v is not None}

    # Get project_id from entity if not provided
    obs_project_id = project_id or (model.project_id if hasattr(model, "project_id") else None)

    # Convert observations
    model.observations = [
        ObservationModel(
            project_id=obs_project_id,
            content=obs.content,
            category=obs.category,
            context=obs.context,
            tags=obs.tags,
        )
        for obs in markdown.observations
    ]

    return model


def schema_to_markdown(
    schema: EntitySchema,
    *,
    permalink: str,
    existing_metadata: dict[str, object] | None = None,
) -> str:
    """Render a note write with canonical frontmatter and the submitted body."""
    content = schema.content or ""
    entity_metadata = dict(schema.entity_metadata or {})
    body_separator = "\n"
    if has_frontmatter(content):
        entity_metadata = {**parse_frontmatter(content), **entity_metadata}
        content = remove_frontmatter(content, strip=False)
        # The submitted body already includes any separator after the closing fence.
        body_separator = ""

    for field in ("type", "title", "permalink"):
        entity_metadata.pop(field, None)

    metadata: dict[str, object] = {"title": schema.title, "type": schema.note_type}
    if permalink:
        metadata["permalink"] = permalink
    metadata.update(entity_metadata)

    if existing_metadata is not None:
        metadata = {**existing_metadata, **metadata, "permalink": permalink}

    return dump_frontmatter(build_post(content, metadata), body_separator=body_separator)
