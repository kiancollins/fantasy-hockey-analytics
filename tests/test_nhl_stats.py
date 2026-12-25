"""Skater stats need THREE reports joined; goalies need gamesStarted (§7.6)."""

import json
from datetime import date
from pathlib import Path

import pytest

from ingestion import nhl
from store import raw
from store.models import GoalieStat, NhlStat, Player, Team
from store.seed_teams import NHL_TEAMS

FIX = Path(__file__).parent / "fixtures"
AS_OF = date(2026, 9, 1)


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    # Real fixtures carry real team tricodes; players.team_tricode is an FK to
    # teams.tricode, so the teams reference table must exist first — exactly
    # as scripts/init_db.py does it in production (seed_teams() before any
    # ingestion runs). The brief's test omitted this and FK-violates on the
    # first created player; not a fixture field-name issue, a missing-seed one.
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    out = {}
    for name in ("skater_summary", "skater_realtime", "skater_timeonice",
                 "goalie_summary"):
        out[name] = raw.land(s, source="nhl", endpoint=name.replace("_", "/"),
                             params={}, body=(FIX / f"nhl_{name}.json").read_bytes())
    s.commit()
    return s, out


def test_skater_transform_joins_all_three_reports(landed):
    session, p = landed
    needs_review, no_counterpart = [], []
    written = nhl.transform_skater_stats(
        session, p["skater_summary"], p["skater_realtime"], p["skater_timeonice"],
        season=2026, as_of=AS_OF, needs_review=needs_review,
        no_counterpart=no_counterpart)
    session.commit()
    assert written > 0
    assert needs_review == []
    assert no_counterpart == []
    rows = session.query(NhlStat).all()
    assert len(rows) == written
    # summary fields
    assert any(r.goals is not None and r.assists is not None for r in rows)
    # realtime fields — the ~1/3 of value that summary does NOT carry
    assert any(r.hits is not None for r in rows), "hits come from realtime"
    assert any(r.blocks is not None for r in rows), "blocks come from realtime"
    # timeonice fields
    assert any(r.shifts is not None for r in rows), "shifts come from timeonice"
    assert any(r.toi_seconds is not None for r in rows)


def test_skater_rows_are_capture_aware(landed):
    session, p = landed
    nhl.transform_skater_stats(session, p["skater_summary"], p["skater_realtime"],
                               p["skater_timeonice"], season=2026, as_of=AS_OF,
                               needs_review=[], no_counterpart=[])
    session.commit()
    for row in session.query(NhlStat).all():
        assert row.as_of_date == AS_OF
        assert row.split == "total"
        assert row.source == "nhl"


def test_toi_is_stored_in_seconds(landed):
    """Spec §5.1 — TOI base unit is seconds, formatted only for display."""
    session, p = landed
    nhl.transform_skater_stats(session, p["skater_summary"], p["skater_realtime"],
                               p["skater_timeonice"], season=2026, as_of=AS_OF,
                               needs_review=[], no_counterpart=[])
    session.commit()
    src = {int(r["playerId"]): r
           for r in json.loads((FIX / "nhl_skater_timeonice.json").read_text())["data"]}
    row = session.query(NhlStat).join(Player).filter(Player.nhl_id.in_(src)).first()
    player = session.get(Player, row.player_id)
    assert row.toi_seconds == int(src[player.nhl_id]["timeOnIce"])


