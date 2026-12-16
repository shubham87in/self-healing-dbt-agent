"""The few catalog lookups the agent needs, for SQLite (offline runner) and DB-API style warehouse
connections such as DuckDB (real-dbt mode). Everything else is plain SQL via ``con.execute``."""

from __future__ import annotations

import sqlite3
from typing import Any


def tables(con: Any) -> set[str]:
    if isinstance(con, sqlite3.Connection):
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    rows = con.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
    ).fetchall()
    return {r[0] for r in rows}


def columns(con: Any, table: str) -> list[str]:
    if isinstance(con, sqlite3.Connection):
        return [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
    rows = con.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND lower(table_name) = lower(?) ORDER BY ordinal_position",
        [table],
    ).fetchall()
    return [r[0] for r in rows]
