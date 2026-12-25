"""The Phase 1 gate (§9): ESPN totals must agree with NHL API totals.

If ESPN renumbers a stat, this fails LOUDLY instead of quietly poisoning every
projection downstream. Marked `live` because it hits both APIs — run it with
`-m live`; the default suite skips it.
"""

import pytest

from ingestion.espn import ESPN_BASE, espn_headers, market_filter
from ingestion.http import fetch_json
from league_settings import LAST_COMPLETE_SEASON, LEAGUES
from store.stat_dictionary import canonical_column

pytestmark = pytest.mark.live

# Players chosen to span the failure modes: a peripherals monster, an elite
# scorer, a defenseman, and a goalie whose GP != GS.
KNOWN_SKATERS = ["Tom Wilson", "Connor McDavid", "Cale Makar"]
KNOWN_GOALIES = ["Mackenzie Blackwood"]


_PAGE_SIZE = 100  # verified live 2026-09-02: the API caps each page at 100
                  # regardless of the requested `limit` (same cap ingestion.nhl
                  # already pages around) -- a single limit=1200 fetch silently
                  # truncates to the first 100 rows instead of erroring, so
                  # this must page until exhausted or it just misses players.


def _nhl_rows(report: str, player_type: str = "skater") -> dict:
    season_id = int(f"{LAST_COMPLETE_SEASON - 1}{LAST_COMPLETE_SEASON}")
    url = f"https://api.nhle.com/stats/rest/en/{player_type}/{report}"
    key = "skaterFullName" if player_type == "skater" else "goalieFullName"
    collected, start = [], 0
    while True:
        # gameTypeId=2 restricts to the regular season. Verified live
        # 2026-09-02: without it, the NHL API silently ADDS playoff totals on
        # top for any player whose team made the playoffs (e.g. McDavid came
        # back gamesPlayed=88 / goals=49 instead of the regular-season 82
        # GP / 48 G), while ESPN's fantasy actuals (statSourceId 0,
        # splitTypeId 0) are regular-season only -- comparing the two without
        # this filter is comparing different scopes, not catching a real
        # ESPN renumbering. See the matching fix + comment in
        # ingestion.nhl.fetch_report, which had the same omission.
        data, _ = fetch_json(url, params={
            "limit": _PAGE_SIZE, "start": start,
            "cayenneExp": f"seasonId={season_id} and gameTypeId=2"})
        rows = data.get("data", [])
        collected.extend(rows)
        total = data.get("total", len(collected))
        start += _PAGE_SIZE
        if start >= total or not rows:
            break
    return {r[key]: r for r in collected}


def _espn_players() -> dict:
    league = LEAGUES["dynasty"]
    url = ESPN_BASE.format(season=LAST_COMPLETE_SEASON,
                           league_id=league.league_id)
    # ESPN's kona_player_info view 400s on a bare `limit` filter ("Filter:
    # Limit request must be accompanied by a sort") -- verified live
    # 2026-09-02. market_filter() is the same, already-working filter
    # ingestion.espn.fetch_market() uses in production, so reuse it here
    # rather than hand-rolling a filter that trips the same 400.
    data, _ = fetch_json(
        url, params={"view": "kona_player_info"},
        headers=espn_headers(market_filter(2000)))
    return {e["player"]["fullName"]: e["player"] for e in data["players"]}


def _espn_total(player: dict, stat_id: str):
    """Season actuals: statSourceId 0, the highest-scope split
    (statSplitTypeId 0) for the season as a whole (scoringPeriodId 0) — not
    a single scoring period's actuals, which carry the same statSourceId 0
    and would silently pick the wrong entry without this filter (mirrors
    ingestion.espn._projected_points, which has the matching statSourceId 1
    case and the same fix)."""
    for stat in player.get("stats") or []:
        if (stat.get("statSourceId") == 0
                and stat.get("statSplitTypeId") == 0
                and stat.get("scoringPeriodId") == 0
                and stat.get("stats")):
            value = stat["stats"].get(stat_id)
            if value is not None:
                return value
    return None


def assert_stat_matches(player: dict, nhl_row: dict, *, stat_id: str,
                        nhl_field: str, label: str) -> None:
    """The one comparison this whole gate exists to make. Pulled out to a
    plain function (no live fixtures, no pytest collection magic) so it can
    be exercised offline against synthetic data — see
    tests/test_reconciliation_gate.py.

    Fix round 1, Finding 1: a missing ESPN value used to `pytest.skip()`.
    That is exactly backwards — "ESPN has no value for this statId anymore"
    is what a renumbered/removed stat ID LOOKS LIKE, so skipping on it turns
    the single event this gate exists to detect into a silent pass. All
    eight stat ids this gate checks (goals/assists/shots/GP for skaters;
    wins/shutouts/saves/GP for goalies) are basic season counting stats that
    ESPN tracks for every skater/goalie who has played at all, so there is
    no legitimate case for a KNOWN_SKATERS/KNOWN_GOALIES entry to come back
    with a genuinely absent value — a `None` here means something is wrong
    with the mapping, not with the player's data, so it fails instead of
    skipping. (No allowlist: there is nothing in this specific, deliberately
    narrow stat set to justify exempting.)
    """
    espn_value = _espn_total(player, stat_id)
    if espn_value is None:
        pytest.fail(
            f"{label} statId {stat_id}: ESPN returned NO value at all "
            f"(NHL says {nhl_row[nhl_field]}). A basic counting stat for a "
            f"real, active player should never be absent — this is what a "
            f"renumbered/removed ESPN stat id looks like. Treating this as "
            f"a skip would silently pass the exact failure this gate exists "
            f"to catch."
        )
    assert int(espn_value) == int(nhl_row[nhl_field]), (
        f"{label} statId {stat_id}: ESPN {espn_value} != NHL "
        f"{nhl_row[nhl_field]} — ESPN may have renumbered this stat")


