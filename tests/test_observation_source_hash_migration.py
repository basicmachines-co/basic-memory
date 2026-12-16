"""Existing observations stay readable across the incremental indexing migration."""

from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from tests.test_entity_file_path_conflict_keys_migration import (
    _alembic_config,
    _seed,
    migration_database,  # noqa: F401
)


def test_observation_hash_upgrade_leaves_existing_rows_unhashed(
    migration_database: tuple[str, Engine],  # noqa: F811
) -> None:
    url, engine = migration_database
    config = _alembic_config(url)
    # Seed before the path-key migration fills the required Postgres columns.
    command.upgrade(config, "0042")
    _seed(engine, ["note.md"])
    command.upgrade(config, "0049")
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO observation (project_id, entity_id, content, category) "
                "VALUES (1, 1, 'Older fact', 'note')"
            )
        )
    command.upgrade(config, "0050")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT content, source_hash FROM observation")).one() == (
            "Older fact",
            None,
        )

    command.upgrade(config, "0051")
    with engine.connect() as connection:
        assert connection.execute(
            text("SELECT created_at, created_at_inferred FROM observation")
        ).one() == (None, None)
    command.downgrade(config, "0049")
    assert "source_hash" not in {c["name"] for c in inspect(engine).get_columns("observation")}
