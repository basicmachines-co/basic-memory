"""SQL that leaves the wiki projector's own files out of a search.

The wiki projector rewrites ``index.md`` and ``log.md`` after every accepted change.
Recent activity is ordered by edit time, so in a project with little real writing
those two files fill the list and make the project look busy when no note changed.

A file is the projector's when the same three facts hold that
``local_wiki_projection._is_projector_owned`` checks on disk: its name is one of
the reserved filenames, its frontmatter says the projector generated it, and it
carries the projector's profile. Matching on the name alone would also hide a note
a person called ``index.md``, which must keep showing up.

Only the ``entity`` table holds the frontmatter (``search_index.metadata`` keeps the
note type and nothing else), so the rule resolves each search row through its owning
entity. As in ``note_type_filters``, the subquery is non-correlated: a correlated
``EXISTS`` beside an FTS5 ``MATCH`` is refused by SQLite. The name test uses
``SUBSTR``/``LENGTH`` because both engines spell them the same way and both compare
case-sensitively, the way the projector's own check does.
"""

from __future__ import annotations

from typing import Any

from basic_memory.runtime.wiki_projector_identity import (
    RESERVED_WIKI_FILENAMES,
    WIKI_PROFILE,
    WIKI_PROJECTOR_NAME,
)
from basic_memory.repository.search_scope import ProjectScope

SEARCH_TABLE = "search_index"

# The alias the owning note carries inside the subquery.
_OWNER = "projector_owner"

# Each dialect's expressions for the two frontmatter fields the projector writes.
SQLITE_PROJECTOR_GENERATED_BY = f"json_extract({_OWNER}.entity_metadata, '$.generated.by')"
SQLITE_PROJECTOR_PROFILE = f"json_extract({_OWNER}.entity_metadata, '$.bm.profile')"
POSTGRES_PROJECTOR_GENERATED_BY = f"({_OWNER}.entity_metadata::jsonb -> 'generated' ->> 'by')"
POSTGRES_PROJECTOR_PROFILE = f"({_OWNER}.entity_metadata::jsonb -> 'bm' ->> 'profile')"


def _reserved_name_condition(params: dict[str, Any]) -> str:
    """The file is a reserved filename at the project root or in any folder."""
    alternatives: list[str] = []
    for index, filename in enumerate(sorted(RESERVED_WIKI_FILENAMES)):
        exact = f"projector_file_{index}"
        suffix = f"projector_suffix_{index}"
        params[exact] = filename
        params[suffix] = f"/{filename}"
        alternatives.append(f"{_OWNER}.file_path = :{exact}")
        # The last len(filename) + 1 characters, the slash included.
        alternatives.append(
            f"SUBSTR({_OWNER}.file_path, LENGTH({_OWNER}.file_path) - {len(filename)}) = :{suffix}"
        )
    return f"({' OR '.join(alternatives)})"


def build_projector_owned_exclusion(
    params: dict[str, Any],
    *,
    scope: ProjectScope,
    generated_by_value: str,
    profile_value: str,
) -> str:
    """Build the WHERE-clause fragment that drops rows of projector-owned files.

    Every row of such a file goes, not only its entity row: an observation or a
    relation the projector wrote is churn of the same kind. Binds are added to
    ``params`` in place, and the owner is restricted to ``scope`` like every other
    subquery in the search statement.
    """
    params["projector_name"] = WIKI_PROJECTOR_NAME
    params["projector_profile"] = WIKI_PROFILE
    owner_scope = scope.predicate(f"{_OWNER}.project_id", params)
    return (
        f"({SEARCH_TABLE}.project_id, {SEARCH_TABLE}.entity_id) NOT IN (\n"
        f"  SELECT {_OWNER}.project_id, {_OWNER}.id\n"
        f"    FROM entity AS {_OWNER}\n"
        f"   WHERE {owner_scope}\n"
        f"     AND {_reserved_name_condition(params)}\n"
        f"     AND {generated_by_value} = :projector_name\n"
        f"     AND {profile_value} = :projector_profile)"
    )