# Module-scoped so each report is fetched ONCE for the whole file, not once
# per parametrized case — these pull ~1200 rows from the NHL API apiece.
@pytest.fixture(scope="module")
def nhl_skaters():
    return _nhl_rows("summary")


@pytest.fixture(scope="module")
def nhl_goalies():
    return _nhl_rows("summary", "goalie")


@pytest.fixture(scope="module")
def espn_players():
    return _espn_players()


@pytest.mark.parametrize("name", KNOWN_SKATERS)
def test_espn_skater_totals_match_nhl(name, nhl_skaters, espn_players):
    nhl, espn = nhl_skaters, espn_players
    assert name in nhl, f"{name} missing from the NHL API"
    assert name in espn, f"{name} missing from ESPN"

    for stat_id, nhl_field in (("13", "goals"), ("14", "assists"),
                               ("29", "shots"), ("30", "gamesPlayed")):
        assert canonical_column(stat_id, "skater"), f"statId {stat_id} unmapped"
        assert_stat_matches(espn[name], nhl[name], stat_id=stat_id,
                            nhl_field=nhl_field, label=name)


@pytest.mark.parametrize("name", KNOWN_GOALIES)
def test_espn_goalie_totals_match_nhl(name, nhl_goalies, espn_players):
    nhl, espn = nhl_goalies, espn_players
    assert name in nhl and name in espn

    for stat_id, nhl_field in (("1", "wins"), ("7", "shutouts"),
                               ("6", "saves"), ("30", "gamesPlayed"),
                               # statId 0 is games STARTED, corrected 2026-09-18
                               # from a named "GS" key that is not in the payload.
                               ("0", "gamesStarted")):
        assert_stat_matches(espn[name], nhl[name], stat_id=stat_id,
                            nhl_field=nhl_field, label=name)


@pytest.mark.parametrize("name", KNOWN_GOALIES)
def test_goalie_games_started_differs_from_games_played(name, nhl_goalies):
    """Guards the §7.6 thesis: GS is a distinct stat, not a GP synonym."""
    nhl = nhl_goalies[name]
    assert nhl["gamesStarted"] <= nhl["gamesPlayed"]
    assert canonical_column("0", "goalie") == "games_started"
    assert canonical_column("30", "goalie") == "games_played"
    # The two ids must not collapse to one column, or the check above is vacuous
    # and ESPN's GS silently becomes a second copy of GP.
    assert canonical_column("0", "goalie") != canonical_column("30", "goalie")


@pytest.mark.live
def test_the_gate_is_reconciling_a_season_that_actually_has_data(
        nhl_skaters, nhl_goalies, espn_players):
    """Guard against the gate going vacuous when SEASON rolls over.

    Every comparison in this file is `ESPN == NHL`. Between the leagues going
    live and opening night, a season has no games in it, and zero-equals-zero
    passes every assertion above while proving nothing -- the gate would report
    green on a season nobody has played. SEASON moved to 2027 on 2026-09-23
    precisely into that window, which is why this file pins
    LAST_COMPLETE_SEASON instead.

    So: assert the pinned players have real production before trusting any
    agreement between the two sources.
    """
    assert nhl_skaters, "NHL skater report came back empty"
    assert nhl_goalies, "NHL goalie report came back empty"
    assert espn_players, "ESPN player payload came back empty"

    for name in KNOWN_SKATERS:
        row = nhl_skaters[name]
        assert row["gamesPlayed"] >= 40, (
            f"{name} has {row['gamesPlayed']} GP in season "
            f"{LAST_COMPLETE_SEASON} — this gate is pointed at a season that "
            f"was not played, so every comparison in this file is vacuous")
        assert row["goals"] > 0 and row["shots"] > 0

    for name in KNOWN_GOALIES:
        row = nhl_goalies[name]
        assert row["gamesPlayed"] >= 20 and row["saves"] > 0

    # And the ESPN side must carry real values too, or the equality holds only
    # because both sides are empty.
    for name in KNOWN_SKATERS:
        assert int(_espn_total(espn_players[name], "13") or 0) > 0, (
            f"{name} has no ESPN goals for {LAST_COMPLETE_SEASON}")
