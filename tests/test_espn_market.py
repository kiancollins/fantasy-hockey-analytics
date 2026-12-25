"""Spec Gap 3 — the market side of §7.5's delta."""

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from ingestion import espn
from store import raw
from store.models import EspnMarket, Player, Team
from store.seed_teams import NHL_TEAMS

FIX = Path(__file__).parent / "fixtures" / "espn_market_dynasty.json"
DYNASTY = 1408458224
REDRAFT = 781698385
AS_OF = date(2026, 9, 1)

# Two players picked by hand from the fixture (see task-10-report.md fix-round-1
# note): McDavid has a projection entry whose appliedTotal differs from his
# season-actuals entry, so a statSourceId 1-vs-0 mixup is provably different.
# Wedgewood has no statSourceId==1 entry at all, so _projected_points must fall
# through to None rather than raising.
MCDAVID_ESPN_ID = 3895074
WEDGEWOOD_ESPN_ID = 5622
# The fixture was captured in the 2025-26 league year; its projection blocks
# are all seasonId 2026. Projection tests must say so -- the default SEASON has
# moved on, and a projection is only ever read for the season asked about.
FIXTURE_SEASON = 2026


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    # Real fixture rows now carry a real team_tricode (Task 13 threads
    # proTeamId through), and team_tricode is an FK to teams.tricode — seed
    # the reference table first, exactly as scripts/init_db.py does before
    # any ingestion runs.
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    payload = raw.land(s, source="espn", endpoint="dynasty/kona_player_info",
                       params={}, body=FIX.read_bytes(), snapshot=True)
    s.commit()
    return s, payload


def test_market_rows_are_written(landed):
    session, payload = landed
    written = espn.transform_market(session, payload, league_id=DYNASTY,
                                    as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()
    assert written > 0
    assert session.query(EspnMarket).count() == written


def test_market_transform_flags_goalies_on_the_hub(landed):
    """transform_market used to hardcode is_goalie=False for every player it
    resolved, even though position_for() already decodes ESPN's
    defaultPositionId==5 to 'G'. players.is_goalie is a hub-table field that
    §7.6 branches on to score goalies separately. Scott Wedgewood
    (defaultPositionId 5) is a real goalie in the committed market fixture."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[])
    session.commit()

    goalie = session.query(Player).filter_by(espn_id=WEDGEWOOD_ESPN_ID).one()
    assert goalie.primary_position == "G"
    assert goalie.is_goalie is True

    skater = session.query(Player).filter_by(espn_id=MCDAVID_ESPN_ID).one()
    assert skater.is_goalie is False


def test_ownership_and_adp_are_captured(landed):
    """These are the fields espn_api does NOT expose.

    Tightened to `all(...)` (not `any(...)`) — the fixture has ownership data
    for 60/60 players, so a partial-population regression (e.g. 1 of 60 rows
    populated) must fail this, not slip through on a single non-None row.
    """
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[])
    session.commit()
    rows = session.query(EspnMarket).all()
    assert rows
    assert all(r.percent_owned is not None for r in rows)
    assert all(r.percent_started is not None for r in rows)
    assert all(r.adp is not None for r in rows)


def test_values_match_the_source_payload(landed):
    session, payload = landed
    written = espn.transform_market(session, payload, league_id=DYNASTY,
                                    as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()
    source = {
        int(e["player"]["id"]): e["player"]["ownership"]
        for e in json.loads(FIX.read_text(encoding="utf-8"))["players"]
        if e.get("player", {}).get("ownership")
    }
    checked = 0
    for row in session.query(EspnMarket).all():
        espn_id = session.get(Player, row.player_id).espn_id
        if espn_id in source:
            assert row.percent_owned == pytest.approx(source[espn_id]["percentOwned"])
            checked += 1
    # Tightened from `checked > 0`: every written row's espn_id is expected to
    # be present in the same fixture it was built from, so a partial match
    # (some rows silently skipped) must fail this too.
    assert checked == written


def test_espn_projected_points_matches_the_projection_not_actuals(landed):
    """`espn_projected_points` is the field this task exists to capture: ESPN's
    OWN forward-looking projection (statSourceId==1), not season actuals-to-date
    (statSourceId==0). A regression that swapped the two would silently feed
    the delta model actuals instead of a projection, and would pass any test
    that only checked `is not None` — actuals are non-None too.

    The fixture also carries a SECOND statSourceId==1 entry for McDavid — a
    synthetic single-scoring-period projection (scoringPeriodId 12), added
    ahead of the real season-total entry (scoringPeriodId 0) in stats-array
    order specifically so a naive "first statSourceId==1 entry wins" reading
    of _projected_points would pick the WRONG one. ESPN starts returning this
    kind of per-period projection once the season is underway; the offseason
    fixture originally had only one statSourceId==1 row, so the split/period
    filter this test pins was never actually exercised. Both this test's own
    "expected" computation and `_projected_points` itself must filter on
    statSplitTypeId==0 AND scoringPeriodId==0 to land on the season total."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[],
                          season=FIXTURE_SEASON)
    session.commit()

    source_players = {
        int(e["player"]["id"]): e["player"]
        for e in json.loads(FIX.read_text(encoding="utf-8"))["players"]
    }
    mcdavid = source_players[MCDAVID_ESPN_ID]
    # Sanity: the synthetic per-period row really is there, really is FIRST,
    # and really does differ in value — otherwise this test would not be
    # capable of distinguishing the fixed code from the pre-fix code.
    source_side_ids = [s["statSourceId"] for s in mcdavid["stats"]]
    assert source_side_ids.count(1) == 2, "expected the synthetic decoy row"
    assert source_side_ids.index(1) == len(mcdavid["stats"]) - 2, (
        "the per-period decoy must come BEFORE the season-total row for "
        "this test to catch a naive 'first match wins' regression"
    )
    projection = next(
        s["appliedTotal"] for s in mcdavid["stats"]
        if s["statSourceId"] == 1 and s["statSplitTypeId"] == 0
        and s["scoringPeriodId"] == 0
    )
    decoy = next(
        s["appliedTotal"] for s in mcdavid["stats"]
        if s["statSourceId"] == 1 and s["scoringPeriodId"] != 0
    )
    actual = next(
        s["appliedTotal"] for s in mcdavid["stats"]
        if s["statSourceId"] == 0 and s["statSplitTypeId"] == 0
        and s["scoringPeriodId"] == 0
    )
    # Sanity: this player only proves the distinction if all three values differ.
    assert len({projection, decoy, actual}) == 3

    row = (
        session.query(EspnMarket)
        .join(Player, EspnMarket.player_id == Player.player_id)
        .filter(Player.espn_id == MCDAVID_ESPN_ID)
        .one()
    )
    assert row.espn_projected_points == pytest.approx(projection)
    assert row.espn_projected_points != pytest.approx(actual)
    assert row.espn_projected_points != pytest.approx(decoy)


