"""ingestion/espn_injuries.py, against a real captured report.

The fixture is the 2026-09-24 payload with headshots, team blocks and extra
links trimmed (940 KB -> 107 KB); every entry and every field the parser reads
is untouched.
"""

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from ingestion import espn_injuries
from store import raw
from store.models import Injury, Player

FIX = Path(__file__).parent / "fixtures" / "espn_injuries.json"
AS_OF = date(2026, 9, 24)
# Real entries, picked by hand from the fixture.
MAKAR = 4233563          # Lower Body, back 2026-09-26, detail/side "Not Specified"
BARZAL = 3899946         # Knee, back 2026-09-30, no detail or side at all


def _entries():
    data = json.loads(FIX.read_text(encoding="utf-8"))
    return [e for t in data["injuries"] for e in t["injuries"]]


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    for espn_id, name in ((MAKAR, "Cale Makar"), (BARZAL, "Mathew Barzal")):
        s.add(Player(natural_key=f"espn:{espn_id}", full_name=name,
                     normalized_name=name.lower(), primary_position="D",
                     is_goalie=False, espn_id=espn_id))
    s.commit()
    payload = raw.land(s, source="espn", endpoint="injuries", params={},
                       body=FIX.read_bytes(), snapshot=True)
    return s, payload


def _row(s, espn_id, as_of=AS_OF):
    pid = s.scalars(select(Player.player_id).filter_by(espn_id=espn_id)).one()
    return s.scalars(select(Injury).filter_by(player_id=pid, as_of_date=as_of)).one()


def test_the_fixture_really_has_the_cases_the_tests_rely_on():
    by_id = {espn_injuries.athlete_id(e): e for e in _entries()}
    assert by_id[MAKAR]["details"]["returnDate"] == "2026-09-26"
    assert "side" not in by_id[BARZAL]["details"]
    assert any("details" not in e for e in _entries())       # the one bare entry


def test_the_athlete_id_comes_from_the_player_card_link():
    """The entry has no id field of its own; the link is the only carrier."""
    e = next(e for e in _entries() if e["athlete"]["displayName"] == "Cale Makar")
    assert "id" not in e["athlete"]
    assert espn_injuries.athlete_id(e) == MAKAR


def test_type_return_date_and_note_are_captured(landed):
    s, payload = landed
    espn_injuries.transform_injuries(s, payload, as_of=AS_OF, no_counterpart=[])
    makar = _row(s, MAKAR)
    assert makar.status == "Out" and makar.fantasy_status == "OUT"
    assert makar.injury_type == "Lower Body"
    assert makar.return_date == date(2026, 9, 26)
    assert "training camp" in makar.short_comment
    assert makar.reported_at.isoformat().startswith("2026-09-22T17:45")


def test_optional_fields_stay_none_rather_than_defaulting(landed):
    s, payload = landed
    espn_injuries.transform_injuries(s, payload, as_of=AS_OF, no_counterpart=[])
    barzal = _row(s, BARZAL)
    assert barzal.injury_type == "Knee"
    assert barzal.side is None and barzal.detail is None


def test_unknown_players_are_recorded_not_created(landed):
    s, payload = landed
    missing = []
    written = espn_injuries.transform_injuries(s, payload, as_of=AS_OF,
                                               no_counterpart=missing)
    assert written == 2                                 # only the two we know
    assert len(missing) == len(_entries()) - 2
    assert s.scalars(select(Player)).all().__len__() == 2


def test_each_day_is_its_own_snapshot_and_a_rerun_does_not_duplicate(landed):
    s, payload = landed
    espn_injuries.transform_injuries(s, payload, as_of=AS_OF, no_counterpart=[])
    espn_injuries.transform_injuries(s, payload, as_of=AS_OF, no_counterpart=[])
    espn_injuries.transform_injuries(s, payload, as_of=date(2026, 9, 25),
                                     no_counterpart=[])
    pid = s.scalars(select(Player.player_id).filter_by(espn_id=MAKAR)).one()
    dates = s.scalars(select(Injury.as_of_date).filter_by(player_id=pid)).all()
    assert sorted(dates) == [date(2026, 9, 24), date(2026, 9, 25)]
