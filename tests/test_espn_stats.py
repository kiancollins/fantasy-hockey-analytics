"""ESPN season-total stats -> nhl_stats (skaters) and goalie_stats (goalies).

Only ESPN reports hat tricks; the NHL summary has no such field. This is what
lets scoring reproduce ESPN's fantasy points for elite scorers. The goalie half
carries games started (statId 0), the §7.6 projected-starts input.
"""

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from ingestion import espn
from store import raw
from store.models import GoalieStat, NhlStat, Player, Team
from store.seed_teams import NHL_TEAMS

FIX = Path(__file__).parent / "fixtures" / "espn_market_dynasty.json"
AS_OF = date(2026, 9, 1)
MCDAVID_ESPN_ID = 3895074
# Wedgewood is the one fixture goalie whose GS != GP (43 starts, 45 games),
# so he is the only one who can tell statId 0 apart from statId 30.
WEDGEWOOD_ESPN_ID = 5622


@pytest.fixture
def env(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    for tricode, full_name in NHL_TEAMS:  # team_tricode is an FK
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    return s


def _land(s, players):
    return raw.land(s, source="espn", endpoint="test/kona", params={},
                    body=json.dumps({"players": players}).encode(), snapshot=True)


def test_ingests_the_season_total_actuals_not_projection_or_split(env):
    s = env
    payload = _land(s, [
        {"player": {
            "id": 3895074, "fullName": "Connor McDavid",
            "defaultPositionId": 1, "proTeamId": 6,
            "stats": [
                {"statSourceId": 1, "statSplitTypeId": 0, "seasonId": 2026,
                 "scoringPeriodId": 0,
                 "stats": {"28": 9.0}},   # projection — its own split
                {"statSourceId": 0, "statSplitTypeId": 1, "seasonId": 2026,
                 "stats": {"28": 1.0}},   # last-7 split — its OWN row
                {"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
                 "stats": {"13": 48.0, "14": 90.0, "16": 138.0, "28": 3.0,
                           "29": 306.0}},  # season total actuals
            ]}}
    ])
    s.commit()
    n = espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                                  needs_review=[], no_counterpart=[])
    assert n == 3                       # the total, the last-7 window, the projection
    row = s.scalars(select(NhlStat).filter_by(source="espn", split="total")).one()
    assert row.hat_tricks == 3          # NOT the 9.0 projection or 1.0 last-7
    assert row.goals == 48 and row.assists == 90 and row.points == 138
    assert row.shots_on_goal == 306

    # The window keeps its own numbers rather than inheriting the season's.
    week = s.scalars(select(NhlStat).filter_by(source="espn", split="last7")).one()
    assert week.hat_tricks == 1
    assert week.goals is None           # absent from the block, not zeroed


def test_every_reported_split_gets_its_own_row(env):
    """last7/last15/last30 are the buy-low/sell-high input and cannot be
    reconstructed from a season total after the fact."""
    s = env
    payload = _land(s, [
        {"player": {"id": 3895074, "fullName": "Connor McDavid",
                    "defaultPositionId": 1, "proTeamId": 6, "stats": [
            {"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
             "stats": {"13": 48.0, "30": 82.0}},
            {"statSourceId": 0, "statSplitTypeId": 1, "seasonId": 2026,
             "stats": {"13": 1.0, "30": 3.0}},
            {"statSourceId": 0, "statSplitTypeId": 2, "seasonId": 2026,
             "stats": {"13": 5.0, "30": 7.0}},
            {"statSourceId": 0, "statSplitTypeId": 3, "seasonId": 2026,
             "stats": {"13": 11.0, "30": 13.0}},
        ]}}
    ])
    s.commit()
    n = espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                                  needs_review=[], no_counterpart=[])
    assert n == 4
    got = {r.split: (r.goals, r.games_played)
           for r in s.scalars(select(NhlStat).filter_by(source="espn")).all()}
    assert got == {"total": (48, 82), "last7": (1, 3),
                   "last15": (5, 7), "last30": (11, 13)}


def test_an_unknown_split_id_is_skipped_not_guessed(env):
    """ESPN inventing a statSplitTypeId 4 must not silently land as some
    existing window -- that would corrupt whichever split it was folded into."""
    s = env
    payload = _land(s, [
        {"player": {"id": 3895074, "fullName": "Connor McDavid",
                    "defaultPositionId": 1, "proTeamId": 6, "stats": [
            {"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
             "stats": {"13": 48.0}},
            {"statSourceId": 0, "statSplitTypeId": 4, "seasonId": 2026,
             "stats": {"13": 99.0}},
        ]}}
    ])
    s.commit()
    n = espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                                  needs_review=[], no_counterpart=[])
    assert n == 1
    rows = s.scalars(select(NhlStat).filter_by(source="espn")).all()
    assert [r.split for r in rows] == ["total"]
    assert rows[0].goals == 48          # not 99


