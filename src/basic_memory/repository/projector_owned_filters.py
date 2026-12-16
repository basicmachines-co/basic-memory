"""Exclude generated pages using the same filename and stamps as is_projector_document.

The owning entity holds the frontmatter for all of its search rows, including
observations and relations. Keep the subquery independent of the outer FTS5 scan.
"""

from basic_memory.repository.search_scope import ProjectScope
from basic_memory.runtime.wiki_projector_identity import (
    RESERVED_WIKI_FILENAMES,
    WIKI_PROFILE,
    WIKI_PROJECTOR_NAME,
)

_OWNER = "projector_owner"

SQLITE_PROJECTOR_GENERATED_BY = f"json_extract({_OWNER}.entity_metadata, '$.generated.by')"
SQLITE_PROJECTOR_PROFILE = f"json_extract({_OWNER}.entity_metadata, '$.bm.profile')"
POSTGRES_PROJECTOR_GENERATED_BY = f"({_OWNER}.entity_metadata::jsonb -> 'generated' ->> 'by')"
POSTGRES_PROJECTOR_PROFILE = f"({_OWNER}.entity_metadata::jsonb -> 'bm' ->> 'profile')"


def _reserved_name_condition(params: dict[str, object]) -> str:
    """The file is a reserved filename at the project root or in any folder."""
    alternatives: list[str] = []
    for index, filename in enumerate(sorted(RESERVED_WIKI_FILENAMES)):
        exact = f"projector_file_{index}"
        suffix = f"projector_suffix_{index}"
        params[exact] = filename
        params[suffix] = f"/{filename}"
        alternatives.append(f"{_OWNER}.file_path = :{exact}")
        # A case-sensitive suffix with a slash keeps my-index.md and Index.md visible.
        alternatives.append(
            f"SUBSTR({_OWNER}.file_path, LENGTH({_OWNER}.file_path) - {len(filename)}) = :{suffix}"
        )
    return f"({' OR '.join(alternatives)})"


def build_projector_owned_exclusion(
    params: dict[str, object],
    *,
    scope: ProjectScope,
    generated_by_value: str,
    profile_value: str,
) -> str:
    """Bind the ownership stamps and limit the lookup to the requested projects."""
    params["projector_name"] = WIKI_PROJECTOR_NAME
    params["projector_profile"] = WIKI_PROFILE
    owner_scope = scope.predicate(f"{_OWNER}.project_id", params)
    # Entity IDs are non-null primary keys across projects. With a composite
    # NOT IN, SQLite scans the excluded pairs for each unmatched user note.
    return f"""search_index.entity_id NOT IN (
        SELECT {_OWNER}.id
        FROM entity AS {_OWNER}
        WHERE {owner_scope}
          AND {_reserved_name_condition(params)}
          AND {generated_by_value} = :projector_name
          AND {profile_value} = :projector_profile
    )"""
