"""sqlite-vec adapter behavior that does not need a database."""

from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.exc import OperationalError as SAOperationalError

from basic_memory.repository.search_repository_base import SearchRepositoryBase
from basic_memory.repository.search_scope import ProjectScope
from basic_memory.repository.semantic_errors import SemanticDependenciesMissingError
from basic_memory.repository.semantic_vector_index import VectorIndexScope
from basic_memory.repository.sqlite_vec_index import SQLiteVecIndex, stored_vector_dimensions


@pytest.mark.asyncio
async def test_missing_extension_support_is_a_dependency_error() -> None:
    """A Python whose sqlite3 cannot load extensions gets the keyword-only fallback error.

    aiosqlite exposes ``enable_load_extension`` even when the wrapped connection does
    not, so the attribute probe passes and only the call reveals it (#711). The adapter
    must raise the same typed error the repository does, or a scoped vector search on
    such a host answers 500 instead of an actionable 400.
    """
    index = SQLiteVecIndex(
        MagicMock(),
        VectorIndexScope(namespace="test", embedding_identity="test", dimensions=4),
    )
    driver = SimpleNamespace(
        enable_load_extension=AsyncMock(side_effect=AttributeError("enable_load_extension"))
    )
    connection = AsyncMock()
    connection.get_raw_connection = AsyncMock(
        return_value=SimpleNamespace(driver_connection=driver)
    )
    session = AsyncMock()
    session.execute = AsyncMock(
        side_effect=SAOperationalError("SELECT vec_version()", {}, Exception("no such function"))
    )
    session.connection = AsyncMock(return_value=connection)

    with pytest.raises(SemanticDependenciesMissingError, match="extension loading"):
        await index._ensure_loaded(session)


def test_knn_join_keeps_the_auxiliary_column_out_of_the_vec0_scan() -> None:
    """SQLite before 3.38 pushes a plain join term on source_hash into the vec0 KNN.

    vec0 then fails every vector search with "An illegal WHERE constraint was
    provided on a vec0 auxiliary column in a KNN query" (#2065). The test suite's
    SQLite is newer and never pushes the term down, so this pins the unary plus
    that keeps it out of the scan.
    """
    index = SQLiteVecIndex(
        MagicMock(),
        VectorIndexScope(namespace="test", embedding_identity="test", dimensions=4),
    )

    sql = index._candidates([0.0, 0.0, 0.0, 1.0], {}, ProjectScope.single(1), None, vector_k=3)

    assert "c.source_hash = +vector_matches.source_hash" in sql


def test_stored_vector_dimensions_reads_the_declared_size() -> None:
    """The stored vec0 declaration names the width it was created with (#2365)."""
    assert (
        stored_vector_dimensions(
            "CREATE VIRTUAL TABLE search_vector_embeddings USING vec0(\n"
            "    project_id integer partition key,\n"
            "    embedding float[1024],\n"
            "    +source_hash text\n"
            ")"
        )
        == 1024
    )
    # Storage that predates project partitions still names its width.
    assert (
        stored_vector_dimensions(
            "CREATE VIRTUAL TABLE search_vector_embeddings USING "
            "vec0(embedding float[384], +source_hash text)"
        )
        == 384
    )
    assert stored_vector_dimensions(None) is None
    assert stored_vector_dimensions("CREATE TABLE search_vector_embeddings (id INTEGER)") is None


@pytest.mark.asyncio
async def test_base_rebuild_mismatched_vector_storage_is_a_no_op() -> None:
    """Only a backend whose storage is typed by the dimension rebuilds it (#2365).

    pgvector creates its storage during the database's own initialization and Milvus
    owns its collections externally, so an explicit rebuild must leave both alone.
    """
    repository = cast(SearchRepositoryBase, MagicMock())

    assert await SearchRepositoryBase.rebuild_mismatched_vector_storage(repository) is None
