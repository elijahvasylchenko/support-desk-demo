"""Point tests at a separate `<db>_test` database, created and seeded fresh for every test session.

DATABASE_URL is switched *before* anything from `app` is imported, so no module can ever see the
demo database. If PostgreSQL is not reachable, DB-backed tests are skipped,
unless REQUIRE_DB is set (CI): then the whole session fails.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

assert "app.config" not in sys.modules, "conftest must run before app is imported"


def _base_url() -> str:
    if url := os.environ.get("DATABASE_URL"):
        return url
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.strip().startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return "postgresql://desk:desk@localhost:5433/desk"


BASE_URL = _base_url()
_server, _, DB_NAME = BASE_URL.rpartition("/")
TEST_DB = f"{DB_NAME}_test"
os.environ["DATABASE_URL"] = f"{_server}/{TEST_DB}"


def _prepare() -> None:
    import psycopg

    try:
        with psycopg.connect(BASE_URL, autocommit=True, connect_timeout=3) as c:
            if not c.execute("SELECT 1 FROM pg_database WHERE datname = %s", (TEST_DB,)).fetchone():
                c.execute(f'CREATE DATABASE "{TEST_DB}"')
    except Exception:
        if os.environ.get("REQUIRE_DB"):
            raise
        return  # no database: DB tests will skip
    from app.config import settings
    assert settings.database_url.endswith(f"/{TEST_DB}"), settings.database_url
    from scripts import seed
    seed.main()


_prepare()