def test_projected_points_is_none_when_no_projection_entry_exists(landed):
    """Not every player has a statSourceId==1 entry in the fixture — the
    fallthrough in `_projected_points` must yield None cleanly, not raise."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[],
                          season=FIXTURE_SEASON)
    session.commit()

    source_players = {
        int(e["player"]["id"]): e["player"]
        for e in json.loads(FIX.read_text(encoding="utf-8"))["players"]
    }
    wedgewood = source_players[WEDGEWOOD_ESPN_ID]
    assert not any(s["statSourceId"] == 1 for s in wedgewood["stats"])

    row = (
        session.query(EspnMarket)
        .join(Player, EspnMarket.player_id == Player.player_id)
        .filter(Player.espn_id == WEDGEWOOD_ESPN_ID)
        .one()
    )
    assert row.espn_projected_points is None


def test_the_same_player_can_hold_two_league_prices(landed):
    """Blocker 1 — most players are rostered in both leagues."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[])
    espn.transform_market(session, payload, league_id=REDRAFT, as_of=AS_OF,
                          needs_review=[], no_counterpart=[])
    session.commit()
    per_league = {DYNASTY: 0, REDRAFT: 0}
    for row in session.query(EspnMarket).all():
        per_league[row.league_id] += 1
    assert per_league[DYNASTY] == per_league[REDRAFT] > 0


def test_transform_is_idempotent(landed):
    session, payload = landed
    a = espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                              needs_review=[], no_counterpart=[])
    session.commit()
    b = espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                              needs_review=[], no_counterpart=[])
    session.commit()
    assert a == b
    assert session.query(EspnMarket).count() == a


