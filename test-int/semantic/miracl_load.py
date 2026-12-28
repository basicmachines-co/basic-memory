"""Load precomputed MIRACL passages into an empty, dedicated search_bench database."""

import asyncio
import os
import ssl
from pathlib import Path

import asyncpg
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine, AsyncEngine

from basic_memory.config import BasicMemoryConfig, DatabaseBackend
from basic_memory.models import search as ddl
from basic_memory.repository.postgres_search_repository import PostgresSearchRepository
from basic_memory.repository.semantic_vector_index_factory import semantic_embedding_identity
from basic_memory.repository.script_ngrams import build_script_ngrams
from semantic.miracl_passages import StaticEncoder, LANGUAGES


def repository(root: Path) -> tuple[AsyncEngine, PostgresSearchRepository, StaticEncoder]:
    url = make_url(os.environ["BM_BENCH_URL"])
    if url.database != "search_bench" or url.username != "bench_owner":
        raise ValueError("Expected a dedicated benchmark database")
    engine = create_async_engine(
        url.set(drivername="postgresql+asyncpg", query={}),
        connect_args={"ssl": ssl.create_default_context()},
        pool_size=16,
    )
    model = StaticEncoder(root)
    repo = PostgresSearchRepository(
        async_sessionmaker(engine, expire_on_commit=False),
        1,
        app_config=BasicMemoryConfig(database_backend=DatabaseBackend.POSTGRES),
        embedding_provider=model,
    )
    return engine, repo, model


async def load(root: Path) -> None:
    engine, repo, model = repository(root)
    async with engine.begin() as conn:
        # A preexisting project table means this isn't a fresh benchmark installation.
        await conn.exec_driver_sql("CREATE TABLE project(id INTEGER PRIMARY KEY)")
        await conn.exec_driver_sql("INSERT INTO project VALUES(1)")
        for statement in (
            ddl.CREATE_POSTGRES_SEARCH_INDEX_TABLE,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_TABLE,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_FTS,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_SCRIPT_NGRAMS_FTS,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_INDEX,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_FTS_CHUNKS_SCRIPT_NGRAMS_INDEX,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_METADATA,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_PERMALINK,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_ENTITY_ID,
            ddl.CREATE_POSTGRES_SEARCH_INDEX_RELATION_FROM_ID,
        ):
            await conn.execute(statement)
    await repo.init_search_index()
    await engine.dispose()
    await populate(root, model)


async def populate(root: Path, model: StaticEncoder) -> None:
    import pyarrow.parquet as pq

    url = make_url(os.environ["BM_BENCH_URL"])
    assert url.database == "search_bench" and url.username == "bench_owner"
    c = await asyncpg.connect(
        url.set(query={}).render_as_string(hide_password=False), ssl=ssl.create_default_context()
    )
    try:
        await c.set_type_codec(
            "vector", schema="public", format="binary", encoder=bytes, decoder=bytes
        )
        await c.execute("""CREATE TEMP TABLE stage(
            id integer, key text, title text, body text, grams text, embedding vector(384)
        ) ON COMMIT DELETE ROWS""")
        size = await c.fetchval("SELECT count(*) FROM search_index")
        for i, lang in enumerate(LANGUAGES):
            f = pq.ParquetFile(root / f"{lang}.parquet")
            start = i * f.metadata.num_rows
            for batch in f.iter_batches(batch_size=5000):
                if start >= size:
                    assert start == size
                    records = [
                        (n, d["key"], d["title"], d["body"], d["grams"], d["vector"])
                        for n, d in enumerate(batch.to_pylist(), start + 1)
                    ]
                    async with c.transaction():
                        await c.copy_records_to_table("stage", records=records)
                        await c.execute("""INSERT INTO search_index
                            (id,project_id,title,content_stems,content_snippet,script_ngrams,
                             permalink,file_path,type,entity_id,metadata,created_at,updated_at)
                            SELECT id,1,title,lower(body),body,grams,key,key||'.md','entity',id,
                                jsonb_build_object('language',left(key,2),'source','MIRACL','docid',substr(key,4)),
                                '2026-01-01','2026-01-01' FROM stage""")
                        await c.execute(
                            """INSERT INTO search_vector_chunks
                            (id,entity_id,project_id,chunk_key,chunk_text,source_hash,source_type,
                            source_row_id,chunk_index,entity_fingerprint,embedding_model,vector_index,embedding_status)
                            SELECT id,id,1,'entity:'||id||':0',title||chr(10)||body,md5(body),'entity',
                            id,0,md5(body),$1,'pgvector','ready' FROM stage""",
                            semantic_embedding_identity(model),
                        )
                        await c.execute("""INSERT INTO search_vector_embeddings
                            (chunk_id,project_id,embedding,embedding_dims,source_hash)
                            SELECT id,1,embedding,384,md5(body) FROM stage""")
                    size += batch.num_rows
                    print(lang, size, flush=True)
                start += batch.num_rows
        await c.execute(
            "ANALYZE search_index; ANALYZE search_vector_chunks; ANALYZE search_vector_embeddings"
        )
        for table in ("search_index", "search_vector_chunks", "search_vector_embeddings"):
            assert await c.fetchval(f"SELECT count(*) FROM {table}") == size
            print(table, await c.fetchval("SELECT pg_total_relation_size($1::regclass)", table))
        await finish(root, c)
    finally:
        await c.close()


