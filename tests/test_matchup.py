"""engine/matchup.py -- the week's head-to-head, built night by night."""

import json
from datetime import date, timedelta

import pytest

from engine import matchup
from store.models import (EspnMarket, EspnRoster, FantasyMatchup, GoalieStat,
                          Injury, LeagueSettings, NhlSchedule, NhlStat, Player,
                          Team)
from store.seed_teams import NHL_TEAMS

LEAGUE = 1408458224
AS_OF = date(2026, 9, 23)
OPENER = date(2026, 9, 29)                     # a Tuesday, as in 2026-27
SCORING = json.dumps({"13": 2.0, "14": 1.0, "1": 2.0})   # G, A; goalie W
# Small lineup so overflow is easy to build: 2 F, 1 D, 1 UTIL, 1 G.
SLOTS = json.dumps({"3": 2, "4": 1, "6": 1, "5": 1, "7": 6, "8": 1})
_ids = iter(range(2026020001, 2026029999))


@pytest.fixture
def league(Session):
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.add(LeagueSettings(league_id=LEAGUE, season=2027, name="Test", team_count=2,
                         scoring_json=SCORING, roster_slots_json=SLOTS))
    s.add(FantasyMatchup(league_id=LEAGUE, season=2027, matchup_period=1,
                         as_of_date=AS_OF, home_team_id=4, away_team_id=10,
                         home_points=0.0, away_points=0.0, winner="UNDECIDED"))
    s.commit()
    return s


def _game(s, day, home="EDM", away="CGY", game_id=None):
    s.add(NhlSchedule(game_id=game_id or next(_ids), game_date=day,
                      home_tricode=home, away_tricode=away, season=2027))


def _player(s, name, pos, *, team="EDM", fantasy=10, goals=None, games=None,
            injury=None, proj=None, starts=None, wins=None):
    p = Player(natural_key=f"k:{name}", full_name=name, normalized_name=name.lower(),
               team_tricode=team, primary_position=pos, is_goalie=(pos == "G"))
    s.add(p)
    s.flush()
    s.add(EspnRoster(league_id=LEAGUE, player_id=p.player_id, season=2027,
                     as_of_date=AS_OF, espn_team_id=fantasy, lineup_slot="3",
                     is_free_agent=False, injury_status=injury))
    if games is not None and pos == "G":
        s.add(GoalieStat(player_id=p.player_id, season=2026, split="total",
                         source="espn", as_of_date=AS_OF, games_played=games,
                         games_started=starts, wins=wins))
    elif games is not None:
        s.add(NhlStat(player_id=p.player_id, season=2026, split="total",
                      source="espn", as_of_date=AS_OF, goals=goals, games_played=games))
    if proj is not None:
        s.add(EspnMarket(league_id=LEAGUE, player_id=p.player_id, season=2027,
                         as_of_date=AS_OF, espn_projected_points=proj[0],
                         espn_projected_games=proj[1]))
    s.flush()
    return p


def _page(s, today=date(2026, 9, 24)):
    return matchup.matchup_page(s, league_id=LEAGUE, season=2027, team_id=10,
                                period=1, stats_season=2026, today=today)


def _by_name(side):
    return {p["name"]: p for p in side["players"]}


# ------------------------------------------------------------------ weeks

def test_week_one_runs_opening_night_to_the_first_sunday():
    assert matchup.week_dates(OPENER, 1) == (date(2026, 9, 29), date(2026, 10, 4))


def test_later_weeks_run_monday_to_sunday():
    assert matchup.week_dates(OPENER, 2) == (date(2026, 10, 5), date(2026, 10, 11))
    assert matchup.week_dates(OPENER, 3) == (date(2026, 10, 12), date(2026, 10, 18))


def test_the_rule_reproduces_last_seasons_observed_weeks():
    """2025-26 opened Tue Oct 7; its per-day matchup points put week 1 at
    Oct 7-12 and week 17 at Jan 26 - Feb 1 (observed in the landed payload)."""
    opener = date(2025, 10, 7)
    assert matchup.week_dates(opener, 1) == (date(2025, 10, 7), date(2025, 10, 12))
    assert matchup.week_dates(opener, 17) == (date(2026, 1, 26), date(2026, 2, 1))


# ---------------------------------------------------------------- nights

