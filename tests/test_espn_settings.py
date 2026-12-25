"""Spec Gap 5 — settings persisted per (league, season), scoring included."""

import json
from pathlib import Path

import pytest

from ingestion import espn
from store import raw
from store.models import LeagueSettings

FIX = Path(__file__).parent / "fixtures" / "espn_settings_dynasty.json"
DYNASTY = 1408458224


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    payload = raw.land(s, source="espn", endpoint="mSettings",
                       params={"league_id": DYNASTY}, body=FIX.read_bytes())
    s.commit()
    return s, payload


def test_settings_row_is_written(landed):
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    assert row.league_id == DYNASTY
    assert row.season == 2026
    assert row.team_count > 0


def test_scoring_vector_is_persisted_as_stat_id_to_points(landed):
    """§7.3 reads scoring from here rather than hardcoding it."""
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    scoring = json.loads(row.scoring_json)
    assert scoring, "scoring vector must not be empty"
    assert scoring["13"] == 2.0, "goals are worth 2.0"
    assert scoring["14"] == 1.0, "assists are worth 1.0"
    assert scoring["32"] == 0.25, "blocks are worth 0.25"
    assert scoring["4"] == -1.5, "goals against are worth -1.5"


def test_waivers_are_priority_not_faab(landed):
    """Resolved 2026-08-18 — no bid-sizing logic to build."""
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    assert row.uses_acquisition_budget is False


def test_keeper_count_is_captured(landed):
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    assert row.keeper_count == 8


def test_transform_is_idempotent(landed):
    session, payload = landed
    espn.transform_league_settings(session, payload, league_id=DYNASTY, season=2026)
    session.commit()
    espn.transform_league_settings(session, payload, league_id=DYNASTY, season=2026)
    session.commit()
    assert session.query(LeagueSettings).count() == 1


def test_team_count_is_read_not_assumed(landed):
    """Dynasty is 9 in 2026 and 10 in 2027 — this must come from the payload.

    NOTE: the mSettings view (captured 2026-09-01) carries no "teams" array at
    all -- team_count must come from settings.size for this view. The brief's
    original expected-value expression hard-subscripted ["teams"], which
    KeyErrors against the real payload; .get() is used here to match what
    transform_league_settings actually reads.
    """
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    data = json.loads(FIX.read_text(encoding="utf-8"))
    expected = len(data.get("teams") or []) or data["settings"]["size"]
    assert row.team_count == expected


def test_team_count_follows_payload_not_static_default(Session, tmp_path, monkeypatch):
    """Fix round 1, Finding 2: the test above is tautological against the
    dynasty fixture -- settings.size == 9 == the real 2026 count, so a
    hardcoded `team_count = 9` would pass it identically. This test uses a
    synthetic payload where the teams array (10, next season's dynasty size)
    diverges from settings.size (9, left as a decoy) and asserts the stored
    value follows the teams array -- the only way to prove the code reads the
    payload rather than a static default.
    """
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    synthetic = {
        "settings": {
            "size": 9,  # decoy: matches today's true count, must NOT be used
            "name": "Synthetic League",
            "scoringSettings": {"scoringItems": [{"statId": 13, "points": 2.0}]},
        },
        "teams": [{"id": i} for i in range(1, 11)],  # 10 teams, next season's count
    }
    body = json.dumps(synthetic).encode()
    payload = raw.land(session, source="espn", endpoint="mSettings-synthetic",
                       params={"league_id": DYNASTY}, body=body)
    session.commit()

    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2027)
    session.commit()
    assert row.team_count == 10, (
        "team_count must follow the payload's teams array; a hardcoded "
        "default matching today's count would silently pass every other "
        "assertion in this file"
    )


def test_scoring_vector_missing_scoring_settings_raises(Session, tmp_path, monkeypatch):
    """Fix round 1, Finding 3: a structural ESPN rename of scoringSettings
    must fail loudly at ingest time, not persist an empty scoring_json that
    makes every downstream projection silently zero."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    synthetic = {"settings": {"size": 9, "name": "No Scoring League"}}
    body = json.dumps(synthetic).encode()
    payload = raw.land(session, source="espn", endpoint="mSettings-no-scoring",
                       params={"league_id": DYNASTY}, body=body)
    session.commit()

    with pytest.raises(espn.ScoringVectorMissing):
        espn.transform_league_settings(session, payload,
                                       league_id=DYNASTY, season=2026)


def test_scoring_vector_missing_scoring_items_raises(Session, tmp_path, monkeypatch):
    """Same guard, but scoringSettings survives while scoringItems is renamed
    or dropped underneath it -- the more likely real-world ESPN drift."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    synthetic = {"settings": {"size": 9, "name": "Renamed Items League",
                              "scoringSettings": {"scoringRules": []}}}
    body = json.dumps(synthetic).encode()
    payload = raw.land(session, source="espn", endpoint="mSettings-renamed-items",
                       params={"league_id": DYNASTY}, body=body)
    session.commit()

    with pytest.raises(espn.ScoringVectorMissing):
        espn.transform_league_settings(session, payload,
                                       league_id=DYNASTY, season=2026)