async def finish(root: Path, c: asyncpg.Connection) -> None:
    import pyarrow.parquet as pq

    # The parent holds title and body ngrams. The single bounded FTS child only
    # indexes the body. Verify the suffix locally and send its length, avoiding a
    # second transfer of all text over the remote connection.
    await c.execute("CREATE TEMP TABLE lengths(key text PRIMARY KEY, n integer)")
    for lang in LANGUAGES:
        f = pq.ParquetFile(root / f"{lang}.parquet")
        for batch in f.iter_batches(batch_size=5000, columns=["key", "grams", "body"]):
            sizes = []
            for row in batch.to_pylist():
                grams = build_script_ngrams(row["body"])
                assert row["grams"].endswith(grams)
                sizes.append((row["key"], len(grams)))
            await c.copy_records_to_table("lengths", records=sizes)
    await c.execute("ANALYZE lengths")
    async with c.transaction():
        await c.execute("""INSERT INTO search_index_fts_chunks
            (project_id,search_index_id,search_index_type,chunk_index,chunk_text,script_ngrams)
            SELECT project_id,id,type,0,content_snippet,right(script_ngrams,n)
            FROM search_index JOIN lengths ON permalink=key""")
        # The manifest join underestimates cardinality. Check all rows with a
        # hash join instead of repeating a child-table scan for each passage.
        await c.execute("SET LOCAL enable_nestloop = off")
        valid = await c.fetchval(
            """SELECT count(*) FROM search_index s
            JOIN search_index_fts_chunks f ON f.project_id=s.project_id
                AND f.search_index_id=s.id AND f.search_index_type=s.type AND f.chunk_index=0
                AND f.chunk_text=s.content_snippet
            JOIN search_vector_chunks c ON c.entity_id=s.id AND c.embedding_status='ready'
            JOIN search_vector_embeddings e ON e.chunk_id=c.id AND e.source_hash=c.source_hash
            WHERE c.embedding_model=$1 AND e.embedding_dims=384""",
            semantic_embedding_identity(StaticEncoder(root)),
        )
        assert valid == await c.fetchval("SELECT count(*) FROM lengths")
        assert valid == await c.fetchval("SELECT count(*) FROM search_index")
        print("VERIFIED", valid, flush=True)
    await c.execute("ANALYZE search_index_fts_chunks")
    print("FTS bytes", await c.fetchval("SELECT pg_total_relation_size('search_index_fts_chunks')"))


if __name__ == "__main__":
    asyncio.run(load(Path(os.environ["BM_MIRACL"])))