def test_the_opponent_is_found_whichever_side_we_are(league):
    s = league
    _game(s, OPENER)
    _player(s, "Mine", "C", goals=40, games=80)
    _player(s, "Theirs", "C", fantasy=4, goals=40, games=80)
    s.commit()
    page = _page(s)
    assert page["me"]["team_id"] == 10 and page["opponent"]["team_id"] == 4
    assert [p["name"] for p in page["opponent"]["players"]] == ["Theirs"]



def _matchup(s, home, away, period=1, pts=(0.0, 0.0)):
    s.add(FantasyMatchup(league_id=LEAGUE, season=2027, matchup_period=period,
                         as_of_date=AS_OF, home_team_id=home, away_team_id=away,
                         home_points=pts[0], away_points=pts[1] if away else None,
                         winner="UNDECIDED"))


def test_every_other_game_this_week_is_built_from_its_own_rosters(league):
    s = league
    _matchup(s, 7, 8)
    _matchup(s, 2, 3, period=2)                 # next week: not this week's game
    _game(s, OPENER)
    _player(s, "Mine", "C", goals=40, games=80)
    _player(s, "Theirs", "C", fantasy=4, goals=40, games=80)
    _player(s, "Seven", "C", fantasy=7, goals=80, games=80)
    _player(s, "Eight", "D", fantasy=8, goals=10, games=80)
    s.commit()
    others = _page(s)["other_games"]
    assert [(g["home"]["team_id"], g["away"]["team_id"]) for g in others] == [(7, 8)]
    g = others[0]
    assert [p["name"] for p in g["home"]["players"]] == ["Seven"]
    assert [p["name"] for p in g["away"]["players"]] == ["Eight"]
    # The same night-by-night build as your own side, not a summary.
    assert g["home"]["projected"] == pytest.approx(2.0)
    assert g["home"]["players"][0]["nights"] == {OPENER.isoformat(): "start"}


def test_a_bye_elsewhere_in_the_league_stays_a_bye(league):
    s = league
    _matchup(s, 9, None)
    _game(s, OPENER)
    _player(s, "Nine", "C", fantasy=9, goals=40, games=80)
    s.commit()
    (g,) = _page(s)["other_games"]
    assert g["home"]["team_id"] == 9 and g["away"] is None


def test_other_games_have_no_score_until_a_night_is_played(league):
    s = league
    _matchup(s, 7, 8, pts=(3.0, 1.0))
    _game(s, OPENER)
    s.commit()
    assert _page(s, today=date(2026, 9, 28))["other_games"][0]["home"]["actual"] is None
    assert _page(s, today=date(2026, 9, 30))["other_games"][0]["home"]["actual"] == 3.0

def test_overflow_benches_the_lowest_average_and_counts_the_lost_game(league):
    """Five skaters play one night; 2 F + 1 D + 1 UTIL seat four of them."""
    s = league
    _game(s, OPENER)
    for name, goals in (("F1", 80), ("F2", 60), ("F3", 40), ("F4", 20)):
        _player(s, name, "C", goals=goals, games=80)
    _player(s, "D1", "D", goals=10, games=80)
    s.commit()
    me = _page(s)["me"]
    nights = {n: p["nights"][OPENER.isoformat()] for n, p in _by_name(me).items()}
    assert nights == {"F1": "start", "F2": "start", "F3": "start",
                      "D1": "start", "F4": "bench"}
    assert me["lost"] == [{"player_id": _by_name(me)["F4"]["player_id"],
                           "date": OPENER.isoformat()}]
    # F1+F2 in F, D1 in D, F3 in UTIL: 2.0 + 1.5 + 0.25 + 1.0
    assert me["projected"] == pytest.approx(4.75)
    # Each player's own share: what he scores on nights he is IN the lineup.
    own = {n: p["projected"] for n, p in _by_name(me).items()}
    assert own == {"F1": pytest.approx(2.0), "F2": pytest.approx(1.5),
                   "F3": pytest.approx(1.0), "D1": pytest.approx(0.25),
                   "F4": pytest.approx(0.0)}                 # benched: adds nothing
    assert sum(own.values()) == pytest.approx(me["projected"])


def test_util_takes_the_best_skater_left_whatever_his_position(league):
    s = league
    _game(s, OPENER)
    _player(s, "F1", "C", goals=80, games=80)
    _player(s, "F2", "C", goals=60, games=80)
    _player(s, "D1", "D", goals=40, games=80)
    _player(s, "D2", "D", goals=30, games=80)      # better than F3
    _player(s, "F3", "C", goals=10, games=80)
    s.commit()
    nights = {n: p["nights"][OPENER.isoformat()] for n, p in _by_name(_page(s)["me"]).items()}
    assert nights["D2"] == "start" and nights["F3"] == "bench"