def test_a_player_with_only_a_projection_gets_a_projected_row_and_no_total(env):
    """A rookie: ESPN projects him but he has no actuals. The projection is
    stored as its own split (so he can be shown on it), never as a total."""
    s = env
    payload = _land(s, [
        {"player": {"id": 1, "fullName": "Rookie Nobody", "defaultPositionId": 1,
                    "proTeamId": 0, "stats": [
                        {"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
                         "scoringPeriodId": 0, "stats": {}},        # no games
                        {"statSourceId": 1, "statSplitTypeId": 0, "seasonId": 2026,
                         "scoringPeriodId": 0,
                         "stats": {"13": 19.0, "14": 23.0, "30": 72.0}}]}}
    ])
    s.commit()
    n = espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                                  needs_review=[], no_counterpart=[])
    assert n == 1
    (row,) = s.scalars(select(NhlStat)).all()
    assert row.split == "projected"
    assert (row.goals, row.assists, row.games_played) == (19, 23, 72)
    # ESPN never projects hat tricks: absent stays None. ZERO_WHEN_ABSENT was
    # established on actuals and does not extend to a projection.
    assert row.hat_tricks is None


def test_only_the_requested_seasons_projection_is_stored(env):
    """ESPN keeps last season's projection in the same array."""
    s = env
    payload = _land(s, [
        {"player": {"id": 1, "fullName": "Rookie Nobody", "defaultPositionId": 1,
                    "proTeamId": 0, "stats": [
                        {"statSourceId": 1, "statSplitTypeId": 0, "seasonId": 2026,
                         "scoringPeriodId": 0, "stats": {"13": 5.0}},
                        {"statSourceId": 1, "statSplitTypeId": 0, "seasonId": 2027,
                         "scoringPeriodId": 0, "stats": {"13": 19.0}}]}}
    ])
    s.commit()
    espn.transform_espn_stats(s, payload, season=2027, as_of=AS_OF,
                              needs_review=[], no_counterpart=[])
    (row,) = s.scalars(select(NhlStat)).all()
    assert (row.season, row.split, row.goals) == (2027, "projected", 19)


def test_goalies_land_in_goalie_stats_not_nhl_stats(env):
    s = env
    payload = _land(s, [
        {"player": {"id": 2976847, "fullName": "Andrei Vasilevskiy",
                    "defaultPositionId": 5, "proTeamId": 20, "stats": [
                        {"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
                         "stats": {"0": 58.0, "1": 39.0, "2": 15.0, "9": 4.0,
                                   "30": 58.0, "4": 132.0, "6": 1353.0,
                                   "7": 2.0, "3": 1483.0}}]}}
    ])
    s.commit()
    n = espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                                  needs_review=[], no_counterpart=[])
    assert n == 1
    assert s.scalars(select(NhlStat)).first() is None  # not the skater table

    row = s.scalars(select(GoalieStat).filter_by(source="espn", split="total")).first()
    assert (row.wins, row.losses, row.ot_losses) == (39, 15, 4)
    assert (row.saves, row.goals_against, row.shutouts) == (1353, 132, 2)
    assert (row.games_played, row.games_started) == (58, 58)
    assert row.shots_against == 1483


def test_goalie_rate_stats_keep_their_precision(env):
    """save_pct and gaa are Float columns. The skater path rounds every value to
    an int, which would flatten .91233985 to 1 and 2.30853312 to 2."""
    s = env
    payload = _land(s, [
        {"player": {"id": 2976847, "fullName": "Andrei Vasilevskiy",
                    "defaultPositionId": 5, "proTeamId": 20, "stats": [
                        {"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
                         "stats": {"30": 58.0, "11": 0.91233985,
                                   "10": 2.30853312, "8": 205845.0}}]}}
    ])
    s.commit()
    espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                              needs_review=[], no_counterpart=[])
    row = s.scalars(select(GoalieStat).filter_by(source="espn")).first()
    assert row.save_pct == pytest.approx(0.91233985)
    assert row.gaa == pytest.approx(2.30853312)
    assert row.toi_seconds == 205845          # seconds, stored as an int


def test_real_fixture_wedgewood_games_started_is_not_games_played(env):
    """statId 0 is games STARTED, not a duplicate of games_played (statId 30).

    16 of the 66 goalies in the live payload have GS == GP because they were
    never relieved, so a fixture picked at random would pass either way.
    Wedgewood's 43 starts in 45 appearances is what discriminates.
    """
    s = env
    payload = raw.land(s, source="espn", endpoint="dynasty/kona_player_info",
                       params={}, body=FIX.read_bytes(), snapshot=True)
    s.commit()
    espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                              needs_review=[], no_counterpart=[])

    fixture = json.loads(FIX.read_text(encoding="utf-8"))
    wedge = next(e["player"] for e in fixture["players"]
                 if e["player"]["id"] == WEDGEWOOD_ESPN_ID)
    block = next(b for b in wedge["stats"]
                 if b["statSourceId"] == 0 and b["statSplitTypeId"] == 0
                 and b["seasonId"] == 2026)
    assert block["stats"]["0"] != block["stats"]["30"], "fixture no longer discriminates"

    player = s.scalars(select(Player).where(
        Player.espn_id == WEDGEWOOD_ESPN_ID)).first()
    row = s.scalars(select(GoalieStat).filter_by(
        player_id=player.player_id, source="espn", split="total")).first()
    assert row.games_started == int(block["stats"]["0"]) == 43
    assert row.games_played == int(block["stats"]["30"]) == 45


