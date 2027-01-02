"""Migration 0052 queues notes embedded with a model that truncated their chunks."""

from importlib import import_module

import pytest
from alembic import command
from sqlalchemy import inspect, text
from sqlalchemy.engine import Engine

from basic_memory.models.search import CREATE_SQLITE_SEARCH_VECTOR_CHUNKS
from tests.test_entity_file_path_conflict_keys_migration import (  # noqa: F401 (fixture)
    _alembic_config,
    migration_database,
)

migration = import_module("basic_memory.alembic.versions.0052_reembed_truncated_chunks")
PREVIOUS_REVISION = str(migration.down_revision)

MULTILINGUAL = (
    "FastEmbedEmbeddingProvider:sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2:384"
)
ENGLISH = "FastEmbedEmbeddingProvider:sentence-transformers/all-MiniLM-L6-v2:384"
EMBEDDED_WITH = {
    "multilingual": MULTILINGUAL,
    "english": ENGLISH,
    "prefixed": f"PrefixingEmbeddingProvider:{MULTILINGUAL}:document_prefix_sha256=a:query_prefix_sha256=-",
    "default-model": "FastEmbedEmbeddingProvider:bge-small-en-v1.5:384",
    "hosted": "LiteLLMEmbeddingProvider:sentence-transformers/all-MiniLM-L6-v2:384",
    "never-embedded": None,
    "very-long": MULTILINGUAL,
    "only-short-facts": MULTILINGUAL,
    "many-short-facts": MULTILINGUAL,
}
# Lengths of each note's chunks; a note not listed here has one long chunk.
CHUNK_LENGTHS = {
    "very-long": [900] * 14,
    "only-short-facts": [40] * 3,
    "many-short-facts": [900] + [40] * 40,
}


def _seed(engine: Engine) -> None:
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO project (id, external_id, name, permalink, path, is_active, "
                "created_at, updated_at) VALUES (1, 'project-1', 'main', 'main', '/tmp/main', "
                "true, '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
        for entity_id, (name, model) in enumerate(EMBEDDED_WITH.items(), start=1):
            connection.execute(
                text(
                    "INSERT INTO entity (id, external_id, title, note_type, content_type, "
                    "project_id, file_path, file_path_key, file_path_permalink, file_path_alias, "
                    "checksum, created_at, updated_at) VALUES (:id, :name, :name, 'note', "
                    "'text/markdown', 1, :name, :name, :name, :name, 'c', "
                    "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                ),
                {"id": entity_id, "name": name},
            )
            if model is None:
                continue
            connection.execute(
                text(
                    "INSERT INTO search_vector_chunks (entity_id, project_id, chunk_key, "
                    "chunk_text, source_hash, source_type, source_row_id, chunk_index, "
                    "entity_fingerprint, embedding_model, vector_index, embedding_status) "
                    "VALUES (:id, 1, :key, :text, 'hash', 'entity', :id, :chunk, "
                    "'fingerprint', :model, 'built-in', 'ready')"
                ),
                [
                    {
                        "id": entity_id,
                        "model": model,
                        "key": f"entity:hash:{chunk}",
                        "chunk": chunk,
                        "text": "x" * length,
                    }
                    for chunk, length in enumerate(CHUNK_LENGTHS.get(name, [900]))
                ],
            )


def test_upgrade_queues_only_notes_one_pass_can_repair(
    migration_database: tuple[str, Engine],  # noqa: F811 (fixture)
) -> None:
    database_url, engine = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, PREVIOUS_REVISION)
    if engine.dialect.name == "sqlite":
        with engine.begin() as connection:
            connection.execute(CREATE_SQLITE_SEARCH_VECTOR_CHUNKS)
    _seed(engine)

    command.upgrade(config, migration.revision)

    with engine.connect() as connection:
        queued = connection.execute(
            text("SELECT title FROM entity WHERE vector_sync_deferred_at IS NOT NULL ORDER BY id")
        ).scalars()
        assert list(queued) == ["multilingual", "english", "prefixed", "many-short-facts"]


def test_upgrade_accepts_a_database_that_never_embedded(
    migration_database: tuple[str, Engine],  # noqa: F811 (fixture)
) -> None:
    database_url, engine = migration_database
    config = _alembic_config(database_url)
    command.upgrade(config, migration.revision)
    command.downgrade(config, PREVIOUS_REVISION)

    with engine.connect() as connection:
        assert "entity" in inspect(connection).get_table_names()


def test_upgrade_leaves_a_chunk_table_without_models_to_the_startup_rebuild(
    migration_database: tuple[str, Engine],  # noqa: F811 (fixture)
) -> None:
    database_url, engine = migration_database
    if engine.dialect.name != "sqlite":
        pytest.skip("Only SQLite creates this table outside the migrations")
    config = _alembic_config(database_url)
    command.upgrade(config, PREVIOUS_REVISION)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE search_vector_chunks (id INTEGER PRIMARY KEY)"))

    command.upgrade(config, migration.revision)

    with engine.connect() as connection:
        version = connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
    assert version == migration.revision