def test_preseason_games_in_the_window_do_not_count(league):
    s = league
    _game(s, OPENER)                                            # regular season
    _game(s, date(2026, 9, 30), game_id=2026010099)            # preseason id
    _player(s, "Skater", "C", goals=40, games=80)
    s.commit()
    assert _by_name(_page(s)["me"])["Skater"]["games"] == 1


def test_no_average_falls_back_to_espns_projection_per_game(league):
    s = league
    _game(s, OPENER)
    _player(s, "Rookie", "C", proj=(102.0, 72.0))
    s.commit()
    me = _page(s)["me"]
    rookie = _by_name(me)["Rookie"]
    assert rookie["source"] == "espn"
    assert rookie["per_game"] == pytest.approx(102.0 / 72.0, abs=0.01)
    assert me["projected"] == pytest.approx(102.0 / 72.0, abs=0.01)
    assert me["unprojected_games"] == 0


def test_a_game_nobody_can_project_is_counted_not_scored_as_zero(league):
    s = league
    _game(s, OPENER)
    _player(s, "Unknown", "C")                                  # no stats, no projection
    s.commit()
    me = _page(s)["me"]
    assert _by_name(me)["Unknown"]["per_game"] is None
    assert me["unprojected_games"] == 1


def test_our_own_average_wins_over_espns_projection(league):
    s = league
    _game(s, OPENER)
    _player(s, "Both", "C", goals=40, games=80, proj=(300.0, 80.0))
    s.commit()
    both = _by_name(_page(s)["me"])["Both"]
    assert both["source"] == "actual" and both["per_game"] == pytest.approx(1.0)


def test_an_injured_player_takes_no_slot(league):
    s = league
    _game(s, OPENER)
    _player(s, "Hurt", "C", goals=80, games=80, injury="OUT")
    _player(s, "F2", "C", goals=40, games=80)
    _player(s, "F3", "C", goals=20, games=80)
    _player(s, "F4", "C", goals=10, games=80)
    s.commit()
    nights = {n: p["nights"][OPENER.isoformat()] for n, p in _by_name(_page(s)["me"]).items()}
    assert nights["Hurt"] == "out"
    assert nights["F4"] == "start"          # the seat Hurt would have taken


def test_a_goalie_is_projected_at_his_chance_of_starting(league):
    """41 starts of 82 -> half the nights. 30 wins in 50 games = 1.2 fpts/gm."""
    s = league
    _game(s, OPENER)
    _player(s, "Tandem", "G", games=50, starts=41, wins=30)
    s.commit()
    me = _page(s)["me"]
    assert _by_name(me)["Tandem"]["start_chance"] == pytest.approx(0.5)
    assert me["projected"] == pytest.approx(1.2 * 0.5)


def test_points_so_far_are_none_until_a_night_has_been_played(league):
    s = league
    _game(s, OPENER)
    _player(s, "Skater", "C", goals=40, games=80)
    s.commit()
    assert _page(s, today=date(2026, 9, 28))["me"]["actual"] is None
    assert _page(s, today=date(2026, 9, 30))["me"]["actual"] == 0.0


def test_players_are_listed_best_average_first_within_their_group(league):
    """The team page's order, and the order the lineup fills in -- so the
    player with MORE games but a lower average does not jump the queue."""
    s = league
    _game(s, OPENER)
    _game(s, date(2026, 9, 30))
    _player(s, "Low Busy", "C", goals=20, games=80, team="EDM")      # 2 games
    _player(s, "High Idle", "C", goals=60, games=80, team="TOR")     # 0 games
    _player(s, "Unknown", "C", team="EDM")
    _player(s, "Dman", "D", goals=80, games=80)
    s.commit()
    names = [p["name"] for p in _page(s)["me"]["players"]]
    assert names == ["High Idle", "Low Busy", "Unknown", "Dman"]


# --------------------------------------------------------------- injuries

def _report(s, player, back, status="Out"):
    s.add(Injury(player_id=player.player_id, as_of_date=AS_OF, status=status,
                 injury_type="Knee", return_date=back))


def test_an_injured_player_misses_only_the_nights_before_his_return(league):
    s = league
    for d in (OPENER, date(2026, 9, 30), date(2026, 10, 1)):
        _game(s, d)
    p = _player(s, "Knee", "C", goals=40, games=80, injury="OUT")
    _report(s, p, date(2026, 9, 30))
    s.commit()
    knee = _by_name(_page(s)["me"])["Knee"]
    assert knee["nights"] == {"2026-09-29": "out", "2026-09-30": "start",
                              "2026-10-01": "start"}
    assert knee["injury_return"] == "2026-09-30" and knee["on_report"] is True


