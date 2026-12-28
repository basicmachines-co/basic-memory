"""Isolated multi-chunk fixture for filtered pgvector search on development Postgres."""

import os
import ssl
from pathlib import Path

import asyncpg
from sqlalchemy.engine import URL, make_url

from basic_memory.repository.fastembed_provider import FastEmbedEmbeddingProvider
from basic_memory.repository.semantic_vector_index_factory import semantic_embedding_identity

SCHEMA = "filtered_23485"
TABLES = (
    "search_index",
    "search_index_fts_chunks",
    "search_vector_chunks",
    "search_vector_embeddings",
)


def provider() -> FastEmbedEmbeddingProvider:
    return FastEmbedEmbeddingProvider(
        model_name="BAAI/bge-small-en-v1.5",
        threads=1,
        batch_size=8,
        cache_dir=str(Path.home() / ".basic-memory/fastembed_cache"),
    )


def database() -> URL:
    url = make_url(os.environ["BM_BENCH_URL"])
    if url.database != "search_bench" or url.username != "bench_owner":
        raise ValueError("Requires a dedicated search_bench database")
    return url.set(query={})


async def seed() -> None:
    model = provider()
    body = [
        f"Field study of coastal forest conservation and research report habitat{i % 30} sample {i}"
        for i in range(1, 1531)
    ]
    vectors = await model.embed_documents(body)
    print("Embedded", len(vectors), flush=True)
    c = await asyncpg.connect(
        database().render_as_string(hide_password=False), ssl=ssl.create_default_context()
    )
    try:
        async with c.transaction():
            await c.execute(f"CREATE SCHEMA {SCHEMA}")
            await c.execute(f"SET LOCAL search_path TO {SCHEMA},public")
            for table in TABLES:
                await c.execute(
                    f"CREATE TABLE {SCHEMA}.{table} (LIKE public.{table} INCLUDING ALL)"
                )
            await c.execute("""
                CREATE TABLE entity(
                    id integer PRIMARY KEY, project_id int, file_path text, entity_metadata jsonb
                );
                CREATE TEMP TABLE sources(id int, body text, v text);
                CREATE TABLE project(id integer PRIMARY KEY);
                INSERT INTO project VALUES (1),(2)
            """)
            await c.copy_records_to_table(
                "sources",
                records=[
                    (i, t, str(v)) for i, (t, v) in enumerate(zip(body, vectors, strict=True), 1)
                ],
            )
            await c.execute("""
                INSERT INTO entity
                SELECT id, CASE WHEN id<=230 THEN 1 ELSE 2 END, 'report-'||id||'.md', '{}'::jsonb
                FROM sources;
                INSERT INTO search_index (
                    project_id,id,type,entity_id,title,file_path,permalink,content_snippet,
                    content_stems,metadata,created_at,updated_at
                )
                SELECT project_id,id,'entity',id,'Research report '||id,file_path,
                       'report-'||id,body,body,'{}',now(),now()
                FROM sources JOIN entity USING(id);
                INSERT INTO search_index_fts_chunks(
                    search_index_id,project_id,chunk_index,chunk_text,search_index_type
                )
                SELECT id,project_id,0,content_snippet,type FROM search_index
            """)
            await c.execute(
                """
                INSERT INTO search_vector_chunks(
                    id,entity_id,project_id,source_row_id,chunk_index,chunk_text,source_hash,
                    entity_fingerprint,embedding_model,vector_index,embedding_status,
                    source_type,chunk_key
                )
                SELECT id+1530*i,id,project_id,id,i,body||' variation '||i,md5(body||i),
                       md5(body),$1,'pgvector','ready','entity','entity:'||id||':'||i
                FROM sources JOIN entity USING(id) CROSS JOIN generate_series(0,39) i
                WHERE project_id=2 OR i=0
                """,
                semantic_embedding_identity(model),
            )
            # Keep one original embedding per note. Correlating the subquery on c.id
            # gives each additional chunk its own small perturbation.
            await c.execute("""
                SELECT setseed(0.25);
                INSERT INTO search_vector_embeddings(
                    chunk_id,project_id,embedding,embedding_dims,source_hash
                )
                SELECT c.id,c.project_id,CASE WHEN c.chunk_index=0 THEN s.v::vector ELSE
                    l2_normalize(s.v::vector + (
                        SELECT array_agg((random()-.5)*.01)::vector
                        FROM generate_series(1,384) WHERE c.id>0
                    )) END,384,c.source_hash
                FROM search_vector_chunks c JOIN sources s ON s.id=c.entity_id ORDER BY c.id
            """)
            for table in (*TABLES, "entity"):
                await c.execute(f"ANALYZE {SCHEMA}.{table}")
    finally:
        await c.close()
