"""PostgreSQL access: one shared connection pool, dict rows, plain SQL."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from app.config import settings

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_pool: ConnectionPool | None = None


def pool() -> ConnectionPool:
    global _pool
    if _pool is None:
        _pool = ConnectionPool(
            settings.database_url,
            min_size=1,
            max_size=10,
            kwargs={"row_factory": dict_row},
            open=True,
        )
    return _pool


@contextmanager
def conn() -> Iterator[Connection[dict[str, Any]]]:
    """A pooled connection inside a transaction (commit on success, rollback on error)."""
    with pool().connection() as c:
        yield c


def fetch_all(sql: str, params: Any = None) -> list[dict[str, Any]]:
    with conn() as c:
        return c.execute(sql, params).fetchall()


def fetch_one(sql: str, params: Any = None) -> dict[str, Any] | None:
    with conn() as c:
        return c.execute(sql, params).fetchone()


def execute(sql: str, params: Any = None) -> None:
    with conn() as c:
        c.execute(sql, params)


def init_schema() -> None:
    with conn() as c:
        c.execute(SCHEMA_PATH.read_text())


__all__ = ["Jsonb", "conn", "execute", "fetch_all", "fetch_one", "init_schema", "pool"]