def test_skater_toi_seconds_zero_is_preserved_not_coerced_to_none(
        Session, tmp_path, monkeypatch):
    """A skater who dressed but logged a genuine 0 seconds of ice time (a
    healthy scratch counted as a game, or a call-up who took the opening
    shift and was immediately injured) must keep toi_seconds == 0.
    `int(x) if x else None` treats 0 as falsy and silently turns a real zero
    into a missing value -- indistinguishable from a player who never
    suited up at all. `is not None` is the only check that tells the two
    apart, and nothing in the committed fixtures exercises a literal 0."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()

    summary = {"data": [{"playerId": 9999002, "skaterFullName": "Zero Toi Skater",
                         "teamAbbrevs": "EDM", "positionCode": "C",
                         "gamesPlayed": 1, "goals": 0, "assists": 0, "points": 0,
                         "plusMinus": 0, "penaltyMinutes": 0, "shots": 0}]}
    realtime = {"data": [{"playerId": 9999002, "hits": 0, "blockedShots": 0}]}
    timeonice = {"data": [{"playerId": 9999002, "shifts": 0, "timeOnIce": 0,
                           "timeOnIcePerGame": 0.0}]}
    payloads = {
        name: raw.land(s, source="nhl", endpoint=f"skater/{name}-zero-toi",
                       params={}, body=json.dumps(body).encode())
        for name, body in (("summary", summary), ("realtime", realtime),
                           ("timeonice", timeonice))
    }
    s.commit()

    nhl.transform_skater_stats(s, payloads["summary"], payloads["realtime"],
                               payloads["timeonice"], season=2026, as_of=AS_OF,
                               needs_review=[], no_counterpart=[])
    s.commit()

    player = s.query(Player).filter_by(nhl_id=9999002).one()
    row = s.query(NhlStat).filter_by(player_id=player.player_id).one()
    assert row.toi_seconds == 0, "a genuine 0 TOI must not be coerced to None"


def test_goalie_toi_seconds_zero_is_preserved_not_coerced_to_none(
        Session, tmp_path, monkeypatch):
    """Same fix, goalie site: a relief appearance ending before the goalie
    ever touched the ice (pulled immediately, or the game ended in the
    seconds after entry) can legitimately log timeOnIce == 0."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()

    summary = {"data": [{"playerId": 9999003, "goalieFullName": "Zero Toi Goalie",
                         "teamAbbrevs": "EDM", "gamesPlayed": 1, "gamesStarted": 0,
                         "wins": 0, "losses": 0, "otLosses": 0, "shutouts": 0,
                         "saves": 0, "shotsAgainst": 0, "goalsAgainst": 0,
                         "savePct": 0.0, "goalsAgainstAverage": 0.0, "timeOnIce": 0}]}
    payload = raw.land(s, source="nhl", endpoint="goalie/summary-zero-toi",
                       params={}, body=json.dumps(summary).encode())
    s.commit()

    nhl.transform_goalie_stats(s, payload, season=2026, as_of=AS_OF,
                               needs_review=[], no_counterpart=[])
    s.commit()

    player = s.query(Player).filter_by(nhl_id=9999003).one()
    row = s.query(GoalieStat).filter_by(player_id=player.player_id).one()
    assert row.toi_seconds == 0, "a genuine 0 TOI must not be coerced to None"


def test_skater_transform_is_idempotent(landed):
    session, p = landed
    args = (p["skater_summary"], p["skater_realtime"], p["skater_timeonice"])
    a = nhl.transform_skater_stats(session, *args, season=2026, as_of=AS_OF,
                                   needs_review=[], no_counterpart=[])
    session.commit()
    b = nhl.transform_skater_stats(session, *args, season=2026, as_of=AS_OF,
                                   needs_review=[], no_counterpart=[])
    session.commit()
    assert a == b
    assert session.query(NhlStat).count() == a


