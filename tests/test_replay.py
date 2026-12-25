"""`--replay`: re-run transforms over what was already landed.

§4.1's central claim is that transforms are replayable -- "discovering a mapping
error months later costs a re-run, not a lost season". The Phase 1 follow-ups
found it asserted and never built: raw.latest() had no production consumer at
all, and nothing in scripts/ could re-run a transform without refetching.

The indirection lives at the fetch boundary (raw.land_or_replay) rather than in
a parallel set of replay-only drivers, so a source replays through exactly the
code path it ingests through and the two cannot drift.
"""

from datetime import date, timedelta

import pytest

from ingestion import nhl
from store import raw
from store.identity import hockey_day, pinned_day
from sqlalchemy import select

from store.models import EspnRoster, NhlSchedule, Player, Team
from store.seed_teams import NHL_TEAMS

BODY = (b'{"gameWeek":[{"date":"2026-10-19","games":[{"id":2026020501,'
        b'"season":20262027,"gameState":"FUT",'
        b'"homeTeam":{"abbrev":"EDM"},"awayTeam":{"abbrev":"CGY"},'
        b'"startTimeUTC":"2026-10-20T02:00:00Z"}]}]}')


def _boom():
    raise AssertionError("a replay must not fetch")


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    payload = raw.land(session, source="nhl", endpoint="schedule",
                       params={"date": "2026-10-19"}, body=BODY)
    session.commit()
    return session, payload


def test_outside_a_replay_it_fetches_and_lands(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    payload = raw.land_or_replay(session, source="nhl", endpoint="schedule",
                                 params={"date": "2026-10-19"},
                                 fetch=lambda: BODY)
    session.commit()
    assert raw.read_payload(payload) == BODY


def test_inside_a_replay_the_fetch_is_never_called(landed):
    """Not merely 'the result is the same' -- the network work must not even be
    attempted, which is the whole point of `fetch` being a callable."""
    session, original = landed
    with raw.replaying():
        payload = raw.land_or_replay(session, source="nhl", endpoint="schedule",
                                     params={"date": "2026-10-19"},
                                     fetch=_boom)
    assert payload.id == original.id


def test_a_replay_with_nothing_landed_is_loud(Session, tmp_path, monkeypatch):
    """Skipping quietly would let --replay report success while re-deriving
    only part of the DB, which is worse than not having the flag."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    with raw.replaying(), pytest.raises(raw.ReplayMiss):
        raw.land_or_replay(session, source="nhl", endpoint="schedule",
                           params={"date": "1999-01-01"}, fetch=_boom)


def test_replaying_does_not_leak_out_of_its_block(landed):
    session, _ = landed
    with raw.replaying():
        assert raw.is_replaying()
    assert not raw.is_replaying()
    # ...so an ordinary fetch still happens afterwards.
    assert raw.land_or_replay(session, source="nhl", endpoint="schedule-after",
                              params={}, fetch=lambda: BODY) is not None


def test_the_transform_re_derives_its_rows_without_fetching(landed):
    """The round trip the follow-up actually asked for: land once, then re-run
    the transform from the landed payload with no network at all."""
    session, _ = landed
    with raw.replaying():
        payload = raw.land_or_replay(session, source="nhl", endpoint="schedule",
                                     params={"date": "2026-10-19"},
                                     fetch=_boom)
        assert nhl.transform_schedule(session, payload) == 1
    session.commit()
    assert session.get(NhlSchedule, 2026020501).home_tricode == "EDM"


# ---------------------------------------------------------------------------
# The clock. Every capture-aware transform stamps as_of_date = hockey_day(), so
# a replay under today's clock would write TODAY's rows from an older payload --
# inventing a capture, in the tables whose only job is to record what was true
# on a day.
# ---------------------------------------------------------------------------

def test_pinned_day_overrides_the_clock_and_restores_it():
    real = hockey_day()
    pinned = real - timedelta(days=9)
    with pinned_day(pinned):
        assert hockey_day() == pinned
    assert hockey_day() == real


def test_a_replay_dates_rows_by_the_capture_not_by_today(Session, tmp_path,
                                                         monkeypatch):
    """The property that matters, at the level it actually bites: every
    capture-aware model defaults as_of_date to hockey_day(), so a row written
    under the pin must carry the CAPTURE's day.

    Proven on the live DB too -- replaying the 10/13 capture on 10/15 left every
    espn_rosters, espn_market and line_deployments row dated 10/13, and the only
    table whose row count moved at all was ingest_runs.
    """
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    player = Player(full_name="Replay Guy", normalized_name="replay guy",
                    natural_key="espn:replay-guy", espn_id=99001,
                    team_tricode="EDM", primary_position="C", is_goalie=False)
    session.add(player)
    session.commit()

    capture_day = hockey_day() - timedelta(days=9)
    with pinned_day(capture_day):
        session.add(EspnRoster(league_id=1, player_id=player.player_id,
                               season=2027, espn_team_id=10,
                               is_free_agent=False))
        session.commit()

    row = session.scalars(select(EspnRoster).filter_by(
        player_id=player.player_id)).one()
    assert row.as_of_date == capture_day, (
        "a replayed row must carry the capture's date, not today's -- "
        "otherwise the replay invents a snapshot that never happened")
    assert row.as_of_date != hockey_day()
