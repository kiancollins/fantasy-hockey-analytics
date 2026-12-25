"""engine/roster.py — the team page's grouping and ranking decisions.

The page groups by POSITION, not by lineup slot: where a player sits in this
week's lineup is a choice you change, what he is is not. IR is the deliberate
exception, because an IR player is unavailable rather than a worse forward.
"""

import json
from datetime import date

import pytest
from sqlalchemy import select

from engine import roster
from store.models import (EspnMarket, EspnRoster, LeagueSettings, LineDeployment, NhlStat,
                          Player, Team)
from store.seed_teams import NHL_TEAMS

DYNASTY = 1408458224
AS_OF = date(2026, 9, 23)
SCORING = json.dumps({"13": 2.0, "14": 1.0, "29": 0.1, "30": 0.0})
# 7 forward slots, 4 D, 2 G, 1 util, 6 bench, 1 IR -- the real league shape.
SLOTS = {"3": 7, "4": 4, "5": 2, "6": 1, "7": 6, "8": 1}


@pytest.fixture
def league(Session):
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.add(LeagueSettings(league_id=DYNASTY, season=2027, name="Test",
                         team_count=12, scoring_json=SCORING,
                         roster_slots_json="{}"))
    s.commit()
    return s


def _add(s, name, position, *, slot, goals=None, games=None, team="EDM",
         team_id=10, injury=None):
    player = Player(natural_key=f"espn:{abs(hash(name)) % 10**7}",
                    full_name=name, normalized_name=name.lower(),
                    team_tricode=team, primary_position=position,
                    is_goalie=(position == "G"), espn_id=abs(hash(name)) % 10**7)
    s.add(player)
    s.flush()
    s.add(EspnRoster(league_id=DYNASTY, player_id=player.player_id, season=2027,
                     as_of_date=AS_OF, espn_team_id=team_id, lineup_slot=slot,
                     is_free_agent=False, injury_status=injury))
    if games is not None:
        s.add(NhlStat(player_id=player.player_id, season=2026, split="total",
                      source="espn", as_of_date=AS_OF, goals=goals,
                      games_played=games))
    s.flush()
    return player


def _page(s):
    return roster.team_page(s, league_id=DYNASTY, season=2027, team_id=10,
                            stats_season=2026)


def test_players_group_by_position_not_by_lineup_slot(league):
    """A benched centre is still a centre. Slot 7 is the bench, slot 3 a
    starting forward spot -- both belong in Forwards."""
    s = league
    _add(s, "Starter C", "C", slot="3", goals=30, games=80)
    _add(s, "Benched C", "C", slot="7", goals=20, games=80)
    _add(s, "Util Winger", "LW", slot="6", goals=25, games=80)
    s.commit()
    groups = _page(s)["groups"]
    assert {c["name"] for c in groups["forwards"]} == {
        "Starter C", "Benched C", "Util Winger"}
    assert groups["defense"] == [] and groups["ir"] == []


def test_ir_players_are_pulled_out_of_their_position_group(league):
    """An IR forward is unavailable, not a weaker forward. Leaving him among
    the forwards makes the group read as deeper than it is."""
    s = league
    _add(s, "Healthy Winger", "LW", slot="3", goals=30, games=80)
    _add(s, "Hurt Winger", "LW", slot="8", goals=40, games=80,
         injury="INJURY_RESERVE")
    s.commit()
    groups = _page(s)["groups"]
    assert [c["name"] for c in groups["forwards"]] == ["Healthy Winger"]
    assert [c["name"] for c in groups["ir"]] == ["Hurt Winger"]
    assert groups["ir"][0]["on_ir"] is True
    # ...and he keeps his real average; IR is about availability, not value
    assert groups["ir"][0]["fpts_per_game"] == pytest.approx(1.0)


def test_goalies_and_defense_get_their_own_groups(league):
    s = league
    _add(s, "A Goalie", "G", slot="5", games=50)
    _add(s, "A Dman", "D", slot="4", goals=10, games=80)
    s.commit()
    groups = _page(s)["groups"]
    assert [c["name"] for c in groups["goalies"]] == ["A Goalie"]
    assert [c["name"] for c in groups["defense"]] == ["A Dman"]


