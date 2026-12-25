"""engine/draft.py — the board a real draft is run from.

Every assertion here is written so that breaking the implementation reddens it.
The two bugs this module has already had were both silent: replacement level
computed over players nobody could draft, and a team count taken from however
many rosters happened to come back. Neither raised; both just produced a
plausible-looking board with the wrong order.
"""

from engine import draft

# The league's real shape: 7 forward slots, 4 D, 2 G, 1 util, 6 bench, 1 IR.
SLOTS = {"3": 7, "4": 4, "5": 2, "6": 1, "7": 6, "8": 1}


def _player(espn_id, name, position_id, *, proj=None, last=None, adp=None,
            status="FREEAGENT", gp=82, team=6):
    stats = []
    if proj is not None:
        stats.append({"statSourceId": 1, "statSplitTypeId": 0, "seasonId": 2027,
                      "appliedTotal": proj, "stats": {}})
    if last is not None:
        stats.append({"statSourceId": 0, "statSplitTypeId": 0, "seasonId": 2026,
                      "appliedTotal": last, "stats": {"30": gp}})
    player = {"id": espn_id, "fullName": name, "defaultPositionId": position_id,
              "proTeamId": team, "stats": stats}
    if adp is not None:
        player["ownership"] = {"averageDraftPosition": adp}
    return {"id": espn_id, "status": status, "onTeamId": 0, "player": player}


def _board(entries, *, team_count=2):
    return draft.build_board({"players": entries}, lineup_slot_counts=SLOTS,
                             team_count=team_count, season=2027)


def _by_name(board):
    return {p.name: p for p in board}


def test_value_blends_projection_and_last_season_at_the_stated_weights():
    board = _board([_player(1, "Blend", 1, proj=200, last=100)])
    # 0.65*200 + 0.35*100 = 165. Asserting the arithmetic, not re-deriving it
    # from the constants, so changing the weights without meaning to fails here.
    assert board[0].value == 165.0


def test_value_falls_back_to_whichever_number_exists():
    board = _by_name(_board([
        _player(1, "ProjOnly", 1, proj=120),
        _player(2, "LastOnly", 1, last=90),
    ]))
    assert board["ProjOnly"].value == 120.0
    assert board["LastOnly"].value == 90.0


def test_a_player_with_neither_number_is_not_ranked():
    """No projection and no history is not a zero-value player -- he is a
    player we know nothing about, and putting him on the board at 0.0 would
    rank him above everyone with genuinely negative value."""
    board = _board([_player(1, "Unknown", 1), _player(2, "Known", 1, proj=50)])
    assert [p.name for p in board] == ["Known"]


def test_adp_sentinel_is_treated_as_no_opinion_not_as_a_late_pick():
    """758 of 1686 real players sit on exactly 230.0, ESPN's undrafted default.
    Reading that as "drafted 230th" would make every undrafted scrub look like
    the biggest bargain on the board."""
    board = _by_name(_board([
        _player(1, "Real", 1, proj=100, adp=12.5),
        _player(2, "Sentinel", 1, proj=100, adp=230.0),
        _player(3, "JustUnder", 1, proj=100, adp=228.9),
    ]))
    assert board["Real"].adp == 12.5
    assert board["Sentinel"].adp is None
    assert board["Sentinel"].edge is None      # no opinion != agrees with us
    assert board["JustUnder"].adp == 228.9


def test_edge_is_positive_when_the_room_drafts_him_later_than_we_rank_him():
    board = _by_name(_board([
        _player(1, "Stud", 1, proj=200, adp=1.0),
        _player(2, "Sleeper", 1, proj=190, adp=90.0),
        _player(3, "Hyped", 1, proj=50, adp=2.0),
    ]))
    # We rank Sleeper 2nd; the room takes him 3rd -> available cheaper.
    assert board["Sleeper"].value_rank == 2
    assert board["Sleeper"].market_rank == 3
    assert board["Sleeper"].edge == 1
    # Hyped is the mirror: the room pays up, we do not.
    assert board["Hyped"].edge < 0