def test_a_return_date_before_the_week_means_he_plays_all_of_it(league):
    """The fantasy status still says OUT; the report says he is back."""
    s = league
    _game(s, OPENER)
    p = _player(s, "Back Already", "D", goals=40, games=80, injury="OUT")
    _report(s, p, date(2026, 9, 26))
    s.commit()
    assert _by_name(_page(s)["me"])["Back Already"]["nights"] == {"2026-09-29": "start"}


def test_out_with_no_return_date_is_out_all_week(league):
    s = league
    _game(s, OPENER)
    _game(s, date(2026, 10, 3))
    p = _player(s, "Indefinite", "C", goals=40, games=80, injury="OUT")
    _report(s, p, None)
    s.commit()
    assert set(_by_name(_page(s)["me"])["Indefinite"]["nights"].values()) == {"out"}


def test_the_newest_report_is_the_one_used(league):
    """A return date that slipped: yesterday's capture said 9/29, today's 10/1."""
    s = league
    _game(s, OPENER)
    p = _player(s, "Slipped", "C", goals=40, games=80, injury="OUT")
    s.add(Injury(player_id=p.player_id, as_of_date=date(2026, 9, 22),
                 status="Out", return_date=date(2026, 9, 29)))
    _report(s, p, date(2026, 10, 1))
    s.commit()
    assert _by_name(_page(s)["me"])["Slipped"]["nights"] == {"2026-09-29": "out"}


# ---------------------------------------------------------------- pickups

def _fa(s, name, pos, **kw):
    p = _player(s, name, pos, fantasy=None, **kw)
    entry = s.query(EspnRoster).filter_by(player_id=p.player_id).one()
    entry.is_free_agent = True
    return p


def _picks(s, today=date(2026, 9, 24)):
    return {p["name"]: p for p in _page(s, today)["pickups"]}


def test_a_pickup_counts_only_nights_with_an_open_slot(league):
    """Lineup here is 2 F + 1 D + 1 UTIL. Night 1 the roster fills all three
    skater slots it can; night 2 nobody of ours plays."""
    s = league
    _game(s, OPENER, home="EDM", away="CGY")
    _game(s, date(2026, 9, 30), home="TOR", away="MTL")
    for i in range(3):
        _player(s, f"F{i}", "C", goals=60, games=80, team="EDM")   # F, F, UTIL
    _fa(s, "Pickup", "C", goals=40, games=80, team="EDM")
    _fa(s, "Leaf", "C", goals=40, games=80, team="TOR")
    s.commit()
    picks = _picks(s)
    assert "Pickup" not in picks                  # every F/UTIL seat taken, no add
    leaf = picks["Leaf"]
    assert leaf["games"] == 1 and leaf["nights"] == {"2026-09-30": "start"}
    assert leaf["plus_fpts"] == pytest.approx(1.0)


def test_outscoring_a_starter_is_a_swap_not_an_add(league):
    """A better free agent would take the slot and bench our worst starter --
    that game does not count as added."""
    s = league
    _game(s, OPENER)
    for i in range(3):
        _player(s, f"F{i}", "C", goals=20, games=80)
    _fa(s, "Star", "C", goals=90, games=80)
    s.commit()
    assert "Star" not in _picks(s)


def test_a_defenceman_can_use_the_open_util_slot(league):
    s = league
    _game(s, OPENER)
    _player(s, "D1", "D", goals=40, games=80)           # D slot full
    _fa(s, "Spare D", "D", goals=20, games=80)
    s.commit()
    assert _picks(s)["Spare D"]["nights"] == {"2026-09-29": "start"}


def test_a_goalie_pickup_is_worth_his_chance_of_starting(league):
    s = league
    _game(s, OPENER)
    _fa(s, "Backup", "G", games=50, starts=41, wins=30)   # 1.2/gm, starts half
    s.commit()
    assert _picks(s)["Backup"]["plus_fpts"] == pytest.approx(0.6)


def test_nights_already_played_cannot_be_picked_up(league):
    s = league
    _game(s, OPENER)
    _game(s, date(2026, 10, 2))
    _fa(s, "Late", "C", goals=40, games=80)
    s.commit()
    assert _picks(s, today=date(2026, 10, 1))["Late"]["nights"] == {"2026-10-02": "start"}


