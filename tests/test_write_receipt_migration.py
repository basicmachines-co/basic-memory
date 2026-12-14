"""The write receipt migration upgrades and downgrades on both backends."""

import pytest
from alembic import command
from sqlalchemy import inspect

from tests.test_entity_file_path_conflict_keys_migration import (
    _alembic_config,
    migration_database,  # noqa: F401 - imported so this module can ask for it
)

RECEIPT_COLUMNS = {
    "id",
    "project_id",
    "idempotency_key",
    "operation",
    "payload_hash",
    "claim_token",
    "status",
    "response",
    "created_at",
}


@pytest.fixture(name="receipt_migration_database")
def _receipt_migration_database(request: pytest.FixtureRequest):
    """The shared migration database (SQLite or Postgres), under a name this module owns."""
    return request.getfixturevalue("migration_database")


def test_write_receipt_migration_upgrades_and_downgrades(receipt_migration_database):
    database_url, engine = receipt_migration_database
    config = _alembic_config(database_url)

    command.upgrade(config, "head")

    assert "write_receipt" in set(inspect(engine).get_table_names())

    # Trigger: the revision runs again on a database that already has the table.
    # Why: a retry after a failed build stamps back and re-runs the revisions above it, and a
    # bare create_table would fail with DuplicateTable instead of finishing the retry.
    # Outcome: the upgrade is a no-op instead of an error.
    command.stamp(config, "0049")
    command.upgrade(config, "head")
    assert "write_receipt" in set(inspect(engine).get_table_names())
    columns = {column["name"] for column in inspect(engine).get_columns("write_receipt")}
    assert columns == RECEIPT_COLUMNS

    # The key is unique per project: two projects may use the same key for their own writes.
    unique_constraints = inspect(engine).get_unique_constraints("write_receipt")
    assert [
        constraint["column_names"]
        for constraint in unique_constraints
        if constraint["column_names"] is not None
    ] == [["project_id", "idempotency_key"]]
    assert [
        foreign_key["referred_table"]
        for foreign_key in inspect(engine).get_foreign_keys("write_receipt")
    ] == ["project"]

    command.downgrade(config, "0049")
    assert "write_receipt" not in set(inspect(engine).get_table_names())

    # Downgrading must leave a database the previous revision can upgrade again.
    command.upgrade(config, "head")
    assert "write_receipt" in set(inspect(engine).get_table_names())