def test_a_player_with_no_games_sorts_below_one_who_played_and_scored_nothing(league):
    """None must not collapse to zero. The discriminating case is the TIE: a
    player who played 80 games and produced 0.0 still ranks above one who has
    not played at all, so treating None as 0 is visible here and nowhere else
    (any player with a positive average sorts ahead of both regardless).
    """
    s = league
    _add(s, "Played Well", "C", slot="3", goals=40, games=80)
    _add(s, "Never Played", "C", slot="3")                 # inserted BEFORE
    _add(s, "Scored Nothing", "C", slot="3", goals=0, games=80)
    s.commit()
    forwards = _page(s)["groups"]["forwards"]
    assert [c["name"] for c in forwards] == [
        "Played Well", "Scored Nothing", "Never Played"]
    assert forwards[1]["fpts_per_game"] == 0.0
    assert forwards[2]["fpts_per_game"] is None


def test_an_undecodable_position_is_surfaced_not_filed_as_a_forward(league):
    """A position we could not decode is a mapping problem to look at. Filing
    it under forwards hides that AND overstates the forward group."""
    s = league
    _add(s, "Real Winger", "LW", slot="3", goals=20, games=80)
    odd = _add(s, "Mystery Man", "LW", slot="3", goals=20, games=80)
    odd.primary_position = None
    s.commit()
    groups = _page(s)["groups"]
    assert [c["name"] for c in groups["forwards"]] == ["Real Winger"]
    assert [c["name"] for c in groups["unknown"]] == ["Mystery Man"]


def test_position_rank_is_against_the_whole_pool_not_just_this_roster(league):
    """"3rd best centre you own" says nothing. "3rd best centre available"
    is what tells you whether to go get one."""
    s = league
    _add(s, "Mine", "C", slot="3", goals=20, games=80)
    for i in range(5):                      # other teams' centres, same pool
        _add(s, f"Rival {i}", "C", slot="3", goals=30 + i, games=80, team_id=11)
    s.commit()
    mine = _page(s)["groups"]["forwards"][0]
    assert mine["name"] == "Mine"
    assert mine["position_count"] == 6      # every centre with stats
    assert mine["position_rank"] == 6       # worst of them


def test_linemates_come_from_the_latest_deployment(league):
    s = league
    a = _add(s, "Line Center", "C", slot="3", goals=30, games=80, team="EDM")
    b = _add(s, "Line Winger", "LW", slot="3", goals=20, games=80, team="EDM")
    c = _add(s, "Other Line", "RW", slot="3", goals=10, games=80, team="EDM")
    for player, line in ((a, 1), (b, 1), (c, 2)):
        s.add(LineDeployment(player_id=player.player_id, team_tricode="EDM",
                             as_of_date=AS_OF, forward_line=line, pp_unit=1,
                             source="dailyfaceoff"))
    s.commit()
    cards = {c["name"]: c for c in _page(s)["groups"]["forwards"]}
    mates = cards["Line Center"]["linemates"]
    assert [m["name"] for m in mates] == ["Line Winger"]   # not the L2 player
    assert mates[0]["fpts_per_game"] == pytest.approx(0.5)
    assert cards["Line Center"]["pp_unit"] == 1


def test_the_week_column_stays_none_until_there_are_games(league):
    """The label belongs on the page before the data exists; the value must
    not be faked to zero in the meantime."""
    s = league
    _add(s, "Someone", "C", slot="3", goals=30, games=80)
    s.commit()
    card = _page(s)["groups"]["forwards"][0]
    assert card["pts_last_week"] is None
    assert card["projected_this_week"] is None


# --- startable tiers -------------------------------------------------------
# Lineups: 7 F + 4 D + 2 G + 1 util. With 2 teams that is 16 forward slots,
# 8 defence and 4 goalie league-wide.

def _pool(s, position, count, *, top=3.0, step=0.05, team_id=11):
    """A ranked pool of players at one position, best first."""
    for i in range(count):
        _add(s, f"{position}{i}", position, slot="3" if position not in "DG" else
             ("4" if position == "D" else "5"),
             goals=int((top - i * step) * 40), games=80, team_id=team_id)


