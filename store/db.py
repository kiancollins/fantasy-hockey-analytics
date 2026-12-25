"""Database engine + session factory.

SQLite for local dev; PostgreSQL-ready by setting DATABASE_URL. Every module
that needs DB access imports `SessionLocal` from here.
"""

import os

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

# Default to a local SQLite file at the repo root.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_SQLITE = "sqlite:///" + os.path.join(_REPO_ROOT, "fantasy_hockey.db")

# Override with e.g. postgresql+psycopg://user:pass@host/db when we move to Postgres.
DATABASE_URL = os.getenv("DATABASE_URL", _DEFAULT_SQLITE)

engine = create_engine(DATABASE_URL, future=True)


# Blocker 8: SQLite does NOT enforce foreign keys unless asked, per-connection.
# Without this, an orphan row (a stat pointing at a nonexistent player) commits
# silently — exactly the corruption we'd never notice in a rebuildable DB.
if engine.dialect.name == "sqlite":

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
