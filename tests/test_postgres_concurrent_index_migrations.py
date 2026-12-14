"""Postgres migrations from 0047 on build every index CONCURRENTLY.

A plain CREATE INDEX blocks writes to its table for the whole build, and inside the
migration transaction until it commits. Hosted tenants keep writing while they migrate,
so this test runs every migration from 0047 to head and fails on any index statement that
is not concurrent, including ones added by future migrations.
"""

import re
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from alembic import command
from sqlalchemy import event, text
from sqlalchemy.engine import Engine

from tests.test_entity_file_path_conflict_keys_migration import (
    _alembic_config,
    migration_database,  # noqa: F401 - pytest fixture
)

# The last revision before the rule; every revision after it must follow it.
LAST_REVISION_BEFORE_RULE = "0046"
# The last revision that owns the tested indexes: 0047 builds the alias index and 0048 the two
# search_index ones. A retry replay stops here because replaying a later revision would rerun its
# DDL on an already-upgraded schema (0049's ADD COLUMN author raises DuplicateColumnError), and
# 0049 must stay strict rather than learn to skip its own work.
LAST_INDEX_REVISION = "0048"
CONCURRENT_INDEXES = (
    "ix_entity_project_file_path_alias",
    "ix_search_index_entity_id",
    "ix_search_index_relation_from_id",
)
CREATE_INDEX = re.compile(r"\bCREATE\s+(UNIQUE\s+)?INDEX\b", re.IGNORECASE)


@pytest.fixture(autouse=True)
def postgres_only(db_backend: str) -> None:
    if db_backend != "postgres":
        pytest.skip("CONCURRENTLY applies to Postgres migrations only")


@contextmanager
def recorded_statements() -> Iterator[list[str]]:
    """Record every SQL statement any engine sends while the block runs."""
    statements: list[str] = []

    # The migration engine is created inside alembic's env.py, so listen on the class.
    def record(conn, cursor, statement, parameters, context, executemany) -> None:
        statements.append(statement)

    event.listen(Engine, "before_cursor_execute", record)
    try:
        yield statements
    finally:
        event.remove(Engine, "before_cursor_execute", record)


def _invalid_indexes(engine: Engine) -> set[str]:
    with engine.connect() as connection:
        rows = connection.execute(
            text(
                "SELECT c.relname FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid "
                "WHERE c.relname = ANY(:names) AND i.indisvalid"
            ),
            {"names": list(CONCURRENT_INDEXES)},
        ).all()
    return set(CONCURRENT_INDEXES) - {row[0] for row in rows}


def test_migrations_from_0047_create_indexes_concurrently(
    migration_database: tuple[str, Engine],  # noqa: F811
) -> None:
    database_url, _ = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, LAST_REVISION_BEFORE_RULE)

    with recorded_statements() as statements:
        command.upgrade(config, "head")

    index_statements = [statement for statement in statements if CREATE_INDEX.search(statement)]
    assert index_statements, "expected the migrations to create indexes"
    plain = [statement for statement in index_statements if "CONCURRENTLY" not in statement.upper()]
    assert not plain, f"Postgres migrations must CREATE INDEX CONCURRENTLY: {plain}"


def test_a_retry_rebuilds_an_index_a_failed_concurrent_build_left_invalid(
    migration_database: tuple[str, Engine],  # noqa: F811
) -> None:
    database_url, engine = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, LAST_INDEX_REVISION)

    # A cancelled or failed CREATE INDEX CONCURRENTLY leaves exactly this behind: the
    # index exists under its name and Postgres marks it invalid.
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE pg_index SET indisvalid = false "
                "WHERE indexrelid = ANY(ARRAY[:a, :b, :c]::regclass[])"
            ),
            dict(zip("abc", CONCURRENT_INDEXES, strict=True)),
        )
    assert _invalid_indexes(engine) == set(CONCURRENT_INDEXES)

    # The failed run never recorded these revisions, so the retry runs them again. It stops at
    # LAST_INDEX_REVISION so it replays only the index-owning revisions after the stamp.
    command.stamp(config, LAST_REVISION_BEFORE_RULE)
    command.upgrade(config, LAST_INDEX_REVISION)

    assert _invalid_indexes(engine) == set()
