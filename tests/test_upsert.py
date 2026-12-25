"""store.upsert — the find-or-create shape nine transforms had hand-rolled.

The behaviour worth pinning is not "it writes a row" (every transform test
already covers that) but the two things a hand-rolled copy got wrong: updating
in place rather than duplicating, and the flush that decides whether a second
lookup in the same uncommitted session can see the first one's row.
"""

from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ingestion import nhl
from store import raw
from store.models import NhlSchedule, Team
from store.seed_teams import NHL_TEAMS
from store.upsert import upsert

AS_OF = date(2026, 10, 15)
# nhl_schedule's tricodes are NOT NULL and FK to teams, so a toy row needs both.
GAME = {"game_date": AS_OF, "home_tricode": "EDM", "away_tricode": "CGY"}


@pytest.fixture
def Seeded(Session):
    """A session with the teams table seeded, as init_db does."""
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    return session


def test_creates_then_updates_in_place(Seeded):
    session = Seeded
    row = upsert(session, NhlSchedule, {"game_id": 2026020001},
                 {**GAME, "state": "FUT"})
    session.commit()
    assert row.state == "FUT"

    again = upsert(session, NhlSchedule, {"game_id": 2026020001},
                   {**GAME, "state": "FINAL"})
    session.commit()
    assert again.state == "FINAL"
    assert session.query(NhlSchedule).count() == 1, (
        "a second call on the same key must update, never duplicate")


def test_values_are_optional(Seeded):
    """The roster transform calls it with no values and fills the row itself,
    because it writes to the hub player in between."""
    session = Seeded
    row = upsert(session, NhlSchedule, {"game_id": 2026020002})
    for field, value in GAME.items():
        setattr(row, field, value)
    session.commit()
    assert session.scalars(
        select(NhlSchedule).filter_by(game_id=2026020002)).one().game_date == AS_OF


def test_without_flush_a_pending_row_is_invisible(Seeded):
    """Why `flush` exists at all. SessionLocal is autoflush=False, so the SELECT
    in the second call cannot see the row the first one added. Both calls then
    believe they are creating, and the commit dies on the key.

    This is the trap that took the espn source down on 2026-10-04; the test
    states it as a property of the helper rather than of one transform.
    """
    session = Seeded
    upsert(session, NhlSchedule, {"game_id": 2026020003}, GAME)
    upsert(session, NhlSchedule, {"game_id": 2026020003}, GAME)
    with pytest.raises(IntegrityError):
        session.commit()


def test_flush_makes_the_pending_row_visible(Seeded):
    """The same two calls, with flush=True on the first: the second finds the
    row and updates it."""
    session = Seeded
    upsert(session, NhlSchedule, {"game_id": 2026020004},
           {**GAME, "state": "FUT"}, flush=True)
    upsert(session, NhlSchedule, {"game_id": 2026020004},
           {**GAME, "state": "FINAL"}, flush=True)
    session.commit()
    assert session.query(NhlSchedule).count() == 1
    assert session.scalars(
        select(NhlSchedule).filter_by(game_id=2026020004)).one().state == "FINAL"


def test_two_schedule_windows_sharing_a_game_do_not_collide(Session, tmp_path,
                                                            monkeypatch):
    """The hazard the schedule transform's session.get() was quietly covering.

    scripts.ingest fetches SCHEDULE_WEEKS_AHEAD windows into ONE uncommitted
    session. Today they do not overlap -- the windows step by 7 days and the
    NHL returns exactly 7 -- but that is an alignment, not a guarantee, and
    session.get() found the pending row where the shared SELECT would not.
    Two payloads carrying the same game must still land one row.
    """
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()

    def window(day, state):
        return (b'{"gameWeek":[{"date":"' + day.encode() + b'","games":[' +
                b'{"id":2026020777,"season":20262027,"gameState":"' +
                state.encode() + b'",'
                b'"homeTeam":{"abbrev":"EDM"},"awayTeam":{"abbrev":"CGY"},'
                b'"startTimeUTC":"2026-10-20T02:00:00Z"}]}]}')

    first = raw.land(session, source="nhl", endpoint="schedule",
                     params={"date": "2026-10-19"}, body=window("2026-10-19", "FUT"))
    second = raw.land(session, source="nhl", endpoint="schedule",
                      params={"date": "2026-10-20"}, body=window("2026-10-20", "LIVE"))
    session.commit()

    # Both windows transformed before a single commit, as the CLI does.
    nhl.transform_schedule(session, first)
    nhl.transform_schedule(session, second)
    session.commit()

    rows = session.scalars(select(NhlSchedule).filter_by(game_id=2026020777)).all()
    assert len(rows) == 1, "one game in two windows must still be one row"
    assert rows[0].state == "LIVE", "the later window wins"
