"""Guard the cost of excluding generated pages from recent activity on SQLite."""

import sqlite3
from contextlib import closing

from basic_memory.models.search import CREATE_SEARCH_INDEX
from basic_memory.repository.search_query import PreparedSearchQuery
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.sqlite_search_query import compile_fts_filter


def test_recent_exclusion_scales_with_notes_and_generated_pages() -> None:
    # Count SQLite VM work instead of wall time. Quadrupling both populations
    # should cost roughly 4x, even when most recent rows are user notes.
    small = _recent_query_work(500)
    large = _recent_query_work(2000)
    assert large < 8 * small


def _recent_query_work(notes: int) -> int:
    compiled = compile_fts_filter(
        ProjectScope.single(1),
        PreparedSearchQuery(exclude_projector_owned=True),
        entity_columns=(),
    )
    generated = '{"generated":{"by":"Basic Memory Wiki Projector"},"bm":{"profile":"wiki/1"}}'
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE entity (id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, "
            "file_path TEXT, entity_metadata TEXT)"
        )
        db.execute(str(CREATE_SEARCH_INDEX))
        db.executemany(
            "INSERT INTO entity VALUES (?, 1, ?, ?)",
            ((i, f"{i}/index.md", generated if i % 5 == 0 else "{}") for i in range(1, notes + 1)),
        )
        db.execute(
            "INSERT INTO search_index(project_id, entity_id) SELECT project_id, id FROM entity"
        )

        steps = 0

        def count_work() -> int:
            nonlocal steps
            steps += 1
            return 0

        db.set_progress_handler(count_work, 1000)
        count = db.execute(
            f"SELECT count(*) FROM {compiled.from_clause} WHERE {compiled.where_clause}",
            compiled.params,
        ).fetchone()[0]
        assert count == notes - notes // 5
        return steps
