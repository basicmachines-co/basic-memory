"""Migration 0049 adds the trusted note-change author column on both backends.

Existing rows stay NULL: the label lives in Cloud's control plane, so there is
nothing in this database to fill it from.
"""

from importlib import import_module

from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests.test_entity_file_path_conflict_keys_migration import (  # noqa: F401 (fixture)
    _alembic_config,
    migration_database,
)

migration = import_module("basic_memory.alembic.versions.0049_record_note_change_author")
PREVIOUS_REVISION = str(migration.down_revision)
TABLE = "accepted_project_note_change"


def _seed(engine) -> None:
    """One journal row as the journal could write it before the author column existed."""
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
                "INSERT INTO accepted_project_note_change (id, project_id, project_external_id, "
                "partition_position, entity_id, note_external_id, permalink, title, operation, "
                "file_path, accepted_at, source, actor_user_profile_id, actor_kind, actor_name) "
                "VALUES (1, 1, 'project-1', 1, 1, 'note-1', 'main/note-1', 'Note', 'updated', "
                "'notes/note-1.md', '2026-12-01 00:00:00', 'update_note', "
                "'22222222-2222-4222-8222-222222222222', 'agent', 'board-key')"
            )
        )


def test_upgrade_adds_a_nullable_author_and_leaves_existing_rows_null(
    migration_database: tuple[str, Engine],  # noqa: F811 (fixture)
) -> None:
    database_url, engine = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, PREVIOUS_REVISION)
    _seed(engine)

    command.upgrade(config, migration.revision)

    with engine.connect() as connection:
        columns = {column["name"]: column for column in inspect(connection).get_columns(TABLE)}
        [row] = connection.execute(text(f"SELECT author FROM {TABLE}")).all()

    assert "author" in columns
    assert columns["author"]["nullable"]
    # The pre-existing row keeps its origin and gains no name it never had.
    assert row[0] is None


def test_downgrade_drops_the_author_column(
    migration_database: tuple[str, Engine],  # noqa: F811 (fixture)
) -> None:
    database_url, engine = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, migration.revision)

    command.downgrade(config, PREVIOUS_REVISION)

    with engine.connect() as connection:
        columns = [column["name"] for column in inspect(connection).get_columns(TABLE)]

    assert "author" not in columns