def _fa_pool(s, position, count, *, top=1.8, step=0.10):
    """Players with stats but NO roster row -- they rank in the pool and can
    make yours replaceable, but they hold no roster spot, so they must not
    move the count that sets replacement level."""
    for i in range(count):
        p = Player(natural_key=f"espn:fa-{position}{i}", full_name=f"FA {position}{i}",
                   normalized_name=f"fa {position}{i}".lower(), team_tricode="EDM",
                   primary_position=position, is_goalie=(position == "G"),
                   espn_id=91000 + abs(hash(position + str(i))) % 8000)
        s.add(p)
        s.flush()
        s.add(NhlStat(player_id=p.player_id, season=2026, split="total",
                      source="espn", as_of_date=AS_OF,
                      goals=int((top - i * step) * 40), games_played=80))
        # As production has them: transform_free_agents writes a real
        # espn_rosters row with is_free_agent=True, so "holds a roster spot"
        # is a FLAG, not the absence of a row. Without this the count could
        # drop that filter and no test would notice.
        s.add(EspnRoster(league_id=DYNASTY, player_id=p.player_id, season=2027,
                         as_of_date=AS_OF, espn_team_id=None,
                         is_free_agent=True))


def test_tiers_are_cut_from_how_many_are_rostered_not_lineup_slots(league):
    """The premise this replaced: that the cut is `slots x teams`, as if a
    player outside tonight's lineup did not score.

    Fantasy hockey has no bench in that sense. Lineups are set per NIGHT and
    NHL teams play on different nights, so the man out tonight starts tomorrow.
    On the owner's own 2026-27 season he lost a player to a full lineup on 10
    of 43 game days -- 20 player-games out of several hundred. Anchoring to
    lineup seats painted a third of every roster in the league "below
    replacement" while their points were counting all along.

    Set up so the two rules DISAGREE: 12 defencemen are rostered while the
    league seats only 8 a night. The cut must follow the 12.
    """
    s = league
    _pool(s, "D", 12, top=3.0, step=0.10)    # rostered: 3.00 down to 1.90
    _fa_pool(s, "D", 8, top=1.80, step=0.10)  # unrostered: 1.80 down to 1.10
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=11, lineup_slot_counts=SLOTS, team_count=2)
    cards = {c["name"]: c for c in page["groups"]["defense"]}
    cut = page["cutoffs"]["D"]

    assert cut["starters"] == 8, "the league does seat 8 a night -- still true"
    assert cut["rostered"] == 12, "but 12 hold a roster spot, and that is the bar"
    assert cut["pool"] == 20, "free agents rank in the pool without holding a spot"

    assert cards["D0"]["tier"] == "good"     # rank 1
    assert cards["D5"]["tier"] == "good"     # rank 6, last of the top half of 12
    assert cards["D6"]["tier"] == "warn"     # rank 7
    assert cards["D11"]["tier"] == "warn"    # rank 12, the last rostered man
    # Under the OLD rule D8 (rank 9) was red. He is a real contributor.
    assert cards["D8"]["tier"] == "warn"


def test_forwards_are_pooled_because_the_lineup_slot_pools_them(league):
    """Slot 3 takes any forward, so a centre competes with wingers for it.
    Ranking a centre only against centres answers a question the lineup never
    asks."""
    s = league
    _pool(s, "C", 6, top=3.0)
    _pool(s, "LW", 6, top=2.9)
    _pool(s, "RW", 6, top=2.8)
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=11, lineup_slot_counts=SLOTS, team_count=2)
    cards = {c["name"]: c for c in page["groups"]["forwards"]}
    assert all(c["start_group"] == "F" for c in cards.values())
    assert cards["C0"]["start_pool"] == 18          # all three positions
    assert cards["C0"]["start_rank"] == 1
    # the best LW is behind several centres, which per-position ranking hides
    assert cards["LW0"]["start_rank"] > 1


