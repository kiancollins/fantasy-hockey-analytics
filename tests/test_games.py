"""engine/games.py -- a player's recent games: his team's schedule, with what
he scored where he played and why not where he did not."""

from datetime import date

import pytest

from engine import games
from store.models import GoalieStat, Injury, NhlSchedule, NhlStat, Player, Team
from store.seed_teams import NHL_TEAMS

VECTOR = {"13": 2.0, "14": 1.0}
_ids = iter(range(2026020001, 2026029999))


@pytest.fixture
def s(Session):
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    return s


def _game(s, day, home="EDM", away="VAN", game_id=None):
    s.add(NhlSchedule(game_id=game_id or next(_ids), game_date=day,
                      home_tricode=home, away_tricode=away, season=2027))


def _player(s, name="P", goalie=False):
    p = Player(natural_key=f"k:{name}", full_name=name, normalized_name=name.lower(),
               team_tricode="EDM", primary_position="G" if goalie else "C",
               is_goalie=goalie)
    s.add(p)
    s.flush()
    return p


def _line(s, p, day, goals=0, assists=0):
    s.add(NhlStat(player_id=p.player_id, season=2027, split="game", source="espn",
                  as_of_date=day, goals=goals, assists=assists, games_played=1))


def _recent(s, p, today=date(2026, 10, 2), limit=5):
    s.flush()
    return games.recent(p.player_id, "EDM", lines=games.game_lines(s, 2027),
                        schedule=games.team_games(s, 2027, today),
                        injuries=games.InjuryHistory(s), vector=VECTOR,
                        goalie=p.is_goalie, limit=limit)


def test_a_game_he_played_shows_his_points_newest_first(s):
    p = _player(s)
    _game(s, date(2026, 9, 29))
    _game(s, date(2026, 10, 1), home="VAN", away="EDM")
    _line(s, p, date(2026, 9, 29), assists=2)
    _line(s, p, date(2026, 10, 1), goals=1, assists=4)
    out = _recent(s, p)
    assert [(r["date"], r["fpts"], r["status"], r["home"]) for r in out] == [
        ("2026-10-01", 6.0, "played", False), ("2026-09-29", 2.0, "played", True)]


def test_a_team_game_without_his_line_is_did_not_play_not_zero(s):
    p = _player(s)
    _game(s, date(2026, 10, 1))
    out = _recent(s, p)
    assert out == [{"date": "2026-10-01", "opponent": "VAN", "home": True,
                    "fpts": None, "status": "dnp"}]


def test_on_the_injury_report_that_day_is_inj(s):
    p = _player(s)
    _game(s, date(2026, 9, 29))
    _game(s, date(2026, 10, 1))
    # Captured 9/28 with a 10/1 return: out on 9/29, back on 10/1 (and
    # missing 10/1 anyway is a plain did-not-play).
    s.add(Injury(player_id=p.player_id, as_of_date=date(2026, 9, 28),
                 status="Out", return_date=date(2026, 10, 1)))
    out = _recent(s, p)
    assert [r["status"] for r in out] == ["dnp", "inj"]


def test_the_newest_report_on_or_before_the_day_decides(s):
    p = _player(s)
    _game(s, date(2026, 10, 1))
    s.add(Injury(player_id=p.player_id, as_of_date=date(2026, 9, 20), status="Out"))
    s.add(Player(natural_key="k:other", full_name="Other", normalized_name="other"))
    # A later snapshot WITHOUT him: he is off the report by then.
    s.flush()
    other = s.query(Player).filter_by(full_name="Other").one()
    s.add(Injury(player_id=other.player_id, as_of_date=date(2026, 9, 28), status="Out"))
    assert [r["status"] for r in _recent(s, p)] == ["dnp"]


def test_only_past_regular_season_games_count_up_to_the_limit(s):
    p = _player(s)
    for d in range(20, 30):                                    # 9/20 .. 9/29
        _game(s, date(2026, 9, d))
    _game(s, date(2026, 9, 30), game_id=2026010099)            # preseason: not counted
    _game(s, date(2026, 10, 2))                                # tonight: not past yet
    out = _recent(s, p, limit=5)
    assert [r["date"] for r in out] == [f"2026-09-{d}" for d in (29, 28, 27, 26, 25)]


def test_a_goalie_is_scored_as_a_goalie(s):
    g = _player(s, "G", goalie=True)
    _game(s, date(2026, 10, 1))
    s.add(GoalieStat(player_id=g.player_id, season=2027, split="game", source="espn",
                     as_of_date=date(2026, 10, 1), wins=1, saves=30))
    s.flush()
    out = games.recent(g.player_id, "EDM", lines=games.game_lines(s, 2027),
                       schedule=games.team_games(s, 2027, date(2026, 10, 2)),
                       injuries=games.InjuryHistory(s), vector={"1": 2.0, "99": 0.2},
                       goalie=True)
    assert out[0]["status"] == "played" and out[0]["fpts"] == 2.0