def test_market_disambiguates_same_name_players_via_team_and_position(
        Session, tmp_path, monkeypatch):
    """Task 13's fix applies to transform_market too, not just
    transform_rosters. Two Player rows named 'Sebastian Aho' on different
    teams/positions, an incoming market row carrying proTeamId=7 (CAR) and
    defaultPositionId=1 (C) -- must resolve to the CAR/C player, not land in
    `needs_review` as ambiguous.
    """
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    from sqlalchemy import select

    from store.identity import player_natural_key

    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()

    carolina_nhl_id, islanders_nhl_id = 8478427, 8480222
    for nhl_id, tricode, position in (
        (carolina_nhl_id, "CAR", "C"),
        (islanders_nhl_id, "NYI", "D"),
    ):
        normalized = "sebastian aho"
        s.add(Player(
            full_name="Sebastian Aho", normalized_name=normalized,
            nhl_id=nhl_id, espn_id=None, team_tricode=tricode,
            primary_position=position, is_goalie=False,
            natural_key=player_natural_key(nhl_id=nhl_id, espn_id=None,
                normalized_name=normalized, team_tricode=tricode, position=position),
        ))
    s.commit()

    synthetic = {
        "players": [{
            "player": {
                "id": 999999,
                "fullName": "Sebastian Aho",
                "proTeamId": 7,          # CAR
                "defaultPositionId": 1,  # C
                "ownership": {"percentOwned": 42.0},
            },
        }],
    }
    payload = raw.land(s, source="espn", endpoint="dynasty/kona_player_info-synthetic",
                       params={}, body=json.dumps(synthetic).encode(), snapshot=True)
    s.commit()

    needs_review, no_counterpart = [], []
    written = espn.transform_market(s, payload, league_id=DYNASTY, as_of=AS_OF,
                                    needs_review=needs_review,
                                    no_counterpart=no_counterpart)
    s.commit()

    assert needs_review == [], "team alone must disambiguate the two Sebastian Ahos"
    assert no_counterpart == []
    assert written == 1
    row = s.query(EspnMarket).one()
    carolina_player = s.scalars(select(Player).filter_by(nhl_id=carolina_nhl_id)).first()
    assert row.player_id == carolina_player.player_id
    assert carolina_player.espn_id == 999999


def test_a_later_capture_adds_history_rather_than_overwriting(landed):
    """Ownership % is snapshot-only — yesterday's value is unrecoverable."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY,
                          as_of=date(2026, 9, 1), needs_review=[], no_counterpart=[])
    session.commit()
    first = session.query(EspnMarket).count()
    espn.transform_market(session, payload, league_id=DYNASTY,
                          as_of=date(2026, 9, 2), needs_review=[], no_counterpart=[])
    session.commit()
    assert session.query(EspnMarket).count() == first * 2


def _mcdavid(session):
    return (session.query(EspnMarket)
            .join(Player, EspnMarket.player_id == Player.player_id)
            .filter(Player.espn_id == MCDAVID_ESPN_ID).one())


def test_projected_games_comes_from_the_same_projection_block(landed):
    """statId 30 of the season-total projection. The per-period decoy row
    carries no stat 30, and the actuals row says 82 -- neither may leak in."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[],
                          season=FIXTURE_SEASON)
    session.commit()
    row = _mcdavid(session)
    assert row.espn_projected_games == 77          # actuals say 82
    assert row.espn_projected_points / row.espn_projected_games ==         pytest.approx(232.45 / 77)


def test_a_projection_for_another_season_is_not_used(landed):
    """ESPN keeps last season's projection in the same array as this one's.
    Asked for 2027, a player whose only projection is 2026 has NO projection --
    not last year's number passed off as this year's."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[], season=2027)
    session.commit()
    row = _mcdavid(session)
    assert row.espn_projected_points is None
    assert row.espn_projected_games is None


def test_two_records_for_one_player_in_one_transaction_do_not_collide(landed):
    """Two ESPN records can resolve to ONE player -- a duplicate ESPN record
    folded by a `same` verdict (Legault, 2026-10-02) -- so the same market row
    is written twice before anything commits. The session does not autoflush:
    without the transform's own flush the second pass misses the first's row,
    and on 2026-10-04 that UNIQUE failure took the whole espn source down.
    Two passes over one payload in one transaction reproduce it exactly."""
    session, payload = landed
    for _ in range(2):
        written = espn.transform_market(session, payload, league_id=DYNASTY,
                                        as_of=AS_OF, needs_review=[], no_counterpart=[],
                                        season=FIXTURE_SEASON)
    session.commit()
    assert session.query(EspnMarket).count() == written


# ---------------------------------------------------------------------------
# Sweater numbers. kona_player_info is the ONLY ESPN payload that carries
# `jersey` -- the mRoster player object has no such key -- so the hub write
# rides on the market pass. Measured on the 2026-10-06 capture, 1700 players
# per league: present on 1624, always a string of digits; absent on 76
# (prospects and retirees); and twelve of the 1624 carry the literal "0",
# all unsigned juniors. The NHL permits neither 0 nor 00 on a sweater, so "0"
# is ESPN's placeholder for unassigned, not a measurement.
# ---------------------------------------------------------------------------

def test_jersey_lands_on_the_hub(landed):
    """The number is a fact about the player, so it belongs on the hub rather
    than on a per-league, per-day market row."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[])
    session.commit()

    mcdavid = session.scalars(
        select(Player).filter_by(espn_id=MCDAVID_ESPN_ID)).one()
    assert mcdavid.jersey == "97"

    # A single-digit number must survive as given, not be zero-padded or cast.
    makar = session.scalars(select(Player).filter_by(espn_id=4233563)).one()
    assert makar.jersey == "8"
    assert isinstance(makar.jersey, str)