def test_real_fixture_mcdavid_hat_tricks(env):
    """End-to-end against the committed real kona payload: McDavid's hat_tricks
    must equal the fixture's own season-total statId 28."""
    s = env
    payload = raw.land(s, source="espn", endpoint="dynasty/kona_player_info",
                       params={}, body=FIX.read_bytes(), snapshot=True)
    s.commit()
    n = espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                                  needs_review=[], no_counterpart=[])
    assert n > 0

    fixture = json.loads(FIX.read_text(encoding="utf-8"))
    mcd = next(e["player"] for e in fixture["players"]
               if e["player"]["id"] == MCDAVID_ESPN_ID)
    block = next(b for b in mcd["stats"]
                 if b["statSourceId"] == 0 and b["statSplitTypeId"] == 0
                 and b["seasonId"] == 2026)
    expected = int(round(block["stats"]["28"]))

    player = s.scalars(select(Player).where(Player.espn_id == MCDAVID_ESPN_ID)).first()
    row = s.scalars(select(NhlStat).filter_by(
        player_id=player.player_id, source="espn", split="total")).first()
    assert row.hat_tricks == expected


def test_two_league_passes_in_one_transaction_do_not_duplicate(env):
    """scripts.ingest._run_espn loops BOTH leagues and commits once at the end.
    ESPN's season stats are league-independent, so the second pass rewrites the
    same (player, season, split, source, as_of) key the first pass just added.

    The session is autoflush=False, so the second pass's existence check cannot
    see the first pass's pending row. On a fresh DB this is masked: the mapper
    flushes when it mints a new Player, which incidentally flushes the stat rows
    too. Once the players already exist -- i.e. every run after the first -- no
    flush happens and the commit dies on the UNIQUE constraint.
    """
    s = env
    skater_and_goalie = [
        {"player": {"id": 3895074, "fullName": "Connor McDavid",
                    "defaultPositionId": 1, "proTeamId": 6, "stats": [
                        {"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
                         "stats": {"13": 48.0, "28": 3.0}}]}},
        {"player": {"id": 2976847, "fullName": "Andrei Vasilevskiy",
                    "defaultPositionId": 5, "proTeamId": 20, "stats": [
                        {"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
                         "stats": {"1": 39.0, "0": 58.0}}]}},
    ]
    payload = _land(s, skater_and_goalie)
    s.commit()

    # An earlier day's run, which is what puts both players in the hub.
    espn.transform_espn_stats(s, payload, season=2026, as_of=date(2026, 8, 31),
                              needs_review=[], no_counterpart=[])
    s.commit()

    # Today's run: two league passes, one commit, no new players to flush.
    for _ in range(2):
        espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                                  needs_review=[], no_counterpart=[])
    s.commit()

    assert len(s.scalars(select(NhlStat).filter_by(as_of_date=AS_OF)).all()) == 1
    assert len(s.scalars(select(GoalieStat).filter_by(as_of_date=AS_OF)).all()) == 1


def test_a_missing_hat_trick_key_is_zero_but_other_missing_stats_stay_none(env):
    """ESPN omits statId 28 unless it is non-zero (77 of 942 skaters carried it
    in the 2027 payload, never as 0), so a season line without it means none.
    That rule is for hat tricks ONLY -- a skater line missing, say, hits is
    still unknown, not zero."""
    s = env
    line = {"13": 10.0, "14": 20.0, "30": 50.0}       # no 28, no hits (31)
    player = {"id": 777, "fullName": "No Hatty", "defaultPositionId": 1,
              "proTeamId": 22, "stats": [{"seasonId": 2026, "statSourceId": 0,
              "statSplitTypeId": 0, "scoringPeriodId": 0, "stats": line}]}
    payload = _land(s, [{"player": player}])
    espn.transform_espn_stats(s, payload, season=2026, as_of=AS_OF,
                              needs_review=[], no_counterpart=[])
    row = s.scalars(select(NhlStat).filter_by(source="espn", split="total")).one()
    assert row.hat_tricks == 0
    assert row.hits is None


def test_the_real_fixture_has_skaters_without_the_hat_trick_key(env):
    """The premise, checked on the committed payload rather than asserted."""
    fixture = json.loads(FIX.read_text(encoding="utf-8"))
    lines = [b["stats"] for e in fixture["players"] for b in e["player"].get("stats") or []
             if b["statSourceId"] == 0 and b["statSplitTypeId"] == 0
             and e["player"].get("defaultPositionId") != 5 and b["stats"].get("30")]
    assert any("28" not in l for l in lines)
    assert all(l["28"] != 0 for l in lines if "28" in l)