def test_replacement_level_is_the_last_rostered_player(league):
    """Replacement is the worst man who still holds a roster spot -- if you
    drop him, that is the calibre you are choosing between."""
    s = league
    _pool(s, "D", 12, top=3.0, step=0.10)
    _fa_pool(s, "D", 8, top=1.80, step=0.10)
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=11, lineup_slot_counts=SLOTS, team_count=2)
    ordered = sorted((c["fpts_per_game"] for c in page["groups"]["defense"]),
                     reverse=True)
    cut = page["cutoffs"]["D"]
    assert cut["replacement"] == pytest.approx(ordered[11], abs=0.01)  # 12th
    assert cut["replacement"] != pytest.approx(ordered[7], abs=0.01)   # not 8th
    assert cut["rostered"] == 12


def test_free_agents_count_against_you(league):
    """A free agent who outscores your defenceman is exactly the alternative
    that makes yours replaceable. Excluding unrostered players would flatter
    every roster."""
    s = league
    mine = _add(s, "Mine", "D", slot="4", goals=40, games=80, team_id=10)
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=10, lineup_slot_counts=SLOTS, team_count=2)
    assert page["groups"]["defense"][0]["tier"] == "good"   # only D in the pool

    # ten better defencemen appear who nobody rosters
    for i in range(10):
        p = Player(natural_key=f"espn:fa{i}", full_name=f"FA {i}",
                   normalized_name=f"fa {i}", team_tricode="EDM",
                   primary_position="D", is_goalie=False, espn_id=9000 + i)
        s.add(p)
        s.flush()
        s.add(NhlStat(player_id=p.player_id, season=2026, split="total",
                      source="espn", as_of_date=AS_OF, goals=80, games_played=80))
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=10, lineup_slot_counts=SLOTS, team_count=2)
    assert page["groups"]["defense"][0]["tier"] == "bad"    # now 11th of 11


def test_a_one_game_callup_cannot_set_the_bar(league):
    """The floor exists because of a real case: in the 2025-26 data the best
    "defenceman" by average was a 1-game callup at 3.30, and a 4-game callup
    sat exactly on the replacement line. They were occupying startable seats
    and pushing real starters below replacement."""
    s = league
    _pool(s, "D", 10, top=2.0, step=0.05)          # ten genuine regulars
    _add(s, "One Gamer", "D", slot="4", goals=4, games=1, team_id=11)
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=11, lineup_slot_counts=SLOTS, team_count=2)
    cards = {c["name"]: c for c in page["groups"]["defense"]}

    spike = cards["One Gamer"]
    assert spike["fpts_per_game"] > cards["D0"]["fpts_per_game"]  # highest average
    assert spike["start_rank"] is None      # unranked: one game ranks nobody
    assert spike["qualified"] is False
    assert page["cutoffs"]["D"]["pool"] == 10        # he is not counted
    assert page["cutoffs"]["D"]["best"] == cards["D0"]["fpts_per_game"]

    # The real regulars keep the seats he was stealing.
    assert cards["D0"]["start_rank"] == 1
    assert cards["D0"]["tier"] == "good"


def test_the_floor_is_reported_so_the_number_can_be_checked(league):
    s = league
    _pool(s, "D", 12)
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=11, lineup_slot_counts=SLOTS, team_count=2)
    assert page["min_games"] == roster.MIN_GAMES_FOR_POOL
    cut = page["cutoffs"]["D"]
    assert cut["min_games"] == roster.MIN_GAMES_FOR_POOL
    # every published cutoff, so a reader can verify the colouring by hand
    assert set(cut) == {"pool", "starters", "rostered", "min_games", "best",
                        "green_at", "replacement", "worst"}
    assert cut["best"] >= cut["green_at"] >= cut["replacement"] >= cut["worst"]


def test_a_player_under_the_floor_is_coloured_but_not_ranked(league):
    """The two jobs the pool used to do at once, now separated.

    Setting the cutoffs needs a trustworthy sample. Being MEASURED against them
    does not -- a rostered prospect's average is a real number, and leaving him
    grey next to eighteen coloured teammates reads as "no data" when we have
    data. So he gets a colour and no rank, and the card says how few games it
    rests on.
    """
    s = league
    _pool(s, "C", 12, top=3.0, step=0.10)        # regulars set the cutoffs
    _add(s, "Hot Callup", "C", slot="3", goals=30, games=6, team_id=10)
    _add(s, "Cold Callup", "C", slot="3", goals=1, games=6, team_id=10)
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=10, lineup_slot_counts=SLOTS, team_count=2)
    cards = {c["name"]: c for c in page["groups"]["forwards"]}
    cut = page["cutoffs"]["F"]

    hot, cold = cards["Hot Callup"], cards["Cold Callup"]
    assert hot["qualified"] is False and cold["qualified"] is False
    assert hot["start_rank"] is None and cold["start_rank"] is None

    # Coloured on the same cutoffs everyone else is measured against.
    assert hot["fpts_per_game"] >= cut["green_at"] and hot["tier"] == "good"
    assert cold["fpts_per_game"] < cut["replacement"] and cold["tier"] == "bad"

    # And neither moved the bar they were judged by.
    assert cut["pool"] == 12


