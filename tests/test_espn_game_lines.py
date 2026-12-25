"""ESPN per-game stat lines (kona_playercard, statSplitTypeId 5), from the REAL
response captured 2026-10-02: McDavid and Shesterkin, their team's last 10
game days across 2025-26 and 2026-27."""

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from engine import scoring
from ingestion import espn
from store import raw
from store.models import GoalieStat, NhlStat, Player, Team
from store.seed_teams import NHL_TEAMS

FIX = Path(__file__).parent / "fixtures" / "espn_game_lines.json"
OPENER = date(2026, 9, 29)
# The leagues' skater scoring (both identical): G 2, A 1, SOG .1, hits .1,
# blocks .25, PPP .5, SHP .5, hat trick 2.
SKATER_VECTOR = {"13": 2.0, "14": 1.0, "29": 0.1, "31": 0.1, "32": 0.25,
                 "38": 0.5, "39": 0.5, "28": 2.0}


@pytest.fixture
def env(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    return s


def _run(s, season=2027):
    payload = raw.land(s, source="espn", endpoint="test/kona_playercard", params={},
                       body=FIX.read_bytes())
    nr, nc = [], []
    n = espn.transform_game_lines(s, payload, season=season, opener=OPENER,
                                  needs_review=nr, no_counterpart=nc)
    s.flush()
    return n, nr


def _lines(s, model, name):
    pid = s.scalars(select(Player.player_id).filter_by(full_name=name)).one()
    return {r.as_of_date: r for r in s.scalars(select(model).filter_by(
        player_id=pid, split="game"))}


def test_a_period_is_a_day_counted_from_opening_night():
    assert espn.period_date(OPENER, 1) == date(2026, 9, 29)
    assert espn.period_date(OPENER, 3) == date(2026, 10, 1)
    # 2025-26 opened Oct 7; period 192 is McDavid's Apr 16 game in the NHL log.
    assert espn.period_date(date(2025, 10, 7), 192) == date(2026, 4, 16)


def test_each_game_played_is_one_row_dated_by_the_game(env):
    s = env
    n, nr = _run(s)
    assert not nr
    mcdavid = _lines(s, NhlStat, "Connor McDavid")
    assert sorted(mcdavid) == [date(2026, 9, 29), date(2026, 10, 1)]
    g = mcdavid[date(2026, 10, 1)]
    # The NHL log and boxscore for that game: 1 G, 4 A, 3 SOG, 0 hits,
    # 2 blocks, 2 PPP, 1 SHP -- hits and blocks being what the NHL log lacks.
    assert (g.goals, g.assists, g.shots_on_goal, g.hits, g.blocks, g.ppp, g.shp) == \
        (1, 4, 3, 0, 2, 2, 1)
    assert sorted(_lines(s, GoalieStat, "Igor Shesterkin")) == [
        date(2026, 9, 29), date(2026, 10, 1)]


def test_our_points_for_each_game_equal_espns(env):
    s = env
    _run(s)
    mcdavid = _lines(s, NhlStat, "Connor McDavid")
    pts = {d: round(scoring.points_from_row(r, SKATER_VECTOR, player_type="skater"), 2)
           for d, r in mcdavid.items()}
    assert pts == {date(2026, 9, 29): 2.1, date(2026, 10, 1): 8.3}   # ESPN's appliedTotal


def test_a_game_he_did_not_play_writes_no_row(env):
    """Shesterkin's 2025-26 blocks include empty ones -- NYR games he sat."""
    s = env
    _run(s, season=2026)
    shesterkin = _lines(s, GoalieStat, "Igor Shesterkin")
    data = json.loads(FIX.read_text("utf-8"))
    blocks = [b for p in data["players"] if p["player"]["fullName"] == "Igor Shesterkin"
              for b in p["player"]["stats"]
              if b["statSplitTypeId"] == 5 and b["seasonId"] == 2026]
    assert len(shesterkin) == sum(1 for b in blocks if b["stats"])
    assert len(shesterkin) < len(blocks)


def test_only_the_requested_season_is_written(env):
    s = env
    _run(s, season=2027)
    seasons = {r.season for r in s.scalars(select(NhlStat))}
    assert seasons == {2027}


def test_a_rerun_updates_rather_than_duplicates(env):
    s = env
    n1, _ = _run(s)
    n2, _ = _run(s)
    assert n1 == n2
    assert len(s.scalars(select(NhlStat).filter_by(split="game")).all()) == 2


def test_two_passes_in_one_transaction_do_not_collide(env):
    """Two ESPN records can map to ONE player (a duplicate record folded by a
    `same` verdict -- Legault, 2026-10-02), so the same game can be written
    twice before anything commits. The session does not autoflush; without
    the transform's own flush the second pass misses the first's row."""
    s = env
    payload = raw.land(s, source="espn", endpoint="test/kona_playercard", params={},
                       body=FIX.read_bytes())
    for _ in range(2):
        espn.transform_game_lines(s, payload, season=2027, opener=OPENER,
                                  needs_review=[], no_counterpart=[])
    s.flush()
    assert len(s.scalars(select(NhlStat).filter_by(split="game")).all()) == 2
