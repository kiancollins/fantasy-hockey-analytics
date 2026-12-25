"""engine/scoring.py — raw stats to fantasy points under a league's own rules.

The headline test reconciles our arithmetic against ESPN's OWN computed season
total (`appliedTotal`) for every player in the real fixture. That is the same
discipline the §9 gate uses on stat ids: check against the source rather than
against our own expectation, so a wrong scoring vector cannot agree with itself.
"""

import gzip
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from engine import scoring
from store.models import GoalieStat, LeagueSettings, NhlStat
from store.stat_dictionary import canonical_column

FIX = Path(__file__).parent / "fixtures" / "espn_market_dynasty.json"
DYNASTY = 1408458224

# The dynasty league's real vector, as ingested. Kept verbatim rather than
# imported so that a change to the ingested settings shows up here as a failure
# to look at, not as a silently-updated expectation.
DYNASTY_SCORING = {
    "13": 2.0,   # goals
    "14": 1.0,   # assists
    "28": 2.0,   # hat tricks
    "29": 0.1,   # shots on goal
    "31": 0.1,   # hits
    "32": 0.25,  # blocks
    "38": 0.5,   # power play points
    "39": 0.5,   # short handed points
    "1": 2.0,    # goalie wins
    "4": -1.5,   # goals against
    "6": 0.2,    # saves
    "7": 2.0,    # shutouts
    "9": 1.0,    # overtime losses
    "16": 0.0,   # points (G+A) — deliberately unscored, see the collision test
    "30": 0.0,   # games played
}


def _fixture_players():
    return json.loads(FIX.read_text(encoding="utf-8"))["players"]


def _actuals(player, season=2026):
    for b in player.get("stats") or []:
        if (b.get("statSourceId") == 0 and b.get("statSplitTypeId") == 0
                and b.get("seasonId") == season):
            return b
    return None


def test_our_total_matches_espns_own_for_every_player_in_the_fixture():
    """The one that matters. ESPN computed appliedTotal from the same stats
    under the same league scoring, so any disagreement means our vector, our
    stat-id mapping, or our arithmetic is wrong -- and it would be wrong
    quietly, producing plausible numbers on every surface."""
    checked, mismatches = 0, []
    for entry in _fixture_players():
        player = entry.get("player") or {}
        block = _actuals(player)
        if not block or not block.get("stats"):
            continue
        ours = scoring.points_from_stats(block["stats"], DYNASTY_SCORING)
        theirs = block["appliedTotal"]
        checked += 1
        if abs(ours - theirs) > 0.005:
            mismatches.append((player.get("fullName"), round(ours, 2),
                               round(theirs, 2)))
    assert checked >= 50, f"only {checked} players had totals — fixture too thin"
    assert not mismatches, f"disagrees with ESPN for: {mismatches[:5]}"


def test_a_wrong_vector_would_be_caught():
    """Guard on the guard: if the reconciliation above cannot fail, it proves
    nothing. Scoring goals at 3.0 instead of 2.0 must break it."""
    wrong = dict(DYNASTY_SCORING, **{"13": 3.0})
    disagreements = 0
    for entry in _fixture_players():
        block = _actuals((entry.get("player") or {}))
        if not block or not block.get("stats"):
            continue
        if abs(scoring.points_from_stats(block["stats"], wrong)
               - block["appliedTotal"]) > 0.005:
            disagreements += 1
    assert disagreements > 20


def test_mcdavid_lands_where_espn_shows_him():
    """A per-game sanity anchor in the units the dashboard displays: elite
    forwards sit near 3, not 30 or 0.3."""
    mcd = next(e["player"] for e in _fixture_players()
               if e["player"]["fullName"] == "Connor McDavid")
    block = _actuals(mcd)
    total = scoring.points_from_stats(block["stats"], DYNASTY_SCORING)
    games = block["stats"]["30"]
    assert total == pytest.approx(block["appliedTotal"], abs=0.005)
    assert scoring.per_game(total, games) == pytest.approx(3.20, abs=0.05)


def test_unplayed_players_average_to_none_not_zero():
    """A player with no games is out of the comparison, not bad at hockey.
    Zero would sort him beneath every player who has actually produced."""
    assert scoring.per_game(0.0, 0) is None
    assert scoring.per_game(120.0, None) is None
    assert scoring.per_game(82.0, 41) == 2.0


