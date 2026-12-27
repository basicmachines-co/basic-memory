"""Start the normal local MCP server with an immutable benchmark-only rowid lookup."""

import os
import sqlite3
import sys
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import text
from sqlalchemy.sql.elements import TextClause

from basic_memory.repository import search_reader

lookups = 0


def lookup_sql(sql: str) -> str:
    # Limit this prototype to the two ID reads on the frozen SQLite search index.
    if "FROM search_index" not in sql or "AND id IN (" not in sql:
        return sql
    if not (sql.startswith("SELECT type, id, substr(") or "NULL AS content_snippet," in sql):
        return sql
    _, separator, predicate = sql.partition("WHERE ")
    if not separator or not predicate.startswith("project_id IN"):
        return sql
    return sql + " AND rowid IN (SELECT rid FROM locations WHERE " + predicate + ")"


def indexed_text(sql: str) -> TextClause:
    global lookups
    rewritten = lookup_sql(sql)
    if rewritten != sql:
        lookups += 1
        if lookups == 1:
            print("Benchmark lookup active", file=sys.stderr, flush=True)
    return text(rewritten)


if __name__ == "__main__":
    from basic_memory.cli.main import app

    home = Path(os.environ["BASIC_MEMORY_CONFIG_DIR"]).resolve()
    if home.parent != Path("benchmarks/.bm-homes").resolve() or sys.argv[1:] != ["mcp"]:
        raise RuntimeError("Run only inside the isolated flat retrieval benchmark")
    database = home / "memory.db"
    with sqlite3.connect(f"{database.as_uri()}?mode=rw", uri=True) as conn:
        conn.execute(
            "CREATE TABLE locations(project_id INTEGER, id INTEGER, rid INTEGER, "
            "PRIMARY KEY(project_id,id,rid)) WITHOUT ROWID"
        )
        conn.execute("INSERT INTO locations SELECT project_id,id,rowid FROM search_index")
        count = conn.execute("SELECT count(*) FROM locations").fetchone()[0]
        assert count > 0
    conn.close()
    print(f"Benchmark locations built for {count} rows", file=sys.stderr, flush=True)
    with patch.object(search_reader, "text", indexed_text):
        app()
