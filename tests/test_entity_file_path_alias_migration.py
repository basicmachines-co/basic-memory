"""Migration 0047 backfills the entity file path alias on SQLite and Postgres."""

from importlib import import_module

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from basic_memory.utils import file_path_alias, file_path_conflict_keys
from tests.test_entity_file_path_conflict_keys_migration import (
    _alembic_config,
    migration_database,  # noqa: F401 - pytest fixture
)

migration = import_module("basic_memory.alembic.versions.0047_store_entity_file_path_alias")
PREVIOUS_REVISION = str(migration.down_revision)

# Case, underscore, accent, and CJK variants, plus a non-markdown file.
SEEDED_PATHS = [
    "notes/Foo_Bar.md",
    "Notes/Café Menu.md",
    "中文/测试_文档.md",
    "files/My_Image.png",
]
# Enough extra rows that the backfill pages through several id-ordered batches.
SEEDED_PATHS += [f"bulk/Note_{index}.md" for index in range(2 * migration.BACKFILL_BATCH_SIZE + 5)]


def _seed(engine: Engine, paths: list[str]) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO project (id, external_id, name, permalink, path, is_active, "
                "created_at, updated_at) VALUES (1, 'project-1', 'main', 'main', '/tmp/main', "
                "true, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
        connection.execute(
            text(
                "INSERT INTO entity (id, external_id, title, note_type, content_type, "
                "project_id, permalink, file_path, file_path_key, file_path_permalink, "
                "created_at, updated_at) VALUES (:id, :external_id, 'Note', 'note', "
                ":content_type, 1, :permalink, :file_path, :path_key, :path_permalink, "
                "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            ),
            [
                {
                    "id": index,
                    "external_id": f"entity-{index}",
                    "content_type": "text/markdown" if path.endswith(".md") else "image/png",
                    "permalink": f"main/stored-{index}" if path.endswith(".md") else None,
                    "file_path": path,
                    "path_key": file_path_conflict_keys(path).path_key,
                    "path_permalink": file_path_conflict_keys(path).permalink,
                }
                for index, path in enumerate(paths, start=1)
            ],
        )


def test_upgrade_backfills_file_path_alias_for_existing_rows(
    migration_database: tuple[str, Engine],  # noqa: F811
) -> None:
    database_url, engine = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, PREVIOUS_REVISION)
    _seed(engine, SEEDED_PATHS)

    command.upgrade(config, migration.revision)

    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT file_path, file_path_alias FROM entity ORDER BY id")
        ).all()
        columns = {column["name"]: column for column in inspect(connection).get_columns("entity")}
        indexes = {
            index["name"]: index["column_names"]
            for index in inspect(connection).get_indexes("entity")
        }

    assert [row[0] for row in rows] == SEEDED_PATHS
    for file_path, alias in rows:
        assert alias == file_path_alias(file_path), file_path
    assert not columns["file_path_alias"]["nullable"]
    assert indexes[migration.INDEX_NAME] == ["project_id", "file_path_alias"]


def test_downgrade_drops_file_path_alias(
    migration_database: tuple[str, Engine],  # noqa: F811
) -> None:
    database_url, engine = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, migration.revision)
    command.downgrade(config, PREVIOUS_REVISION)

    with engine.connect() as connection:
        columns = [column["name"] for column in inspect(connection).get_columns("entity")]
        indexes = [index["name"] for index in inspect(connection).get_indexes("entity")]

    assert "file_path_alias" not in columns
    assert len(columns) == len(set(columns)), f"entity has duplicated columns: {columns}"
    assert migration.INDEX_NAME not in indexes


def test_a_postgres_retry_backfills_every_row_again(
    migration_database: tuple[str, Engine],  # noqa: F811
    db_backend: str,
) -> None:
    """A rerun of 0047 recomputes every alias: empty ones and stale non-empty ones alike."""
    if db_backend != "postgres":
        # SQLite runs 0047 in one transaction, so a failure leaves nothing to retry.
        pytest.skip("only the Postgres upgrade commits partway and can be retried")
    database_url, engine = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, migration.revision)

    # Rows inserted without the column, as code that predates 0047 writes them: alias ''.
    _seed(engine, SEEDED_PATHS)
    with engine.begin() as connection:
        connection.execute(text("UPDATE entity SET file_path_alias = 'stale' WHERE id = 1"))

    command.stamp(config, PREVIOUS_REVISION)
    command.upgrade(config, migration.revision)

    with engine.connect() as connection:
        rows = connection.execute(text("SELECT file_path, file_path_alias FROM entity")).all()
    assert len(rows) == len(SEEDED_PATHS)
    for file_path, alias in rows:
        assert alias == file_path_alias(file_path), file_path
