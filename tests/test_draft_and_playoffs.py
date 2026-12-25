"""Draft ingestion, the draft board, and the projected playoff bracket."""

import json
from datetime import date

import pytest
from sqlalchemy import select

from engine import league
from ingestion import espn
from store import raw
from store.models import DraftPick, FantasyTeam, LeagueSettings, Player

DYNASTY = 1408458224
TODAY = date(2026, 11, 20)


@pytest.fixture
def env(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    s.add(LeagueSettings(league_id=DYNASTY, season=2027, name="L", team_count=12,
                         playoff_team_count=6, matchup_periods=24,
                         scoring_json="{}", roster_slots_json="{}"))
    s.commit()
    return s


def _land(s, picks):
    return raw.land(s, source="espn", endpoint="test/mDraftDetail", params={},
                    body=json.dumps({"draftDetail": {"picks": picks}}).encode(),
                    snapshot=False)


def _pick(overall, team, player_id, *, rnd=1, keeper=False, auto=0):
    return {"overallPickNumber": overall, "roundId": rnd, "roundPickNumber": overall,
            "teamId": team, "playerId": player_id, "keeper": keeper,
            "autoDraftTypeId": auto, "lineupSlotId": 3}


def _seed_teams(s, seeds):
    for team_id, seed in seeds.items():
        s.add(FantasyTeam(league_id=DYNASTY, espn_team_id=team_id, season=2027,
                          as_of_date=TODAY, name=f"Team {team_id}",
                          playoff_seed=seed))
    s.commit()


def test_unmade_picks_are_not_stored_as_selections_of_player_zero(env):
    """ESPN publishes the whole pick grid BEFORE a draft, with playerId -1.
    Storing those would invent a full draft of a nonexistent player."""
    s = env
    payload = _land(s, [_pick(1, 10, -1), _pick(2, 11, -1), _pick(3, 12, 555)])
    s.commit()
    n = espn.transform_draft(s, payload, league_id=DYNASTY, season=2027)
    s.commit()
    assert n == 1
    assert [p.overall_pick for p in s.scalars(select(DraftPick))] == [3]


def test_picks_resolve_to_the_hub_by_espn_id(env):
    s = env
    s.add(Player(natural_key="espn:555", full_name="Drafted Guy",
                 normalized_name="drafted guy", primary_position="C",
                 is_goalie=False, espn_id=555))
    s.commit()
    payload = _land(s, [_pick(1, 10, 555)])
    s.commit()
    espn.transform_draft(s, payload, league_id=DYNASTY, season=2027)
    s.commit()
    row = s.scalars(select(DraftPick)).one()
    assert row.player_id is not None
    assert row.espn_player_id == 555


def test_an_unknown_player_keeps_the_espn_id_rather_than_dropping_the_pick(env):
    """A pick we cannot resolve still happened. Dropping it would leave a hole
    in the draft order that reads as though nobody picked."""
    s = env
    payload = _land(s, [_pick(1, 10, 99999)])
    s.commit()
    espn.transform_draft(s, payload, league_id=DYNASTY, season=2027)
    s.commit()
    row = s.scalars(select(DraftPick)).one()
    assert row.player_id is None and row.espn_player_id == 99999


def test_keepers_are_flagged_not_presented_as_picks(env):
    """In a keeper league the early rounds are keepers. Showing one as a
    first-round selection misstates what the team spent to get him."""
    s = env
    payload = _land(s, [_pick(1, 10, 555, keeper=True),
                        _pick(2, 11, 556, keeper=False)])
    s.commit()
    espn.transform_draft(s, payload, league_id=DYNASTY, season=2027)
    s.commit()
    rows = {p.overall_pick: p for p in s.scalars(select(DraftPick))}
    assert rows[1].keeper is True and rows[2].keeper is False


def test_rerunning_a_draft_updates_rather_than_duplicates(env):
    s = env
    for player_id in (555, 777):
        payload = _land(s, [_pick(1, 10, player_id)])
        s.commit()
        espn.transform_draft(s, payload, league_id=DYNASTY, season=2027)
        s.commit()
    row = s.scalars(select(DraftPick)).one()
    assert row.espn_player_id == 777


def test_six_team_bracket_byes_the_top_two_seeds(env):
    """Six teams in an eight-slot bracket. 1 and 2 sit out round one; the
    round-one games are 4v5 and 3v6."""
    s = env
    _seed_teams(s, {i: i for i in range(1, 13)})
    b = league.playoff_bracket(s, league_id=DYNASTY, season=2027)

    assert b["bracket_size"] == 8
    assert [t["rank"] for t in b["byes"]] == [1, 2]
    games = b["rounds"][0]["games"]
    played = [(g["home"]["rank"], g["away"]["rank"])
              for g in games if not g["bye"]]
    assert sorted(played) == [(3, 6), (4, 5)]


def test_the_top_two_seeds_cannot_meet_before_the_final(env):
    s = env
    _seed_teams(s, {i: i for i in range(1, 13)})
    b = league.playoff_bracket(s, league_id=DYNASTY, season=2027)
    order = league._bracket_order(b["bracket_size"])
    half = len(order) // 2
    assert 1 in order[:half] and 2 in order[half:]
    assert len(b["rounds"]) == 3          # quarters, semis, final


def test_the_bracket_only_admits_the_playoff_team_count(env):
    s = env
    _seed_teams(s, {i: i for i in range(1, 13)})
    b = league.playoff_bracket(s, league_id=DYNASTY, season=2027)
    seeds = [t["rank"] for t in b["qualified"]]
    assert seeds == [1, 2, 3, 4, 5, 6]
    assert [t["rank"] for t in b["eliminated"]] == [7, 8, 9, 10, 11, 12]


def test_playoff_rounds_start_after_the_regular_season(env):
    """Round one is the period AFTER matchupPeriodCount, not period 1."""
    s = env
    _seed_teams(s, {i: i for i in range(1, 13)})
    b = league.playoff_bracket(s, league_id=DYNASTY, season=2027)
    assert [r["period"] for r in b["rounds"]] == [25, 26, 27]


def test_a_league_with_no_standings_yields_an_empty_bracket(env):
    s = env
    b = league.playoff_bracket(s, league_id=DYNASTY, season=2027)
    assert b["rounds"] == [] and b["byes"] == []
