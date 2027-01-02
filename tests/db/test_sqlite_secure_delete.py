"""Unit tests for the secure_delete PRAGMA wiring (#2405)."""

import sqlite3

from basic_memory import db


def test_configure_sqlite_connection_sets_secure_delete_on() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        db._configure_sqlite_connection(conn, enable_wal=False, secure_delete=True)
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 1
    finally:
        conn.close()


def test_configure_sqlite_connection_sets_secure_delete_off_by_default() -> None:
    conn = sqlite3.connect(":memory:")
    try:
        db._configure_sqlite_connection(conn, enable_wal=False)
        assert conn.execute("PRAGMA secure_delete").fetchone()[0] == 0
    finally:
        conn.close()