def test_the_green_cutoff_is_the_half_rostered_rank_not_the_last_one(league):
    """Green and replacement are different lines. With 12 defencemen rostered,
    green is the 6th best and replacement the 12th -- collapsing them would
    make "good" mean nothing more than "worth a roster spot"."""
    s = league
    _pool(s, "D", 12, top=3.0, step=0.10)
    _fa_pool(s, "D", 8, top=1.80, step=0.10)
    s.commit()
    page = roster.team_page(s, league_id=DYNASTY, season=2027, stats_season=2026,
                            team_id=11, lineup_slot_counts=SLOTS, team_count=2)
    ordered = sorted((c["fpts_per_game"] for c in page["groups"]["defense"]),
                     reverse=True)
    cut = page["cutoffs"]["D"]
    assert cut["rostered"] == 12
    assert cut["green_at"] == pytest.approx(ordered[5], abs=0.01)     # 6th
    assert cut["replacement"] == pytest.approx(ordered[11], abs=0.01)  # 12th
    assert cut["green_at"] > cut["replacement"]


# ---------------------------------------------------------------- free agents

def _market(s):
    return roster.market_page(s, league_id=DYNASTY, season=2027,
                              stats_season=2026, lineup_slot_counts=SLOTS,
                              team_count=2)


def _free_agent(s, name, position, *, goals, games):
    player = _add(s, name, position, slot="0", goals=goals, games=games,
                  team_id=0)
    entry = s.scalars(select(EspnRoster).filter_by(
        player_id=player.player_id)).one()
    entry.is_free_agent = True
    entry.espn_team_id = None
    return player


def test_the_market_is_only_players_espn_lists_as_available(league):
    s = league
    _add(s, "Rostered Star", "C", slot="3", goals=60, games=80, team_id=4)
    _free_agent(s, "Waiver Guy", "C", goals=20, games=80)
    # stats, but ESPN does not list him at all -- not necessarily available
    p = Player(natural_key="espn:ghost", full_name="Ghost", normalized_name="ghost",
               team_tricode="EDM", primary_position="C", is_goalie=False)
    s.add(p)
    s.flush()
    s.add(NhlStat(player_id=p.player_id, season=2026, split="total",
                  source="espn", as_of_date=AS_OF, goals=90, games_played=80))
    s.commit()
    names = [c["name"] for c in _market(s)["free_agents"]]
    assert names == ["Waiver Guy"]


def test_the_market_sorts_best_average_first_and_drops_the_unplayed(league):
    s = league
    _free_agent(s, "Low", "C", goals=10, games=80)
    _free_agent(s, "High", "D", goals=40, games=80)
    _free_agent(s, "Never Played", "C", goals=None, games=0)
    s.commit()
    cards = _market(s)["free_agents"]
    assert [c["name"] for c in cards] == ["High", "Low"]
    assert all(c["is_free_agent"] for c in cards)


def test_a_one_game_free_agent_is_listed_but_flagged_unqualified(league):
    """Hiding a small sample is the page's choice; the data keeps him."""
    s = league
    _pool(s, "D", 10, top=2.0, step=0.05)
    _free_agent(s, "One Gamer", "D", goals=4, games=1)
    s.commit()
    card = next(c for c in _market(s)["free_agents"] if c["name"] == "One Gamer")
    assert card["qualified"] is False
    assert card["start_rank"] is None


