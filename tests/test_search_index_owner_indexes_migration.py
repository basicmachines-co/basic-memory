"""Migration 0048 indexes search_index owner columns on Postgres."""

from importlib import import_module

import pytest
from alembic import command
from sqlalchemy import inspect
from sqlalchemy.engine import Engine

from tests.test_entity_file_path_conflict_keys_migration import (
    _alembic_config,
    migration_database,  # noqa: F401 - pytest fixture
)

migration = import_module("basic_memory.alembic.versions.0048_index_search_index_owner_columns")
PREVIOUS_REVISION = str(migration.down_revision)


def _search_index_indexes(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        return {str(index["name"]) for index in inspect(connection).get_indexes("search_index")}


def test_upgrade_and_downgrade_owner_indexes(
    migration_database: tuple[str, Engine],  # noqa: F811
    db_backend: str,
) -> None:
    if db_backend != "postgres":
        # SQLite's search_index is an FTS5 virtual table built at runtime, not by
        # migrations, and cannot carry ordinary indexes; the migration skips it.
        pytest.skip("search_index owner indexes exist only on Postgres")
    database_url, engine = migration_database
    config = _alembic_config(database_url)

    command.upgrade(config, migration.revision)
    upgraded = _search_index_indexes(engine)
    command.downgrade(config, PREVIOUS_REVISION)
    downgraded = _search_index_indexes(engine)

    assert set(migration.INDEX_NAMES) <= upgraded, upgraded
    assert not set(migration.INDEX_NAMES) & downgraded, downgraded
