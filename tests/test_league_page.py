"""engine/league.py — standings, matchups, and the two values ESPN cannot give us."""

import json
from datetime import date

import pytest
from sqlalchemy import select

from engine import league
from store.models import FantasyMatchup, FantasyTeam, LeagueSettings

DYNASTY = 1408458224
TODAY = date(2026, 11, 20)
WEEK_AGO = date(2026, 11, 13)
TWO_WEEKS = date(2026, 11, 6)


@pytest.fixture
def env(Session):
    s = Session()
    s.add(LeagueSettings(league_id=DYNASTY, season=2027, name="Test League",
                         team_count=4, playoff_team_count=2, matchup_periods=20,
                         scoring_json=json.dumps({"13": 2.0, "4": -1.5, "99": 1.0}),
                         roster_slots_json="{}"))
    s.commit()
    return s


def _stand(s, as_of, seeds):
    for team_id, seed in seeds.items():
        s.add(FantasyTeam(league_id=DYNASTY, espn_team_id=team_id, season=2027,
                          as_of_date=as_of, name=f"Team {team_id}",
                          playoff_seed=seed, wins=seed, losses=0, ties=0,
                          points_for=100.0 * seed, points_against=50.0))
    s.commit()


def test_last_week_rank_comes_from_our_own_earlier_capture(env):
    """ESPN serves only today's table. A week-ago rank exists because WE
    captured it, or it does not exist at all."""
    s = env
    _stand(s, WEEK_AGO, {1: 4, 2: 1})
    _stand(s, TODAY, {1: 1, 2: 4})

    rows = {r["team_id"]: r for r in
            league.standings(s, league_id=DYNASTY, season=2027)}
    assert rows[1]["rank"] == 1 and rows[1]["last_week_rank"] == 4
    assert rows[1]["rank_delta"] == 3          # climbed three places
    assert rows[2]["rank_delta"] == -3


def test_with_no_earlier_capture_the_delta_is_none_not_zero(env):
    """Zero would claim the team held its place. We simply do not know."""
    s = env
    _stand(s, TODAY, {1: 1, 2: 2})
    rows = league.standings(s, league_id=DYNASTY, season=2027)
    assert all(r["last_week_rank"] is None for r in rows)
    assert all(r["rank_delta"] is None for r in rows)


def test_the_lookback_uses_the_newest_capture_at_or_before_a_week_ago(env):
    """Captures are daily but can be missed. Falling back to the newest one
    that is at least a week old beats reporting nothing."""
    s = env
    _stand(s, TWO_WEEKS, {1: 3})
    _stand(s, WEEK_AGO, {1: 2})
    _stand(s, TODAY, {1: 1})
    row = league.standings(s, league_id=DYNASTY, season=2027)[0]
    assert row["last_week_rank"] == 2          # the week-ago one, not two weeks


def test_standings_are_ordered_by_rank_with_unranked_last(env):
    s = env
    _stand(s, TODAY, {1: 2, 2: 1})
    s.add(FantasyTeam(league_id=DYNASTY, espn_team_id=3, season=2027,
                      as_of_date=TODAY, name="No seed", playoff_seed=None))
    s.commit()
    assert [r["team_id"] for r in
            league.standings(s, league_id=DYNASTY, season=2027)] == [2, 1, 3]


def test_a_bye_survives_to_the_page_as_a_bye(env):
    s = env
    _stand(s, TODAY, {1: 1, 2: 2})
    s.add(FantasyMatchup(league_id=DYNASTY, season=2027, matchup_period=3,
                         as_of_date=TODAY, home_team_id=1, away_team_id=None,
                         home_points=44.0))
    s.commit()
    game = league.matchups(s, league_id=DYNASTY, season=2027, period=3)[0]
    assert game["away"] is None
    assert league.next_opponent(s, league_id=DYNASTY, season=2027,
                                period=3) == {1: None}


def test_both_sides_of_a_matchup_see_the_other_as_next_opponent(env):
    s = env
    _stand(s, TODAY, {1: 1, 2: 2})
    s.add(FantasyMatchup(league_id=DYNASTY, season=2027, matchup_period=3,
                         as_of_date=TODAY, home_team_id=1, away_team_id=2))
    s.commit()
    assert league.next_opponent(s, league_id=DYNASTY, season=2027, period=3) == {
        1: "Team 2", 2: "Team 1"}


def test_scoring_rules_are_labelled_and_drop_the_unscored(env):
    """"statId 38: 0.5" tells a reader nothing. And a scored id we cannot map
    is shown as a gap rather than hidden, because it means our own scoring
    conversion is ignoring real points."""
    s = env
    rules = {r["stat_id"]: r for r in
             league.scoring_rules(s, league_id=DYNASTY, season=2027)}
    assert rules["13"]["label"] == "Goals" and rules["13"]["points"] == 2.0
    assert rules["4"]["label"] == "Goals Against" and rules["4"]["points"] == -1.5
    assert rules["99"]["label"] == "statId 99"        # scored but unmapped
    assert rules["99"]["player_type"] == "unknown"


def test_league_page_reports_the_playoff_cut_from_the_league_not_a_guess(env):
    s = env
    _stand(s, TODAY, {1: 1, 2: 2, 3: 3, 4: 4})
    page = league.league_page(s, league_id=DYNASTY, season=2027)
    assert page["playoff_team_count"] == 2       # not half of four by accident
    assert page["team_count"] == 4
    assert len(page["standings"]) == 4
