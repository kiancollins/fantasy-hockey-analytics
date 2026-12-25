"""Spec Gap 5 / Blocker 2 — roster snapshots, the highest-stakes half of
Task 9: ESPN does not expose historical rosters, so a missed or malformed
capture is a permanent hole. Covers what tests/test_espn_settings.py never
touched: transform_rosters and its interaction with the mapper.
"""

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from ingestion import espn
from store import raw
from store.identity import player_natural_key
from store.mapper import SourceRow, describe_unmapped
from store.models import EspnRoster, Player, Team
from store.seed_teams import NHL_TEAMS

FIX_ROSTER = Path(__file__).parent / "fixtures" / "espn_roster_dynasty.json"
DYNASTY = 1408458224
REDRAFT = 781698385
AS_OF = date(2026, 9, 1)

# Connor McDavid, present in the trimmed real fixture (team 1, first entry).
MCDAVID_ESPN_ID = 3895074


@pytest.fixture
def landed_roster(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    # Real fixture rows now carry a real team_tricode (Task 13 threads
    # proTeamId through), and team_tricode is an FK to teams.tricode — seed
    # the reference table first, exactly as scripts/init_db.py does before
    # any ingestion runs.
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    payload = raw.land(s, source="espn", endpoint="mRoster",
                       params={"league_id": DYNASTY}, body=FIX_ROSTER.read_bytes())
    s.commit()
    return s, payload


def test_roster_rows_are_written(landed_roster):
    session, payload = landed_roster
    needs_review, no_counterpart = [], []
    written = espn.transform_rosters(session, payload, league_id=DYNASTY,
                                     season=2026, as_of=AS_OF,
                                     needs_review=needs_review,
                                     no_counterpart=no_counterpart)
    session.commit()
    assert written > 0
    assert needs_review == []
    assert no_counterpart == []
    assert session.query(EspnRoster).count() == written


def test_roster_transform_flags_goalies_on_the_hub(landed_roster):
    """transform_rosters used to hardcode is_goalie=False for every player it
    resolved, even though position_for() already decodes ESPN's
    defaultPositionId==5 to 'G'. players.is_goalie is a hub-table field that
    §7.6 branches on to score goalies separately, so a player created here
    (rather than by ingestion.nhl, which DOES set the flag correctly) would
    silently carry the wrong flag forever. Connor Hellebuyck
    (defaultPositionId 5) is a real goalie in the committed roster fixture."""
    session, payload = landed_roster
    espn.transform_rosters(session, payload, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    goalie = session.scalars(select(Player).filter_by(espn_id=3020225)).one()
    assert goalie.primary_position == "G"
    assert goalie.is_goalie is True

    # A skater on the same roster must NOT get swept up by a regression that
    # sets is_goalie unconditionally.
    mcdavid = session.scalars(select(Player).filter_by(espn_id=MCDAVID_ESPN_ID)).one()
    assert mcdavid.is_goalie is False


def test_roster_transform_is_idempotent(landed_roster):
    """Unique on (league_id, player_id, season, as_of_date) — re-running must
    update rows in place, never duplicate them (Blocker 2)."""
    session, payload = landed_roster

    first = espn.transform_rosters(session, payload, league_id=DYNASTY,
                                   season=2026, as_of=AS_OF,
                                   needs_review=[], no_counterpart=[])
    session.commit()
    after_first = session.query(EspnRoster).count()
    assert after_first == first
    assert first > 0

    second = espn.transform_rosters(session, payload, league_id=DYNASTY,
                                    season=2026, as_of=AS_OF,
                                    needs_review=[], no_counterpart=[])
    session.commit()
    assert second == first
    assert session.query(EspnRoster).count() == after_first, (
        "re-running the transform against the same snapshot must not "
        "duplicate rows"
    )


def test_unresolvable_player_is_reported_not_skipped(Session, tmp_path, monkeypatch):
    """Task 13 threads team_tricode/position from proTeamId/defaultPositionId
    when the payload carries them -- but this synthetic entry deliberately
    omits both fields (as a malformed/older payload might), so
    tricode_for(None)/position_for(None) both yield None, exactly as before
    Task 13. Two players sharing a normalized name with no team or position
    to disambiguate on are genuinely ambiguous -- resolve() returns
    player_id=None, needs_review=True, method='ambiguous'. That must surface
    via describe_unmapped, never be silently dropped. The companion test
    below proves the fix: the SAME two players resolve cleanly once
    proTeamId/defaultPositionId ARE present in the payload.
    """
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()

    for nhl_id in (8478427, 8480222):
        normalized = "sebastian aho"
        session.add(Player(
            full_name="Sebastian Aho", normalized_name=normalized,
            nhl_id=nhl_id, espn_id=None, team_tricode=None,
            primary_position=None, is_goalie=False,
            natural_key=player_natural_key(nhl_id=nhl_id, espn_id=None,
                normalized_name=normalized, team_tricode=None, position=None),
        ))
    session.commit()

    synthetic = {
        "teams": [{
            "id": 1,
            "roster": {"entries": [{
                "lineupSlotId": 3,
                "playerPoolEntry": {"player": {
                    "id": 999999,  # matches neither seeded player's espn_id
                    "fullName": "Sebastian Aho",
                    "injuryStatus": "ACTIVE",
                }},
            }]},
        }],
    }
    body = json.dumps(synthetic).encode()
    payload = raw.land(session, source="espn", endpoint="mRoster-synthetic",
                       params={"league_id": DYNASTY}, body=body)
    session.commit()

    needs_review, no_counterpart = [], []
    written = espn.transform_rosters(session, payload, league_id=DYNASTY,
                                     season=2026, as_of=AS_OF,
                                     needs_review=needs_review,
                                     no_counterpart=no_counterpart)
    session.commit()

    assert written == 0
    assert len(needs_review) == 1, (
        "an ambiguous match (a real candidate exists but can't be safely "
        "picked) must land in needs_review, not no_counterpart"
    )
    assert no_counterpart == []
    expected_row = SourceRow(source="espn", source_id=999999,
                             full_name="Sebastian Aho", team_tricode=None,
                             position=None, is_goalie=False)
    assert needs_review[0] == describe_unmapped(expected_row)
    assert "Sebastian Aho" in needs_review[0]
    assert session.query(EspnRoster).count() == 0


def test_two_same_name_players_disambiguate_via_team_and_position(
        Session, tmp_path, monkeypatch):
    """The actual Task 13 fix: the SAME two-Sebastian-Aho setup as the test
    above, but this time the incoming ESPN row DOES carry proTeamId (7 ->
    CAR, per store.espn_enums recon) and defaultPositionId (1 -> C). One
    seeded player is CAR/C, the other is NYI/D -- team alone already
    narrows to exactly one candidate, so this must resolve cleanly, not
    land in `needs_review` at all.
    """
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()

    carolina_nhl_id, islanders_nhl_id = 8478427, 8480222
    for nhl_id, tricode, position in (
        (carolina_nhl_id, "CAR", "C"),
        (islanders_nhl_id, "NYI", "D"),
    ):
        normalized = "sebastian aho"
        session.add(Player(
            full_name="Sebastian Aho", normalized_name=normalized,
            nhl_id=nhl_id, espn_id=None, team_tricode=tricode,
            primary_position=position, is_goalie=False,
            natural_key=player_natural_key(nhl_id=nhl_id, espn_id=None,
                normalized_name=normalized, team_tricode=tricode, position=position),
        ))
    session.commit()

    synthetic = {
        "teams": [{
            "id": 1,
            "roster": {"entries": [{
                "lineupSlotId": 3,
                "playerPoolEntry": {"player": {
                    "id": 999999,  # matches neither seeded player's espn_id
                    "fullName": "Sebastian Aho",
                    "proTeamId": 7,          # CAR (store.espn_enums recon)
                    "defaultPositionId": 1,  # C
                    "injuryStatus": "ACTIVE",
                }},
            }]},
        }],
    }
    body = json.dumps(synthetic).encode()
    payload = raw.land(session, source="espn", endpoint="mRoster-synthetic-2",
                       params={"league_id": DYNASTY}, body=body)
    session.commit()

    needs_review, no_counterpart = [], []
    written = espn.transform_rosters(session, payload, league_id=DYNASTY,
                                     season=2026, as_of=AS_OF,
                                     needs_review=needs_review,
                                     no_counterpart=no_counterpart)
    session.commit()

    assert needs_review == [], "team alone must disambiguate the two Sebastian Ahos"
    assert no_counterpart == []
    assert written == 1
    row = session.query(EspnRoster).one()
    carolina_player = session.scalars(
        select(Player).filter_by(nhl_id=carolina_nhl_id)
    ).first()
    assert row.player_id == carolina_player.player_id, (
        "the roster row must land on the CAR Aho, not the NYI one, and not "
        "an unmapped/newly-created third player"
    )
    # The Player row's own espn_id is backfilled by _learn_source_id --
    # proof this matched an EXISTING candidate, not create_missing making a
    # fresh Player for '999999'.
    assert carolina_player.espn_id == 999999


def test_position_vocabularies_interoperate_across_sources(
        Session, tmp_path, monkeypatch):
    """Fix round 1, Finding 1: the disambiguation test above uses CAR/C vs
    NYI/D, where team ALONE already narrows to one candidate -- position is
    never consulted, so it never caught that ingestion.nhl wrote 'L'/'R'/
    'Goalie' while store.espn_enums wrote 'LW'/'RW'/'G' for the SAME real
    positions. This test forces position to be the deciding factor: two
    same-named 'Pat Petersen's on the SAME team (CAR), differing only by
    position -- one a winger with primary_position set exactly as
    ingestion.nhl's real translation would write it, one a center as ESPN
    decodes it. A THIRD, same-named incoming ESPN row (defaultPositionId=2,
    LW) must land on the winger specifically, proving the two vocabularies
    actually agree -- not just that resolution succeeds.
    """
    from ingestion.nhl import _position_for_code

    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()

    winger_nhl_id, center_nhl_id = 111111, 222222
    normalized = "pat petersen"
    winger_position = _position_for_code("L")  # ingestion.nhl's real translation
    winger = Player(
        full_name="Pat Petersen", normalized_name=normalized,
        nhl_id=winger_nhl_id, espn_id=None, team_tricode="CAR",
        primary_position=winger_position, is_goalie=False,
        natural_key=player_natural_key(nhl_id=winger_nhl_id, espn_id=None,
            normalized_name=normalized, team_tricode="CAR", position=winger_position),
    )
    center = Player(
        full_name="Pat Petersen", normalized_name=normalized,
        nhl_id=center_nhl_id, espn_id=None, team_tricode="CAR",
        primary_position="C", is_goalie=False,
        natural_key=player_natural_key(nhl_id=center_nhl_id, espn_id=None,
            normalized_name=normalized, team_tricode="CAR", position="C"),
    )
    session.add_all([winger, center])
    session.commit()

    synthetic = {
        "teams": [{
            "id": 1,
            "roster": {"entries": [{
                "lineupSlotId": 3,
                "playerPoolEntry": {"player": {
                    "id": 333333,  # matches neither seeded player's espn_id
                    "fullName": "Pat Petersen",
                    "proTeamId": 7,          # CAR
                    "defaultPositionId": 2,  # LW
                    "injuryStatus": "ACTIVE",
                }},
            }]},
        }],
    }
    body = json.dumps(synthetic).encode()
    payload = raw.land(session, source="espn", endpoint="mRoster-position-vocab",
                       params={"league_id": DYNASTY}, body=body)
    session.commit()

    needs_review, no_counterpart = [], []
    written = espn.transform_rosters(session, payload, league_id=DYNASTY,
                                     season=2026, as_of=AS_OF,
                                     needs_review=needs_review,
                                     no_counterpart=no_counterpart)
    session.commit()

    assert needs_review == [], (
        "an ESPN LW row must be able to position-disambiguate against a "
        "same-team, same-name NHL-sourced winger -- if this is non-empty, "
        "the position vocabularies have drifted apart again"
    )
    assert no_counterpart == []
    assert written == 1
    row = session.query(EspnRoster).one()
    assert row.player_id == winger.player_id, (
        "must land on the winger (NHL-sourced position), not the center -- "
        "proves the two vocabularies actually interoperate, not merely "
        "that SOME candidate was picked"
    )


def test_same_player_holds_rows_in_both_leagues_same_date(landed_roster):
    """league_id is in EspnRoster's uniqueness key precisely so the same
    player can be rostered differently in the dynasty vs. redraft league on
    the same as_of_date -- prove both rows coexist rather than colliding."""
    session, payload = landed_roster

    espn.transform_rosters(session, payload, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()
    mcdavid = session.query(Player).filter_by(espn_id=MCDAVID_ESPN_ID).one()

    espn.transform_rosters(session, payload, league_id=REDRAFT, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    rows = session.query(EspnRoster).filter_by(
        player_id=mcdavid.player_id, as_of_date=AS_OF).all()
    league_ids = {r.league_id for r in rows}
    assert league_ids == {DYNASTY, REDRAFT}, (
        "the same player must hold one roster row per league on the same day"
    )


def test_acquisition_type_and_eligible_slots_are_written(landed_roster):
    """Both are present in the mRoster payload but used to be discarded
    (spec followup 2): acquisition_type on the roster row, eligible_slots on
    the hub player (raw ESPN lineupSlotId codes)."""
    session, payload = landed_roster
    espn.transform_rosters(session, payload, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()
    mcd = session.scalars(
        select(Player).where(Player.espn_id == MCDAVID_ESPN_ID)).first()
    assert mcd.eligible_slots, "eligible_slots should be a non-empty csv"
    roster = session.scalars(
        select(EspnRoster).filter_by(player_id=mcd.player_id)).first()
    assert roster.acquisition_type, "acquisition_type should be populated"


# ---------------------------------------------------------------------------
# Same-day re-capture: a player dropped between two captures must be released.
#
# transform_rosters() upserts only the players ESPN sends, so before
# _release_dropped() a row written by an earlier run for the SAME as_of_date
# survived a payload that no longer listed the player. Across days this never
# showed (a new as_of_date starts empty, and the engine reads max(as_of_date));
# within one day it did, and the scheduled 10 AM capture plus any manual ingest
# make that the normal case. Observed live on 2026-10-06: Ekman-Larsson dropped
# for Spurgeon in redraft, both captures correct on disk, dashboard showing both
# men on the roster.
# ---------------------------------------------------------------------------

def _land_variant(session, mutate, *, endpoint):
    """Land a second mRoster payload derived from the committed fixture."""
    data = json.loads(FIX_ROSTER.read_text())
    mutate(data)
    payload = raw.land(session, source="espn", endpoint=endpoint,
                       params={"league_id": DYNASTY},
                       body=json.dumps(data).encode())
    session.commit()
    return payload


def _drop_mcdavid(data):
    team = next(t for t in data["teams"] if t["id"] == 1)
    entries = team["roster"]["entries"]
    team["roster"]["entries"] = [
        e for e in entries
        if e["playerPoolEntry"]["player"]["id"] != MCDAVID_ESPN_ID]
    assert len(team["roster"]["entries"]) == len(entries) - 1


def _roster_row(session, espn_id):
    player = session.scalars(select(Player).filter_by(espn_id=espn_id)).one()
    return session.scalars(
        select(EspnRoster).filter_by(league_id=DYNASTY, player_id=player.player_id,
                                     season=2026, as_of_date=AS_OF)).one()


def test_dropped_player_is_released_on_a_same_day_recapture(landed_roster):
    """The bug this guards: add + drop, re-ingest the same day, and the dropped
    player stayed on the fantasy team because nothing cleared his row."""
    session, payload = landed_roster
    espn.transform_rosters(session, payload, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    # Precondition: McDavid is rostered by team 1 in the first capture.
    before = _roster_row(session, MCDAVID_ESPN_ID)
    assert before.espn_team_id == 1
    assert before.is_free_agent is False

    second = _land_variant(session, _drop_mcdavid, endpoint="mRoster-dropped")
    espn.transform_rosters(session, second, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    after = _roster_row(session, MCDAVID_ESPN_ID)
    assert after.espn_team_id is None, (
        "a player the newest payload no longer rosters must not keep his "
        "fantasy team for the rest of the day")
    assert after.is_free_agent is True
    assert after.lineup_slot is None
    assert after.acquisition_type is None
    assert after.fantasy_team_name is None

    # The row is flipped, not deleted: the capture is the thing worth keeping.
    assert session.query(EspnRoster).filter_by(as_of_date=AS_OF).count() == 6


def test_release_leaves_the_still_rostered_players_alone(landed_roster):
    """The reconcile must clear only the players the payload stopped listing —
    a regression that released the whole team would also pass the test above."""
    session, payload = landed_roster
    espn.transform_rosters(session, payload, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    second = _land_variant(session, _drop_mcdavid, endpoint="mRoster-dropped-one")
    espn.transform_rosters(session, second, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    survivors = session.scalars(
        select(EspnRoster).filter_by(league_id=DYNASTY, season=2026,
                                     as_of_date=AS_OF, espn_team_id=1)).all()
    assert len(survivors) == 2, "team 1's other two players must stay rostered"
    assert all(r.is_free_agent is False for r in survivors)
    assert all(r.lineup_slot for r in survivors)


def test_a_team_absent_from_the_payload_keeps_its_roster(landed_roster):
    """ESPN omits teams that have not drafted — which is exactly why
    settings.size, not len(teams), is authoritative for team count. A payload
    that never mentions a team says nothing about it, so the reconcile is
    scoped to the teams actually present; wiping the omitted team's roster
    would destroy a capture that cannot be re-fetched.
    """
    session, payload = landed_roster
    espn.transform_rosters(session, payload, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()
    before = session.scalars(
        select(EspnRoster).filter_by(league_id=DYNASTY, season=2026,
                                     as_of_date=AS_OF, espn_team_id=2)).all()
    assert len(before) == 3

    second = _land_variant(
        session,
        lambda data: data["teams"].remove(
            next(t for t in data["teams"] if t["id"] == 2)),
        endpoint="mRoster-team2-missing")
    espn.transform_rosters(session, second, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    after = session.scalars(
        select(EspnRoster).filter_by(league_id=DYNASTY, season=2026,
                                     as_of_date=AS_OF, espn_team_id=2)).all()
    assert len(after) == 3, (
        "a team ESPN omitted must keep the roster an earlier capture recorded")
    assert all(r.is_free_agent is False for r in after)


def test_release_does_not_reach_into_another_day_or_league(landed_roster):
    """as_of_date and league_id are both in the reconcile's scope. A drop today
    must not rewrite yesterday's capture — that history is the product."""
    session, payload = landed_roster
    yesterday = date(2026, 8, 31)
    for as_of in (yesterday, AS_OF):
        espn.transform_rosters(session, payload, league_id=DYNASTY, season=2026,
                               as_of=as_of, needs_review=[], no_counterpart=[])
    espn.transform_rosters(session, payload, league_id=REDRAFT, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    second = _land_variant(session, _drop_mcdavid, endpoint="mRoster-scope")
    espn.transform_rosters(session, second, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    mcdavid = session.scalars(
        select(Player).filter_by(espn_id=MCDAVID_ESPN_ID)).one()
    untouched = session.scalars(select(EspnRoster).where(
        EspnRoster.player_id == mcdavid.player_id,
        EspnRoster.espn_team_id.is_not(None))).all()
    assert {(r.league_id, r.as_of_date) for r in untouched} == {
        (DYNASTY, yesterday), (REDRAFT, AS_OF)}


def test_release_sees_rows_added_earlier_in_an_uncommitted_session(landed_roster):
    """Two passes over two payloads with NO commit between them — the shape
    CLAUDE.md prescribes for catching a missing flush, and the shape a real
    ingest has: SessionLocal is autoflush=False, so the row the first pass
    added is still pending when the reconcile's SELECT runs. Without an
    explicit flush the query cannot see it, and the dropped player keeps his
    fantasy team exactly as he did before the fix.
    """
    session, payload = landed_roster
    # Land BOTH payloads up front: _land_variant() commits, and a commit
    # between the two passes would flush the pending rows for us and make the
    # test unable to fail (store.raw.land itself never commits -- "Caller
    # still commits" -- so a real replay of two same-day payloads in one
    # transaction has exactly this shape).
    second = _land_variant(session, _drop_mcdavid, endpoint="mRoster-pending")

    espn.transform_rosters(session, payload, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    # Deliberately no commit here.
    espn.transform_rosters(session, second, league_id=DYNASTY, season=2026,
                           as_of=AS_OF, needs_review=[], no_counterpart=[])
    session.commit()

    after = _roster_row(session, MCDAVID_ESPN_ID)
    assert after.espn_team_id is None, (
        "the reconcile must see roster rows added earlier in the same "
        "uncommitted session (autoflush=False)")
    assert after.is_free_agent is True
