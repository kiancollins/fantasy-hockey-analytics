"""mTeam/mMatchup -> fantasy_teams and fantasy_matchups.

Standings are snapshot-critical in the same way ownership is: ESPN serves only
the CURRENT table and no history, so "where was this team last week" is a
question our own captures answer or nobody does.
"""

import json
from datetime import date

import pytest
from sqlalchemy import select

from ingestion import espn
from store import raw
from store.models import FantasyMatchup, FantasyTeam

DYNASTY = 1408458224
AS_OF = date(2026, 9, 23)
LATER = date(2026, 9, 30)


@pytest.fixture
def env(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    s.commit()
    return s


def _land(s, body):
    return raw.land(s, source="espn", endpoint="test/mTeam", params={},
                    body=json.dumps(body).encode(), snapshot=False)


def _team(team_id, name, *, seed, wins=0, losses=0, pf=0.0, pa=0.0, owner="o1"):
    return {"id": team_id, "name": name, "abbrev": name[:4].upper(),
            "playoffSeed": seed, "owners": [owner], "waiverRank": seed,
            "record": {"overall": {"wins": wins, "losses": losses, "ties": 0,
                                   "pointsFor": pf, "pointsAgainst": pa,
                                   "streakType": "WIN", "streakLength": 2}}}


def _standings(s, teams, *, as_of=AS_OF):
    payload = _land(s, {"teams": teams,
                        "members": [{"id": "o1", "displayName": "Kian"}]})
    s.commit()
    n = espn.transform_standings(s, payload, league_id=DYNASTY, season=2027,
                                 as_of=as_of)
    s.commit()
    return n


def test_playoff_seed_is_the_standings_rank(env):
    """ESPN ships no separate rank field. Reading playoffSeed literally as a
    postseason-only value would leave the league table with no ordering."""
    s = env
    _standings(s, [_team(1, "First", seed=1, wins=5, pf=600.0),
                   _team(2, "Second", seed=2, wins=3, pf=500.0)])
    rows = s.scalars(select(FantasyTeam).order_by(FantasyTeam.playoff_seed)).all()
    assert [r.name for r in rows] == ["First", "Second"]
    assert rows[0].playoff_seed == 1
    assert rows[0].points_for == 600.0
    assert rows[0].wins == 5


def test_points_for_and_against_come_from_the_overall_record(env):
    """The record object also carries home/away/division splits with their own
    pointsFor. Taking the first one you find would report a fraction of the
    season and look entirely plausible."""
    s = env
    payload = _land(s, {"teams": [{
        "id": 1, "name": "T", "playoffSeed": 1, "owners": [],
        "record": {
            "home": {"wins": 1, "pointsFor": 100.0, "pointsAgainst": 90.0},
            "away": {"wins": 2, "pointsFor": 200.0, "pointsAgainst": 80.0},
            "overall": {"wins": 3, "losses": 1, "ties": 0,
                        "pointsFor": 300.0, "pointsAgainst": 170.0},
        }}], "members": []})
    s.commit()
    espn.transform_standings(s, payload, league_id=DYNASTY, season=2027,
                             as_of=AS_OF)
    s.commit()
    row = s.scalars(select(FantasyTeam)).one()
    assert (row.points_for, row.points_against, row.wins) == (300.0, 170.0, 3)


def test_standings_snapshot_per_day_so_last_weeks_rank_survives(env):
    """The whole reason this table is capture-aware. ESPN cannot tell us where
    a team stood last week; only our own earlier capture can."""
    s = env
    _standings(s, [_team(1, "Riser", seed=8)], as_of=AS_OF)
    _standings(s, [_team(1, "Riser", seed=3)], as_of=LATER)

    rows = s.scalars(select(FantasyTeam).order_by(FantasyTeam.as_of_date)).all()
    assert len(rows) == 2, "a later capture overwrote the earlier standings"
    assert [r.playoff_seed for r in rows] == [8, 3]


def test_recapturing_the_same_day_updates_rather_than_duplicates(env):
    s = env
    _standings(s, [_team(1, "T", seed=5)])
    _standings(s, [_team(1, "T", seed=4)])      # same as_of, corrected value
    row = s.scalars(select(FantasyTeam)).one()
    assert row.playoff_seed == 4


def test_a_bye_week_has_no_opponent_rather_than_team_zero(env):
    """An odd-sized league leaves one team unopposed. A 0 opponent id would
    join to nothing and render as a real matchup against a phantom team."""
    s = env
    payload = _land(s, {"schedule": [
        {"matchupPeriodId": 1, "winner": "UNDECIDED",
         "home": {"teamId": 1, "totalPoints": 55.5},
         "away": {"teamId": 2, "totalPoints": 48.0}},
        {"matchupPeriodId": 1, "winner": "UNDECIDED",
         "home": {"teamId": 3, "totalPoints": 30.0}},   # bye: no away side
    ]})
    s.commit()
    n = espn.transform_matchups(s, payload, league_id=DYNASTY, season=2027,
                                as_of=AS_OF)
    s.commit()
    assert n == 2
    bye = s.scalars(select(FantasyMatchup).filter_by(home_team_id=3)).one()
    assert bye.away_team_id is None
    assert bye.away_points is None

    real = s.scalars(select(FantasyMatchup).filter_by(home_team_id=1)).one()
    assert (real.away_team_id, real.home_points, real.away_points) == (2, 55.5, 48.0)


def test_matchup_scores_are_snapshot_while_a_week_is_in_progress(env):
    """Scores move during a week. Overwriting in place would lose the record of
    what the standings were computed from."""
    s = env
    for as_of, points in ((AS_OF, 20.0), (LATER, 71.5)):
        payload = _land(s, {"schedule": [
            {"matchupPeriodId": 1, "winner": "UNDECIDED",
             "home": {"teamId": 1, "totalPoints": points},
             "away": {"teamId": 2, "totalPoints": 10.0}}]})
        s.commit()
        espn.transform_matchups(s, payload, league_id=DYNASTY, season=2027,
                                as_of=as_of)
        s.commit()
    rows = s.scalars(select(FantasyMatchup).order_by(
        FantasyMatchup.as_of_date)).all()
    assert [r.home_points for r in rows] == [20.0, 71.5]


def test_a_matchup_with_no_home_side_is_skipped(env):
    """Malformed rather than a bye -- ESPN always names a home team."""
    s = env
    payload = _land(s, {"schedule": [
        {"matchupPeriodId": 1, "away": {"teamId": 2, "totalPoints": 1.0}}]})
    s.commit()
    assert espn.transform_matchups(s, payload, league_id=DYNASTY, season=2027,
                                   as_of=AS_OF) == 0