def test_the_stat_line_is_per_game_with_the_points_it_earns(league):
    """Per game, so an 80-game regular is not "better" at everything than a
    40-game player purely for having played more."""
    s = league
    _free_agent(s, "Sniper", "C", goals=20, games=40)
    s.commit()
    card = _market(s)["free_agents"][0]
    line = {r["column"]: r for r in card["stat_line"]}
    assert line["goals"]["per_game"] == pytest.approx(0.5)
    assert line["goals"]["fpts_per_game"] == pytest.approx(1.0)   # 0.5 x 2.0
    assert line["goals"]["total"] == 20
    # ordered by the league's weight, so two players' lines align row for row
    assert [r["column"] for r in card["stat_line"]] == [
        "goals", "assists", "shots_on_goal"]


def test_an_absent_stat_is_none_not_zero(league):
    s = league
    _free_agent(s, "No Assists Recorded", "C", goals=20, games=40)
    s.commit()
    line = {r["column"]: r for r in _market(s)["free_agents"][0]["stat_line"]}
    assert line["assists"]["per_game"] is None      # column NULL, row kept
    assert line["assists"]["fpts_per_game"] is None


def test_ownership_comes_from_the_market_capture(league):
    s = league
    p = _free_agent(s, "Owned A Bit", "C", goals=20, games=40)
    s.add(EspnMarket(league_id=DYNASTY, player_id=p.player_id, season=2027,
                     as_of_date=AS_OF, percent_owned=9.3))
    s.commit()
    assert _market(s)["free_agents"][0]["percent_owned"] == 9.3


def test_the_average_is_not_computed_from_a_rounded_total(league):
    """One game, 0.05 fpts: rounding the total to one decimal first made the
    average 0.0 (or 0.1) instead of 0.05 -- off by the whole value, and the stat
    line no longer summed to it."""
    s = league
    p = _free_agent(s, "Tiny Sample", "C", goals=0, games=1)
    s.scalars(select(NhlStat).filter_by(player_id=p.player_id)).one() \
        .shots_on_goal = 1                     # 1 x 0.1 over 2 games = 0.05
    s.scalars(select(NhlStat).filter_by(player_id=p.player_id)).one() \
        .games_played = 2
    s.commit()
    card = _market(s)["free_agents"][0]
    line_sum = sum(r["fpts_per_game"] or 0 for r in card["stat_line"])
    assert card["fpts_per_game"] == pytest.approx(line_sum, abs=0.005)



def test_position_rank_ignores_players_under_the_games_floor(league):
    """Makar was "D6" by position rank and "D3" by the floored ranking: three
    one-game defencemen sat above him. Both ranks now use the same floor."""
    s = league
    _add(s, "Regular", "D", slot="4", goals=40, games=80)
    for i in range(3):
        _add(s, f"Callup {i}", "D", slot="4", goals=4, games=1, team_id=11)
    _add(s, "Worse Regular", "D", slot="4", goals=20, games=80, team_id=11)
    s.commit()
    page = _page(s)
    cards = {c["name"]: c for g in page["groups"].values() for c in g}
    assert (cards["Regular"]["position_rank"], cards["Regular"]["position_count"]) == (1, 2)
    # and he agrees with the startable ranking of the same pool
    assert cards["Regular"]["start_rank"] == cards["Regular"]["position_rank"]


# ------------------------------------------------ ESPN projection fallback

def _projection(s, player, *, goals, games, season=2027):
    s.add(NhlStat(player_id=player.player_id, season=season, split="projected",
                  source="espn", as_of_date=AS_OF, goals=goals, games_played=games))
    s.flush()


def test_a_player_with_no_stats_season_line_is_shown_on_espns_projection(league):
    """A rookie has no 2025-26 line. He is shown on ESPN's projection for the
    season being played, scored under the league's own vector -- and labelled,
    with games_played left None because he has played none."""
    s = league
    rookie = _add(s, "Rookie", "LW", slot="3")
    _projection(s, rookie, goals=19, games=72)
    s.commit()
    (card,) = _page(s)["groups"]["forwards"]
    assert card["basis"] == "projection"
    assert card["fpts_per_game"] == pytest.approx(round(19 * 2.0 / 72, 2))
    assert card["fpts_total"] == pytest.approx(38.0)
    assert card["games_played"] is None and card["proj_games"] == 72
    assert card["qualified"] is False
    goals = {l["column"]: l for l in card["stat_line"]}["goals"]
    assert goals["per_game"] == pytest.approx(round(19 / 72, 3))


