"""engine/edge.py -- Edge metrics on the card: NHL percentiles for rate and
top-out metrics, our own per-game percentiles for season totals."""

from datetime import date

import pytest

from engine import edge
from store.models import EdgeStat, GoalieStat, NhlStat, Player, Team
from store.seed_teams import NHL_TEAMS

DAY = date(2026, 10, 2)
SKATER_ORDER = [m for m, *_ in edge.SKATER]


@pytest.fixture
def s(Session):
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    return s


def _p(s, name, *, gp, goalie=False, season=2026):
    p = Player(natural_key=f"k:{name}", full_name=name, normalized_name=name.lower(),
               team_tricode="EDM", primary_position="G" if goalie else "C",
               is_goalie=goalie)
    s.add(p)
    s.flush()
    model = GoalieStat if goalie else NhlStat
    s.add(model(player_id=p.player_id, season=season, split="total", source="espn",
                as_of_date=DAY, games_played=gp))
    return p


def _e(s, p, metric, value, pct=None, *, season=2026, as_of=DAY):
    s.add(EdgeStat(player_id=p.player_id, season=season, metric=metric, value=value,
                   percentile=pct, as_of_date=as_of))


def _get(out, p, metric, season="2026"):
    i = SKATER_ORDER.index(metric)
    return out[p.player_id][season]["v"][i], out[p.player_id][season]["p"][i]


def test_a_rate_or_top_out_metric_keeps_the_nhls_percentile(s):
    a = _p(s, "A", gp=82)
    _e(s, a, "speed_max", 24.6, 0.9967)
    s.flush()
    out = edge.by_player(s, [2026], goalies=set())
    assert _get(out, a, "speed_max") == (24.6, 0.9967)


def test_a_season_total_is_shown_per_game_and_ranked_per_game(s):
    """The busy player has the bigger TOTAL but the smaller per-game rate; per
    game he ranks below, which is the point of not using the NHL's rank."""
    busy = _p(s, "Busy", gp=80)
    hurt = _p(s, "Hurt", gp=40)
    _e(s, busy, "shots_high", 240.0, 0.99)                     # 3.0 / game
    _e(s, hurt, "shots_high", 160.0, 0.40)                     # 4.0 / game
    s.flush()
    out = edge.by_player(s, [2026], goalies=set())
    assert _get(out, busy, "shots_high") == (3.0, 0.25)
    assert _get(out, hurt, "shots_high") == (4.0, 0.75)


def test_a_player_under_the_floor_is_measured_but_does_not_shape_the_pool(s):
    a = _p(s, "A", gp=80)
    b = _p(s, "B", gp=80)
    tiny = _p(s, "Tiny", gp=3)
    _e(s, a, "bursts_over_20", 80.0)                            # 1.0 / game
    _e(s, b, "bursts_over_20", 160.0)                           # 2.0 / game
    _e(s, tiny, "bursts_over_20", 30.0)                         # 10 / game, 3 GP
    s.flush()
    out = edge.by_player(s, [2026], goalies=set())
    assert _get(out, tiny, "bursts_over_20") == (10.0, 1.0)     # ranked...
    assert _get(out, b, "bursts_over_20")[1] == 0.75            # ...but not in b's pool


def test_the_floor_shrinks_while_a_season_is_young():
    assert edge.floor_for([82, 10]) == 20
    assert edge.floor_for([3, 2, 1]) == 2
    assert edge.floor_for([]) == 20


def test_a_goalie_gets_the_goalie_metrics(s):
    g = _p(s, "G", gp=50, goalie=True)
    _e(s, g, "save_pct_high", 0.843, 0.8644)
    s.flush()
    out = edge.by_player(s, [2026], goalies={g.player_id})
    i = [m for m, *_ in edge.GOALIE].index("save_pct_high")
    assert out[g.player_id]["2026"]["v"][i] == 0.843
    assert out[g.player_id]["2026"]["p"][i] == 0.8644


def test_a_missing_metric_or_season_is_absent_not_zero(s):
    a = _p(s, "A", gp=82)
    _e(s, a, "speed_max", 24.6, 0.99)
    s.flush()
    out = edge.by_player(s, [2026, 2027], goalies=set())
    assert _get(out, a, "oz_start_pct") == (None, None)
    assert "2027" not in out[a.player_id]


def test_only_the_newest_capture_is_read(s):
    a = _p(s, "A", gp=82)
    _e(s, a, "speed_max", 22.0, 0.5, as_of=date(2026, 10, 1))
    _e(s, a, "speed_max", 23.0, 0.7)
    s.flush()
    assert _get(edge.by_player(s, [2026], goalies=set()), a, "speed_max") == (23.0, 0.7)


def test_distance_skated_is_not_shown():
    """Stored, but per game it is ice time again (r = 0.95 with TOI/game)."""
    assert "distance_total" not in SKATER_ORDER


def test_hardest_shot_is_not_shown():
    """Stored, but shot speed says little about scoring."""
    assert "shot_speed_max" not in SKATER_ORDER