def test_replacement_ignores_players_who_cannot_be_drafted():
    """The keeper-league bug. With 2 teams the league starts ~4.25 D, so
    replacement is roughly the 8th-9th best AVAILABLE D. Kept players must not
    occupy those slots -- if they do, every available player's VOR collapses.
    """
    entries = [_player(100 + i, f"KeptD{i}", 4, proj=300 - i, status="ONTEAM")
               for i in range(10)]
    entries += [_player(200 + i, f"FreeD{i}", 4, proj=100 - i) for i in range(10)]
    board = _by_name(_board(entries))

    best_free = board["FreeD0"]
    # Were the ten 300-point keepers counted, replacement would sit far above
    # 100 and the best available D would have deeply negative VOR.
    assert best_free.vor > 0, "kept players are setting replacement level"
    assert best_free.value == 100.0


def test_team_count_moves_replacement_level():
    """More teams start more players, so the last startable player is worse and
    every VOR rises. A board built with the wrong team count is wrong
    everywhere at once, which is exactly how the 9-vs-12 bug hid."""
    entries = [_player(i, f"D{i}", 4, proj=200 - i) for i in range(40)]
    small = _by_name(_board(entries, team_count=2))["D0"].vor
    large = _by_name(_board(entries, team_count=6))["D0"].vor
    assert large > small


def test_identical_production_at_different_positions_is_not_worth_the_same():
    """The whole point of VOR. Two players with the same raw total must not
    come out equal, because the pool behind them is not the same.

    Note which way this league cuts: it starts 2 G per team but ~2.6 C-equivalents
    (7 forward slots split three ways, plus a share of util), so with IDENTICAL
    pools the forward pool is drawn deeper and the top forward gains more. Real
    goalie scarcity comes from the shape of the pool, not the slot count -- see
    the next test.
    """
    entries = [_player(i, f"G{i}", 5, proj=100 - i) for i in range(30)]
    entries += [_player(100 + i, f"F{i}", 1, proj=100 - i) for i in range(30)]
    board = _by_name(_board(entries, team_count=3))
    assert board["G0"].value == board["F0"].value   # identical raw production
    assert board["G0"].vor != board["F0"].vor       # but not identical worth
    assert board["F0"].vor > board["G0"].vor        # this league starts more F


def test_a_position_that_falls_off_a_cliff_makes_its_best_player_worth_more():
    """This is what the live board is actually reporting when goalies top it:
    a handful of startable goalies and then nothing. Same top-end production in
    both pools -- only the depth behind them differs.
    """
    # Steep: one good goalie, then a cliff.
    steep = [_player(1, "TopG", 5, proj=100)]
    steep += [_player(10 + i, f"ScrubG{i}", 5, proj=40) for i in range(30)]
    # Flat: the same top forward, with a deep pool right behind him.
    steep += [_player(100, "TopF", 1, proj=100)]
    steep += [_player(200 + i, f"DepthF{i}", 1, proj=98 - i * 0.1) for i in range(30)]

    board = _by_name(_board(steep, team_count=3))
    assert board["TopG"].value == board["TopF"].value
    assert board["TopG"].vor > board["TopF"].vor


def test_kept_players_stay_on_the_board_marked_unavailable():
    """Knowing who is off the board is part of reading it -- dropping them
    would make a keeper league's board silently disagree with ESPN's."""
    board = _by_name(_board([
        _player(1, "Mine", 1, proj=100, status="ONTEAM"),
        _player(2, "Free", 1, proj=90),
    ]))
    assert board["Mine"].available is False
    assert board["Free"].available is True


def test_util_slot_never_creates_goalie_demand():
    """Slot 6 admits every skater and no goalie (verified across 1686 players).
    If util leaked into the goalie count, goalie replacement would be measured
    against more starters than the league actually ices."""
    starters = draft._starters_per_position(SLOTS)
    assert starters["G"] == 2.0
    assert sum(starters.values()) == 7 + 4 + 2 + 1   # F + D + G + util, no bench


def test_bench_and_ir_slots_do_not_count_as_starters():
    lean = draft._starters_per_position({"5": 2, "7": 6, "8": 1})
    assert lean["G"] == 2.0
    assert sum(lean.values()) == 2.0                 # the 7 bench/IR add nothing