def test_zero_weighted_stats_are_not_read_at_all():
    """Most of the vector is worth 0.0. Carrying those means a column read per
    player per stat to multiply by nothing."""
    cols = scoring.scored_columns(DYNASTY_SCORING, player_type="skater")
    ids = {stat_id for stat_id, _c, _p in cols}
    assert "30" not in ids and "16" not in ids     # both 0.0
    assert {"13", "14", "28", "29", "31", "32"} <= ids


def test_two_stats_scoring_the_same_column_is_refused():
    """statIds 30 and 34 are BOTH games played. A league scoring both would
    have that column read twice and every total inflated -- silently, with
    entirely plausible results. Both are 0.0 in our leagues, so this has never
    fired; it must still fail loudly rather than double-count."""
    collide = dict(DYNASTY_SCORING, **{"30": 1.0, "34": 1.0})
    assert canonical_column("30", "skater") == canonical_column("34", "skater")
    with pytest.raises(scoring.ScoringCollision):
        scoring.scored_columns(collide, player_type="skater")


def test_goalie_and_skater_vectors_resolve_to_their_own_columns():
    """The same statId can mean different things per position -- 31 is hits for
    a skater and has no goalie meaning at all -- so the vector must be resolved
    against the position being scored."""
    skater = {c for _s, c, _p in
              scoring.scored_columns(DYNASTY_SCORING, player_type="skater")}
    goalie = {c for _s, c, _p in
              scoring.scored_columns(DYNASTY_SCORING, player_type="goalie")}
    assert "hits" in skater and "hits" not in goalie
    assert {"wins", "saves", "shutouts", "goals_against"} <= goalie
    assert "goals" in skater


def test_scoring_vector_comes_from_ingested_settings(Session):
    s = Session()
    s.add(LeagueSettings(league_id=DYNASTY, season=2027, name="Test",
                         team_count=12, scoring_json=json.dumps({"13": 2.0}),
                         roster_slots_json="{}"))
    s.commit()
    assert scoring.scoring_vector(s, league_id=DYNASTY, season=2027) == {"13": 2.0}


def test_a_missing_settings_row_raises_instead_of_scoring_everything_zero(Session):
    """An empty vector would make every player worth 0.0 and every surface
    report that nobody has value -- a wrong answer that looks like data."""
    s = Session()
    with pytest.raises(LookupError):
        scoring.scoring_vector(s, league_id=DYNASTY, season=1999)


def test_points_from_a_stored_row_matches_points_from_raw_stats(Session):
    """The DB path and the payload path must agree, or the dashboard and the
    reconciliation above would be measuring different things."""
    s = Session()
    row = NhlStat(player_id=1, season=2026, split="total", source="espn",
                  goals=48, assists=90, shots_on_goal=306, hat_tricks=3,
                  hits=20, blocks=16, ppp=40, shp=1, games_played=82)
    raw = {"13": 48, "14": 90, "29": 306, "28": 3, "31": 20, "32": 16,
           "38": 40, "39": 1, "30": 82}
    assert (scoring.points_from_row(row, DYNASTY_SCORING, player_type="skater")
            == pytest.approx(scoring.points_from_stats(raw, DYNASTY_SCORING)))


def test_null_columns_contribute_nothing_rather_than_raising(Session):
    """The last7 window legitimately has most columns NULL."""
    row = NhlStat(player_id=1, season=2026, split="last7", source="espn",
                  goals=1, games_played=3)
    assert scoring.points_from_row(row, DYNASTY_SCORING,
                                   player_type="skater") == 2.0


def test_goalie_row_scores_on_goalie_columns(Session):
    row = GoalieStat(player_id=1, season=2026, split="total", source="espn",
                     wins=39, saves=1353, shutouts=2, goals_against=132,
                     ot_losses=4, games_played=58)
    # 39*2 + 1353*0.2 + 2*2 + 132*-1.5 + 4*1
    assert scoring.points_from_row(row, DYNASTY_SCORING,
                                   player_type="goalie") == pytest.approx(158.6)