def test_an_injured_free_agent_counts_from_his_return(league):
    s = league
    _game(s, OPENER)
    _game(s, date(2026, 10, 2))
    p = _fa(s, "Mending", "C", goals=40, games=80, injury="OUT")
    _report(s, p, date(2026, 10, 1))
    s.commit()
    mending = _picks(s)["Mending"]
    assert mending["games"] == 1
    assert mending["nights"] == {"2026-09-29": "out", "2026-10-02": "start"}


def test_pickups_are_ranked_by_the_points_they_add(league):
    """Kian's example: 1.5 a game over 3 games (+4.5) beats 1.0 over 4 (+4.0).
    Ranking by games first filled the top with whichever team played most."""
    s = league
    for d in (OPENER, date(2026, 9, 30), date(2026, 10, 1), date(2026, 10, 2)):
        _game(s, d, home="NYR", away="CGY")
    for d in (OPENER, date(2026, 9, 30), date(2026, 10, 1)):
        _game(s, d, home="PHI", away="MTL")
    _fa(s, "Ranger", "C", goals=40, games=80, team="NYR")      # 1.0 x 4 = 4.0
    _fa(s, "Flyer", "C", goals=60, games=80, team="PHI")       # 1.5 x 3 = 4.5
    s.commit()
    picks = _page(s)["pickups"]
    assert [p["name"] for p in picks] == ["Flyer", "Ranger"]
    assert [(p["games"], p["plus_fpts"]) for p in picks] == [
        (3, pytest.approx(4.5)), (4, pytest.approx(4.0))]



def test_a_pickup_carries_his_line_and_power_play_unit(league):
    from store.models import LineDeployment
    s = league
    _game(s, OPENER)
    p = _fa(s, "Liner", "C", goals=40, games=80)
    s.add(LineDeployment(player_id=p.player_id, team_tricode="EDM", as_of_date=AS_OF,
                         forward_line=2, pp_unit=1))
    s.commit()
    liner = _picks(s)["Liner"]
    assert (liner["forward_line"], liner["defense_pair"], liner["pp_unit"]) == (2, None, 1)


def test_a_pickup_with_only_an_espn_projection_gets_a_full_card(league):
    s = league
    _game(s, OPENER)
    _fa(s, "Rookie", "C", proj=(102.0, 72.0))
    _fa(s, "Veteran", "C", goals=40, games=80)
    s.commit()
    page = _page(s)
    assert [c["name"] for c in page["extra_cards"]] == ["Rookie"]


def test_a_card_on_espns_projection_is_labelled_espn_in_the_matchup():
    card = {"fpts_per_game": 1.42, "basis": "projection", "espn_proj_per_game": 1.417}
    assert matchup.per_game(card) == (1.42, "espn")
    assert matchup.per_game({"fpts_per_game": 1.0, "basis": "actual"}) == (1.0, "actual")


# ----------------------------------------------------------- nights played

def _game_line(s, player, day, goals=0, assists=0):
    s.add(NhlStat(player_id=player.player_id, season=2027, split="game", source="espn",
                  as_of_date=day, goals=goals, assists=assists, games_played=1))


def test_a_night_already_played_carries_what_he_scored(league):
    s = league
    _game(s, OPENER)
    _game(s, OPENER + timedelta(days=2))
    p = _player(s, "Skater", "C", goals=40, games=80)
    _game_line(s, p, OPENER, goals=1, assists=1)                       # 2*1 + 1 = 3.0
    s.commit()
    me = _page(s, today=OPENER + timedelta(days=1))["me"]
    row = _by_name(me)["Skater"]
    assert row["results"] == {OPENER.isoformat(): 3.0}
    assert row["actual"] == 3.0


def test_tonight_and_later_are_not_results_yet(league):
    s = league
    _game(s, OPENER)
    p = _player(s, "Skater", "C", goals=40, games=80)
    _game_line(s, p, OPENER, goals=2)
    s.commit()
    row = _by_name(_page(s, today=OPENER)["me"])["Skater"]       # the game is tonight
    assert row["results"] == {} and row["actual"] is None


def test_no_game_played_this_week_is_no_score_not_zero(league):
    s = league
    _game(s, OPENER)
    _player(s, "Scratched", "C", goals=40, games=80)
    s.commit()
    row = _by_name(_page(s, today=OPENER + timedelta(days=1))["me"])["Scratched"]
    assert row["actual"] is None