def test_real_games_win_over_the_projection(league):
    s = league
    vet = _add(s, "Vet", "C", slot="3", goals=40, games=80)
    _projection(s, vet, goals=10, games=80)
    s.commit()
    (card,) = _page(s)["groups"]["forwards"]
    assert card["basis"] == "actual"
    assert card["fpts_per_game"] == pytest.approx(1.0)
    assert card["games_played"] == 80 and card["proj_games"] is None


def test_a_projection_takes_no_rank_and_sets_no_bar(league):
    """What ESPN expects is not what anyone did: a projected rookie is
    measured, never measuring -- no position rank, and the real player's rank
    is out of a pool that does not include him."""
    s = league
    rookie = _add(s, "Rookie", "C", slot="3")
    _projection(s, rookie, goals=80, games=80)                 # projected 2.0/g
    _add(s, "Vet", "C", slot="3", goals=40, games=80)          # actual 1.0/g
    s.commit()
    cards = {c["name"]: c for c in _page(s)["groups"]["forwards"]}
    assert cards["Rookie"]["position_rank"] is None
    assert cards["Vet"]["position_rank"] == 1 and cards["Vet"]["position_count"] == 1


def test_last_seasons_projection_is_not_used(league):
    """ESPN keeps last season's projection too; only this season's counts."""
    s = league
    rookie = _add(s, "Rookie", "LW", slot="3")
    _projection(s, rookie, goals=19, games=72, season=2026)
    s.commit()
    (card,) = _page(s)["groups"]["forwards"]
    assert card["basis"] is None and card["fpts_per_game"] is None


# ------------------------------------------------- a season still being played

def _this_season(s, name, position, *, goals, games, slot="3", team_id=10):
    p = _add(s, name, position, slot=slot, team_id=team_id)
    s.add(NhlStat(player_id=p.player_id, season=2027, split="total", source="espn",
                  as_of_date=AS_OF, goals=goals, games_played=games))
    s.flush()
    return p


def _page_now(s):
    return roster.team_page(s, league_id=DYNASTY, season=2027, team_id=10,
                            stats_season=2027)


def test_a_young_season_still_gets_cutoffs_ranks_and_colour(league):
    """Two games in, a fixed 20-game floor would leave nobody ranked or
    coloured. The floor is half the most anyone has played instead."""
    s = league
    _this_season(s, "Hot", "C", goals=4, games=2)
    _this_season(s, "Cold", "C", goals=0, games=2)
    _this_season(s, "One game", "C", goals=1, games=1)
    s.commit()
    page = _page_now(s)
    assert page["min_games"] == 1
    cards = {c["name"]: c for c in page["groups"]["forwards"]}
    assert cards["Hot"]["position_rank"] == 1 and cards["Hot"]["tier"] != "none"
    assert cards["Hot"]["qualified"] is True


def test_viewing_this_season_a_player_without_games_has_no_number(league):
    """ESPN's projection stands in only for a FINISHED season with no line;
    in the season being played, no games yet is simply no number."""
    s = league
    rookie = _add(s, "Rookie", "LW", slot="3")
    _projection(s, rookie, goals=19, games=72)
    s.commit()
    (card,) = _page_now(s)["groups"]["forwards"]
    assert card["fpts_per_game"] is None and card["basis"] is None


def test_the_card_carries_the_sweater_number(league):
    """The card is what every surface renders (team page, market, matchup), so
    the number has to ride on it rather than being looked up per screen. A
    player with no number carries None, which the page skips -- not a 0 it would
    print beside his name."""
    s = league
    numbered = _add(s, "Numbered Guy", "C", slot="3", goals=10, games=50)
    numbered.jersey = "97"
    _add(s, "Unnumbered Guy", "C", slot="3", goals=10, games=50)
    s.commit()

    cards = {c["name"]: c for c in _page(s)["groups"]["forwards"]}
    assert cards["Numbered Guy"]["jersey"] == "97"
    assert cards["Unnumbered Guy"]["jersey"] is None
