"""Queue notes whose chunks may have been embedded without their ending.

Chunks used to hold up to 900 characters for every model. Two FastEmbed models read less
than that (128 and 256 tokens) and dropped the rest without a warning (#2424). Chunks now
follow the model's limit, but an unchanged note is not planned again, so its vectors would
stay incomplete.

``entity.vector_sync_deferred_at`` already means "a pass left this note unfinished", and the
next index pass resumes those notes. Marking them reuses that path: search keeps answering
from the stored vectors, chunks that fit are kept, and only the truncated ones are embedded.
Only the model's tokenizer can tell whether a chunk was truncated, so every chunk over 100
characters counts as a candidate and the pass decides.

A pass replaces a note's outdated chunks at once but embeds at most 256 new ones, so a very
long note would lose coverage until later passes finished it. Notes with more than 12,000
characters in candidates are left as they are, for their next edit or
``bm reindex --embeddings``, which runs every pass in one go.

Revision ID: 0052
Revises: 0051
Create Date: 2026-12-31 21:00:00.000000

"""

from alembic import op
from sqlalchemy import inspect

revision = "0052"
down_revision = "0051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Mark notes a short-window model may have truncated as owing a vector sync pass."""
    # SQLite creates the chunk table at runtime, so a database that never embedded has none,
    # and one from before embedding_model existed is rebuilt from scratch at startup.
    inspector = inspect(op.get_bind())
    if "search_vector_chunks" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("search_vector_chunks")}
    if "embedding_model" not in columns:
        return

    # Ordinary text needs at most about 18 chunks for 900 characters, in dense scripts, so
    # 12,000 characters stay within 256. A rarer note that exceeds it finishes in later passes.
    op.execute(
        """
        UPDATE entity SET vector_sync_deferred_at = CURRENT_TIMESTAMP
        WHERE vector_sync_deferred_at IS NULL
          AND id IN (
            SELECT entity_id FROM search_vector_chunks
            WHERE LENGTH(chunk_text) > 100
              AND (
                LOWER(embedding_model) LIKE
                  '%fastembedembeddingprovider:sentence-transformers/paraphrase-multilingual-minilm-l12-v2:%'
                OR LOWER(embedding_model) LIKE
                  '%fastembedembeddingprovider:sentence-transformers/all-minilm-l6-v2:%'
              )
            GROUP BY entity_id
            HAVING SUM(LENGTH(chunk_text)) <= 12000
          )
        """
    )


def downgrade() -> None:
    """Keep the markers: the next pass clears them under either chunking rule."""
