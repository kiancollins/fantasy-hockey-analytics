"""Shared test fixtures.

Every test gets an isolated in-memory SQLite carrying the same FK pragma that
store/db.py installs on the real engine. StaticPool keeps it to one connection
so the in-memory DB survives across sessions within a test.
"""

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from store.models import Base


def pytest_collection_modifyitems(config, items):
    """Skip `live` tests unless the -m expression explicitly opts in.

    Replaces the old `addopts = "-q -m 'not live'"`: baking the exclusion into
    -m meant a dev passing ANY -m of their own (e.g. `-m "not slow"`) silently
    dropped `not live` and hit the real ESPN/NHL APIs. Here the exclusion holds
    for every invocation except one that names "live".
    """
    if "live" in (config.option.markexpr or ""):
        return
    skip_live = pytest.mark.skip(reason="live test; select it with -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)


@pytest.fixture
def Session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_con, _record):
        cur = dbapi_con.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    # Mirror store.db.SessionLocal exactly. A default sessionmaker is
    # autoflush=True, which makes every pending row visible to the next query --
    # so a transform that adds a row and relies on a later existence check to
    # find it passes here and raises IntegrityError in production.
    return sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
