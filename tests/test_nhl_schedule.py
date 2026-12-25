"""Spec Gap 4 — the schedule table, parsed from a real captured payload."""

import json
from datetime import date
from pathlib import Path

import pytest

from ingestion import nhl
from store import raw
from store.models import NhlSchedule, Team
from store.seed_teams import NHL_TEAMS

FIXTURE = Path(__file__).parent / "fixtures" / "nhl_schedule_week.json"


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    payload = raw.land(s, source="nhl", endpoint="schedule",
                       params={"date": "2026-03-10"},
                       body=FIXTURE.read_bytes())
    s.commit()
    return s, payload


def test_transform_writes_games(landed):
    session, payload = landed
    written = nhl.transform_schedule(session, payload)
    session.commit()
    assert written > 0
    assert session.query(NhlSchedule).count() == written


def test_game_date_comes_from_gameDate_not_from_utc(landed):
    """Correction 11 — a 10pm ET puck drop is already tomorrow in UTC.

    Recon (Step 2) found the live payload carries no per-game 'gameDate'
    field; the NHL's own date grouping lives at the day-container level
    (gameWeek[].date). That is still the NHL's own hockey-day bucket, not
    something derived from startTimeUTC, so the design intent still holds —
    only the field path differs from what the plan assumed.
    """
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    data = json.loads(FIXTURE.read_text(encoding="utf-8"))
    expected = {
        int(g["id"]): day["date"]
        for day in data["gameWeek"]
        for g in day["games"]
    }
    for row in session.query(NhlSchedule).all():
        assert row.game_date.isoformat() == expected[row.game_id]


def test_tricodes_are_three_letters(landed):
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    for row in session.query(NhlSchedule).all():
        assert len(row.home_tricode) == 3
        assert len(row.away_tricode) == 3
        assert row.home_tricode != row.away_tricode


def test_transform_is_idempotent(landed):
    """Re-running a transform must update in place, never duplicate."""
    session, payload = landed
    first = nhl.transform_schedule(session, payload)
    session.commit()
    second = nhl.transform_schedule(session, payload)
    session.commit()
    assert first == second
    assert session.query(NhlSchedule).count() == first


def test_state_change_updates_the_existing_row(landed):
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    row = session.query(NhlSchedule).first()
    game_id, before = row.game_id, row.state
    row.state = "MANUALLY-WRONG"
    session.commit()
    nhl.transform_schedule(session, payload)
    session.commit()
    assert session.get(NhlSchedule, game_id).state == before


def test_who_plays_on_a_given_date(landed):
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    first_day = json.loads(FIXTURE.read_text(encoding="utf-8"))["gameWeek"][0]["date"]
    target = date.fromisoformat(first_day)
    playing = session.query(NhlSchedule).filter_by(game_date=target).all()
    assert len(playing) == len(json.loads(FIXTURE.read_text(encoding="utf-8"))["gameWeek"][0]["games"])


def test_season_stored_as_end_year_not_nhl_season_id(landed):
    """The NHL season id (20252026) must be reduced to the END year (2026)
    every other table uses — otherwise a schedule<->stats join on `season`
    returns ZERO rows, silently (this guards spec followup 1.2)."""
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    seasons = {r.season for r in session.query(NhlSchedule).all()}
    assert 20252026 not in seasons, "raw NHL season id leaked into the column"
    assert 2026 in seasons


def test_a_non_nhl_tricode_lands_rather_than_failing_the_run(Session, tmp_path,
                                                             monkeypatch):
    """nhl_schedule.home_tricode/away_tricode carry no FK to teams, and that is
    load-bearing, not an oversight.

    The NHL's own schedule endpoint returns gameType 09 games between national
    sides during an Olympic break -- /v1/schedule/2026-02-09 and 2026-02-16 give
    CAN, CZE, DEN, FIN, FRA, GER, ITA, LAT, SUI, SVK, SWE and USA, none of them
    in teams. An FK would turn those weeks into a hard failure of the whole nhl
    source, taking that day's stats capture down with the schedule.
    """
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    assert session.get(Team, "SWE") is None, "fixture premise: SWE is not an NHL club"

    body = (b'{"gameWeek":[{"date":"2026-02-16","games":[{"id":2025090301,'
            b'"season":20252026,"gameState":"FUT",'
            b'"homeTeam":{"abbrev":"SWE"},"awayTeam":{"abbrev":"CAN"},'
            b'"startTimeUTC":"2026-02-16T16:10:00Z"}]}]}')
    payload = raw.land(session, source="nhl", endpoint="schedule",
                       params={"date": "2026-02-16"}, body=body)
    session.commit()

    assert nhl.transform_schedule(session, payload) == 1
    session.commit()

    row = session.get(NhlSchedule, 2025090301)
    assert (row.home_tricode, row.away_tricode) == ("SWE", "CAN")
