"""scripts/dashboard.py -- finding YOUR team in each league."""

import json
from datetime import date

from scripts import dashboard
from store import raw

MTEAM = {"teams": [
    {"id": 3, "owners": ["{AAAA-1111}"]},
    {"id": 11, "owners": ["{BBBB-2222}", "{Kian-Swid}"]},       # co-owned, mixed case
]}


def _land(s, season):
    raw.land(s, source="espn", endpoint="redraft/mTeam",
             params={"league_id": 1, "season": season, "view": "mTeam"},
             body=json.dumps(MTEAM).encode())
    s.commit()


def test_your_team_is_the_one_your_swid_owns(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    monkeypatch.setenv("SWID", "{kian-swid}")          # case differs from ESPN's
    s = Session()
    _land(s, 2027)
    assert dashboard.my_team(s, "redraft", 2027) == 11


def test_no_match_is_none_not_a_guess(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    monkeypatch.setenv("SWID", "{SOMEONE-ELSE}")
    s = Session()
    _land(s, 2027)
    assert dashboard.my_team(s, "redraft", 2027) is None


def test_only_this_seasons_capture_is_read(Session, tmp_path, monkeypatch):
    """A team id from last season's league would be the wrong team."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    monkeypatch.setenv("SWID", "{KIAN-SWID}")
    s = Session()
    _land(s, 2026)
    assert dashboard.my_team(s, "redraft", 2027) is None


# ------------------------------------------------------------ season toggle

def _card(pid, fpg, position="C"):
    c = {f: None for f in dashboard.SEASON_FIELDS}
    c.update(player_id=pid, position=position, fpts_per_game=fpg, tier="good",
             qualified=True, stat_line=[], start_group="F")
    return c


def test_every_card_carries_both_seasons():
    base = [_card(1, 2.79), _card(2, 1.0)]
    alt = {1: _card(1, 4.0)}
    dashboard._attach_seasons(base, alt, "2026", "2027")
    assert base[0]["by_season"]["2026"]["fpts_per_game"] == 2.79
    assert base[0]["by_season"]["2027"]["fpts_per_game"] == 4.0


def test_a_season_he_has_no_line_in_is_empty_not_zero():
    base = [_card(2, 1.0, position="D")]
    dashboard._attach_seasons(base, {}, "2026", "2027")
    empty = base[0]["by_season"]["2027"]
    assert empty["fpts_per_game"] is None and empty["tier"] == "none"
    assert empty["qualified"] is False
    assert empty["start_group"] == "D"          # still filterable by position


def test_slimming_moves_every_season_field_under_by_season():
    c = _card(1, 2.79)
    c["stat_line"] = [{"column": "goals", "label": "G", "weight": 2.0,
                       "total": 10, "per_game": 0.5, "fpts_per_game": 1.0}]
    dashboard._attach_seasons([c], {}, "2026", "2027")
    defs = dashboard._slim_stat_lines([c])
    assert defs["skater"][0]["column"] == "goals"
    assert c["by_season"]["2026"]["stat_line"] == {"goals": [10, 0.5, 1.0]}
    assert not any(f in c for f in dashboard.SEASON_FIELDS)


# ---------------------------------------------------------------- freshness

def _land_roster(s, season, body=b"{}"):
    raw.land(s, source="espn", endpoint="redraft/mRoster",
             params={"league_id": 1, "season": season, "view": "mRoster"}, body=body)
    s.commit()


def test_freshness_is_when_espn_was_last_captured(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    _land_roster(s, 2027)
    out = dashboard.captured_at(s, "redraft", 2027)
    assert out.endswith("Z") and "T" in out


def test_freshness_ignores_another_seasons_capture(Session, tmp_path, monkeypatch):
    """A --season 2026 backfill lands later than today's capture; it must not
    make last season's payload look like the newest data."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    _land_roster(s, 2026)
    assert dashboard.captured_at(s, "redraft", 2027) is None


# ------------------------------------------------------------- next match

def _matchup(s, period, home, away):
    from store.models import FantasyMatchup
    from league_settings import SEASON
    s.add(FantasyMatchup(league_id=1, season=SEASON, matchup_period=period,
                         as_of_date=date(2026, 10, 4), home_team_id=home,
                         away_team_id=away))


def test_next_match_is_next_weeks_opponent_not_this_weeks(Session):
    s = Session()
    _matchup(s, 1, 10, 11)          # this week, under way
    _matchup(s, 2, 10, 12)          # next week
    _matchup(s, 2, 11, None)        # 11 has a bye next week
    s.commit()
    nxt = dashboard.next_matches(s, 1, current_period=1)
    assert set(nxt) == {10, 11, 12}
    assert nxt[11] == (None, True)                       # a real bye
    assert nxt[10][1] is False and nxt[12][1] is False   # an opponent, not a bye


def test_past_the_last_week_there_is_no_next_match_and_no_bye(Session):
    s = Session()
    _matchup(s, 24, 10, 11)
    s.commit()
    assert dashboard.next_matches(s, 1, current_period=24) == {}