@pytest.mark.parametrize("raw_value, expected", [
    ("97", "97"),
    ("8", "8"),
    ("00", None),    # not a legal NHL sweater; ESPN's placeholder shape
    ("0", None),     # twelve unsigned juniors carried exactly this
    ("", None),
    ("  ", None),
    (None, None),
    (" 46 ", "46"),  # defensive: stripped, not rejected
])
def test_jersey_reads_a_number_and_rejects_espns_placeholder(raw_value, expected):
    """Absent is not zero (CLAUDE.md). Storing ESPN's "0" would render a real
    #0 on the card and sort that player ahead of #1."""
    player = {} if raw_value is None else {"jersey": raw_value}
    assert espn._jersey(player) == expected


def test_a_player_with_no_number_is_null_not_zero(landed, tmp_path):
    """The twelve unsigned juniors, and the 76 players ESPN sends no jersey key
    for at all, must come out as NULL -- a number the page can skip, not a 0 it
    would print."""
    session, _ = landed
    synthetic = {"players": [
        {"id": 1, "status": "FREEAGENT", "onTeamId": 0,
         "player": {"id": 7000001, "fullName": "Zero Jersey", "proTeamId": 6,
                    "defaultPositionId": 1, "jersey": "0", "ownership": {}}},
        {"id": 2, "status": "FREEAGENT", "onTeamId": 0,
         "player": {"id": 7000002, "fullName": "Absent Jersey", "proTeamId": 6,
                    "defaultPositionId": 1, "ownership": {}}},
        {"id": 3, "status": "FREEAGENT", "onTeamId": 0,
         "player": {"id": 7000003, "fullName": "Real Jersey", "proTeamId": 6,
                    "defaultPositionId": 1, "jersey": "46", "ownership": {}}},
    ]}
    payload = raw.land(session, source="espn",
                       endpoint="dynasty/kona_player_info-jersey",
                       params={}, body=json.dumps(synthetic).encode())
    session.commit()
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[])
    session.commit()

    by_espn_id = {
        espn_id: session.scalars(select(Player).filter_by(espn_id=espn_id)).one()
        for espn_id in (7000001, 7000002, 7000003)}
    assert by_espn_id[7000001].jersey is None, "ESPN's \"0\" is not a number"
    assert by_espn_id[7000002].jersey is None, "no jersey key is not a number"
    assert by_espn_id[7000003].jersey == "46", (
        "the real number in the same payload must still land -- a regression "
        "that nulled everything would otherwise pass the two asserts above")


def test_a_payload_without_the_field_does_not_erase_a_known_number(landed, tmp_path):
    """ESPN omitting `jersey` means "ESPN did not say", not "he has no number".
    A capture that drops the field must leave what an earlier one established.
    """
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[])
    session.commit()
    assert session.scalars(
        select(Player).filter_by(espn_id=MCDAVID_ESPN_ID)).one().jersey == "97"

    stripped = json.loads(FIX.read_text())
    for entry in stripped["players"]:
        (entry.get("player") or {}).pop("jersey", None)
    later = raw.land(session, source="espn",
                     endpoint="dynasty/kona_player_info-nojersey",
                     params={}, body=json.dumps(stripped).encode())
    session.commit()
    espn.transform_market(session, later, league_id=DYNASTY, as_of=AS_OF,
                          needs_review=[], no_counterpart=[])
    session.commit()

    assert session.scalars(
        select(Player).filter_by(espn_id=MCDAVID_ESPN_ID)).one().jersey == "97"