def test_goalie_transform_captures_games_started(landed):
    """GS != GP. The goalie thesis runs on starts, so it cannot be derived away."""
    session, p = landed
    written = nhl.transform_goalie_stats(session, p["goalie_summary"], season=2026,
                                         as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()
    rows = session.query(GoalieStat).all()
    assert written > 0
    assert all(r.games_started is not None for r in rows)
    src = {int(r["playerId"]): r
           for r in json.loads((FIX / "nhl_goalie_summary.json").read_text())["data"]}
    for row in rows:
        player = session.get(Player, row.player_id)
        assert row.games_started == src[player.nhl_id]["gamesStarted"]


def test_goalie_rows_carry_the_scoring_stats(landed):
    session, p = landed
    nhl.transform_goalie_stats(session, p["goalie_summary"], season=2026,
                               as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()
    row = session.query(GoalieStat).first()
    for field in ("wins", "ot_losses", "shutouts", "saves", "goals_against"):
        assert getattr(row, field) is not None, field


def test_goalies_are_flagged_on_the_player_hub(landed):
    session, p = landed
    nhl.transform_goalie_stats(session, p["goalie_summary"], season=2026,
                               as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()
    goalie_ids = {r.player_id for r in session.query(GoalieStat).all()}
    for pid in goalie_ids:
        assert session.get(Player, pid).is_goalie is True


# ---------------------------------------------------------------------------
# Fix round 1, Finding 1 — traded players get MULTIPLE rows per playerId from
# the NHL API (one season aggregate with comma-joined teamAbbrevs, plus one
# row per team stint). A naive {playerId: row} dict comprehension keeps
# whichever row is LAST in the payload, which for Corey Perry (8470621) in
# our own captured nhl_skater_summary.json is the 7-game post-trade TBL
# stint, silently discarding the 72-game LAK+TBL season aggregate.
# ---------------------------------------------------------------------------

def test_skater_transform_prefers_season_aggregate_over_partial_stint(landed):
    """Corey Perry (8470621): aggregate row is 'LAK,TBL' 72 GP / 37 pts; the
    partial post-trade stint is 'TBL' 7 GP / 0 pts. The aggregate must win —
    storing the stint would silently under-report his whole season."""
    session, p = landed
    nhl.transform_skater_stats(session, p["skater_summary"], p["skater_realtime"],
                               p["skater_timeonice"], season=2026, as_of=AS_OF,
                               needs_review=[], no_counterpart=[])
    session.commit()

    player = session.query(Player).filter_by(nhl_id=8470621).one()
    row = session.query(NhlStat).filter_by(player_id=player.player_id).one()

    assert row.games_played == 72
    assert row.points == 37
    # _team() must still resolve to the CURRENT club off the aggregate row's
    # comma-joined teamAbbrevs, not get confused by reading the wrong row.
    assert player.team_tricode == "TBL"


def test_goalie_transform_prefers_season_aggregate_over_partial_stint(landed):
    """Tristan Jarry (8477465) has the same duplicate-row shape as skaters:
    aggregate row 'PIT,EDM' 33 GP / 29 GS, plus a lone 'EDM' 1 GP / 1 GS row.
    The aggregate must win — GS is the direct input to the projected-starts
    model (§7.6), so under-counting it here would be silent and load-bearing.

    NOT discriminating on its own: in the committed fixture, Jarry's
    aggregate row happens to sit AFTER his stint row, so a naive last-wins
    `{playerId: row}` dict comprehension would coincidentally pick the right
    row here too. See
    test_goalie_dedup_prefers_aggregate_regardless_of_row_order below for the
    order-reversed case that actually proves the resolution logic, not
    fixture luck."""
    session, p = landed
    nhl.transform_goalie_stats(session, p["goalie_summary"], season=2026,
                               as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    player = session.query(Player).filter_by(nhl_id=8477465).one()
    row = session.query(GoalieStat).filter_by(player_id=player.player_id).one()

    assert row.games_played == 33
    assert row.games_started == 29
    assert player.team_tricode == "EDM"


def test_goalie_dedup_prefers_aggregate_regardless_of_row_order(
        Session, tmp_path, monkeypatch):
    """Purpose-built fixture with the aggregate row listed FIRST and the
    partial stint SECOND -- the reverse of the committed
    nhl_goalie_summary.json fixture. A naive last-wins `{playerId: row}`
    dict comprehension would pick the LAST row seen for a playerId; with
    this ordering that is the partial stint (1 GP / 1 GS), so that
    regression fails this test (games_played would come back 1, not 33).
    The real `_is_season_aggregate`-based resolution in `_rows_by_player`
    compares the two candidate rows directly rather than trusting position,
    so it keeps picking the aggregate no matter which row the API lists
    first."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()

    synthetic = {"data": [
        {  # season aggregate, listed FIRST
            "playerId": 9999001, "goalieFullName": "Synthetic Goalie",
            "teamAbbrevs": "PIT,EDM", "gamesPlayed": 33, "gamesStarted": 29,
            "wins": 15, "losses": 12, "otLosses": 2, "shutouts": 1,
            "saves": 900, "shotsAgainst": 970, "goalsAgainst": 70,
            "savePct": 0.928, "goalsAgainstAverage": 2.35, "timeOnIce": 118800,
        },
        {  # partial post-trade stint, listed SECOND
            "playerId": 9999001, "goalieFullName": "Synthetic Goalie",
            "teamAbbrevs": "EDM", "gamesPlayed": 1, "gamesStarted": 1,
            "wins": 1, "losses": 0, "otLosses": 0, "shutouts": 0,
            "saves": 30, "shotsAgainst": 31, "goalsAgainst": 1,
            "savePct": 0.968, "goalsAgainstAverage": 1.0, "timeOnIce": 3600,
        },
    ]}
    payload = raw.land(s, source="nhl", endpoint="goalie/summary-synthetic",
                       params={}, body=json.dumps(synthetic).encode())
    s.commit()

    written = nhl.transform_goalie_stats(s, payload, season=2026, as_of=AS_OF,
                                         needs_review=[], no_counterpart=[])
    s.commit()
    assert written == 1

    player = s.query(Player).filter_by(nhl_id=9999001).one()
    row = s.query(GoalieStat).filter_by(player_id=player.player_id).one()
    assert row.games_played == 33
    assert row.games_started == 29
    assert player.team_tricode == "EDM"


# ---------------------------------------------------------------------------
# Fix round 1, Finding 2 — fetch_report is the only code path that pages, and
# nothing exercised it: every other test hands transform_* a pre-landed
# single-page fixture directly. Cover both termination edge cases with a
# mocked fetch_json — never hit the live API from a test.
# ---------------------------------------------------------------------------

def _mock_pages(pages):
    """A fetch_json stand-in that returns `pages` in order, then empty pages
    forever (so a runaway loop fails on an assertion, not a real HTTP call)."""
    calls = []

    def fake_fetch_json(url, *, params=None, **kwargs):
        calls.append(dict(params or {}))
        idx = len(calls) - 1
        return pages[idx] if idx < len(pages) else {"data": []}

    return fake_fetch_json, calls


def test_fetch_report_pages_until_start_exceeds_total(Session, tmp_path, monkeypatch):
    """total spans more than one PAGE_SIZE: paging must continue across pages
    and stop once start >= total, landing every row collected along the way."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()

    size = nhl.PAGE_SIZE
    total = 2 * size + 30
    page1 = {"total": total, "data": [{"playerId": i} for i in range(size)]}
    page2 = {"total": total, "data": [{"playerId": i} for i in range(size, 2 * size)]}
    page3 = {"total": total, "data": [{"playerId": i} for i in range(2 * size, total)]}
    fake, calls = _mock_pages([page1, page2, page3])
    monkeypatch.setattr(nhl, "fetch_json", fake)

    payload = nhl.fetch_report(session, "summary", 2026)
    session.commit()

    assert [c["start"] for c in calls] == [0, size, 2 * size]
    assert len(calls) == 3  # stopped as soon as start (3*size) >= total
    data = raw.load_json(payload)["data"]
    assert len(data) == total


def test_fetch_report_stops_on_empty_page(Session, tmp_path, monkeypatch):
    """An empty page must stop paging even though `total` still claims more
    remain — otherwise a stale/wrong total would spin the loop forever."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()

    size = nhl.PAGE_SIZE
    page1 = {"total": 10_000, "data": [{"playerId": i} for i in range(size)]}
    page2 = {"total": 10_000, "data": []}
    fake, calls = _mock_pages([page1, page2])
    monkeypatch.setattr(nhl, "fetch_json", fake)

    payload = nhl.fetch_report(session, "summary", 2026)
    session.commit()

    assert len(calls) == 2  # one full page, then the empty page that stops it
    data = raw.load_json(payload)["data"]
    assert len(data) == size


def test_fetch_report_handles_missing_total(Session, tmp_path, monkeypatch):
    """A page that omits `total` entirely must NOT be treated as "no more
    data" just because that key is absent -- a full-size page still means
    "there could be another page" regardless of whether the API said so via
    `total`. Regression test for the truncation bug: the old code fell back
    to `total = len(collected)`, which made `start >= total` true after the
    very first page no matter how much data actually remained, silently
    truncating the whole report to one page while still reporting success.
    A short/empty page (below PAGE_SIZE) is what actually signals the end."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()

    size = nhl.PAGE_SIZE
    # Full page (size rows), still no 'total' key -- must NOT stop paging here.
    page1 = {"data": [{"playerId": i} for i in range(size)]}
    # Short page: the actual "no more data" signal, also with no 'total' key.
    page2 = {"data": [{"playerId": i} for i in range(size, size + 7)]}
    fake, calls = _mock_pages([page1, page2])
    monkeypatch.setattr(nhl, "fetch_json", fake)

    payload = nhl.fetch_report(session, "summary", 2026)
    session.commit()

    assert [c["start"] for c in calls] == [0, size]
    assert len(calls) == 2  # the old code stopped after 1, dropping page2
    data = raw.load_json(payload)["data"]
    assert len(data) == size + 7


# ---------------------------------------------------------------------------
# Fix round 1, Finding 4 — regression test for a real live-data bug: without
# gameTypeId=2, the NHL API silently ADDS playoff totals on top of the
# regular season for any player whose team made the playoffs (verified live
# 2026-09-02 via Task 12's reconciliation gate: McDavid came back
# gamesPlayed=88 / goals=49 combined instead of the regular-season 82 GP /
# 48 G that ESPN's fantasy actuals track). That silently corrupted every
# NhlStat/GoalieStat season total for a playoff-team player — exactly the
# "quietly poisons every projection downstream" failure mode this whole
# project is themed around — and was verified only by a one-time live run
# until now.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("player_type", ["skater", "goalie"])
def test_fetch_report_restricts_to_the_regular_season(
        Session, tmp_path, monkeypatch, player_type):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()

    page1 = {"total": 1, "data": [{"playerId": 1}]}
    fake, calls = _mock_pages([page1])
    monkeypatch.setattr(nhl, "fetch_json", fake)

    nhl.fetch_report(session, "summary", 2026, player_type=player_type)
    session.commit()

    assert len(calls) == 1
    cayenne = calls[0]["cayenneExp"]
    assert "gameTypeId=2" in cayenne, (
        f"fetch_report's cayenneExp {cayenne!r} does not restrict to the "
        f"regular season (gameTypeId=2) — without it the NHL API silently "
        f"combines regular-season and playoff totals for any player whose "
        f"team made the playoffs."
    )
    assert "seasonId=20252026" in cayenne
