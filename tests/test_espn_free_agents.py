"""The unrostered pool -> espn_rosters (is_free_agent=True).

mRoster only lists players who are ON a roster, so before this the column
existed but nothing could produce the state it describes, and the waiver /
streaming scanner had no pool to scan. The source is the kona view, which is
the only payload carrying a `status` for every player.
"""

import json
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from ingestion import espn
from store import raw
from store.models import EspnRoster, Player, Team
from store.seed_teams import NHL_TEAMS

FIX = Path(__file__).parent / "fixtures" / "espn_market_dynasty.json"
DYNASTY = 1408458224
AS_OF = date(2026, 9, 1)


@pytest.fixture
def env(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    for tricode, full_name in NHL_TEAMS:  # team_tricode is an FK
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    return s


def _land(s, entries):
    return raw.land(s, source="espn", endpoint="test/kona", params={},
                    body=json.dumps({"players": entries}).encode(), snapshot=True)


def _entry(espn_id, name, status, *, pos=1, pro_team=6, **player_extra):
    player = {"id": espn_id, "fullName": name, "defaultPositionId": pos,
              "proTeamId": pro_team}
    player.update(player_extra)
    return {"id": espn_id, "status": status, "onTeamId": 0, "player": player}


def _fa(s, **kw):
    return espn.transform_free_agents(
        s, _land(s, kw.pop("entries")), league_id=DYNASTY, season=2026,
        as_of=AS_OF, needs_review=kw.pop("needs_review", []),
        no_counterpart=kw.pop("no_counterpart", []))


def test_free_agents_are_written_as_unrostered(env):
    s = env
    s.commit()
    n = _fa(s, entries=[_entry(5540, "Jeff Skinner", "FREEAGENT",
                               injuryStatus="ACTIVE", eligibleSlots=[3, 0, 6])])
    s.commit()
    assert n == 1
    row = s.scalars(select(EspnRoster)).one()
    assert row.is_free_agent is True
    assert row.espn_team_id is None          # the column's definition of unrostered
    assert row.fantasy_team_name is None
    assert row.injury_status == "ACTIVE"
    assert row.league_id == DYNASTY and row.season == 2026

    # the hub gets the pool's slot eligibility, same as for rostered players
    hub = s.scalars(select(Player).where(Player.espn_id == 5540)).one()
    assert hub.eligible_slots == "3,0,6"


def test_rostered_players_are_not_written_here(env, capsys):
    """ONTEAM belongs to transform_rosters, which writes a richer row.

    The stderr assertion is the point: "not written" alone passes even if the
    ONTEAM branch is deleted, because an unhandled status is skipped too. ONTEAM
    has to be skipped as a KNOWN status, not reported as an unrecognized one --
    otherwise every rostered player in the league warns, every day.
    """
    s = env
    s.commit()
    n = _fa(s, entries=[_entry(3895074, "Connor McDavid", "ONTEAM")])
    s.commit()
    assert n == 0
    assert s.scalars(select(EspnRoster)).first() is None
    assert capsys.readouterr().err == ""


def test_waiver_players_count_as_unrostered(env):
    s = env
    s.commit()
    n = _fa(s, entries=[_entry(5540, "Jeff Skinner", "WAIVERS")])
    s.commit()
    assert n == 1
    assert s.scalars(select(EspnRoster)).one().is_free_agent is True


def test_an_unknown_status_is_skipped_loudly_not_captured(env, capsys):
    """A status ESPN invents later must not be silently guessed into the pool,
    and must not vanish without a word either."""
    s = env
    s.commit()
    n = _fa(s, entries=[_entry(5540, "Jeff Skinner", "SOMETHING_NEW")])
    s.commit()
    assert n == 0
    assert s.scalars(select(EspnRoster)).first() is None
    assert "SOMETHING_NEW" in capsys.readouterr().err


def test_an_existing_roster_row_is_never_overwritten(env):
    """transform_rosters runs first. A player dropped between the two fetches
    must not have their richer roster row replaced by a thin free-agent one."""
    s = env
    s.commit()
    player = Player(natural_key="espn:5540", full_name="Jeff Skinner",
                    normalized_name="jeff skinner", team_tricode="EDM",
                    primary_position="LW", is_goalie=False, espn_id=5540)
    s.add(player)
    s.flush()
    s.add(EspnRoster(league_id=DYNASTY, player_id=player.player_id, season=2026,
                     as_of_date=AS_OF, espn_team_id=7, fantasy_team_name="Team 7",
                     is_free_agent=False, lineup_slot="3",
                     acquisition_type="DRAFT"))
    s.commit()

    n = _fa(s, entries=[_entry(5540, "Jeff Skinner", "FREEAGENT")])
    s.commit()
    assert n == 0
    row = s.scalars(select(EspnRoster)).one()          # still exactly one row
    assert row.is_free_agent is False and row.espn_team_id == 7
    assert row.lineup_slot == "3" and row.acquisition_type == "DRAFT"


def test_two_league_passes_in_one_transaction_do_not_duplicate(env):
    """Same shape as the stats transform: espn_rosters IS keyed by league, so a
    repeat pass for the SAME league (a retry, or a second call before the
    commit) is what has to be idempotent."""
    s = env
    s.commit()
    entries = [_entry(5540, "Jeff Skinner", "FREEAGENT")]
    for _ in range(2):
        espn.transform_free_agents(s, _land(s, entries), league_id=DYNASTY,
                                   season=2026, as_of=AS_OF, needs_review=[],
                                   no_counterpart=[])
    s.commit()
    assert len(s.scalars(select(EspnRoster)).all()) == 1


def test_real_fixture_splits_the_pool_the_way_espn_does(env):
    """Against the committed real kona payload: every FREEAGENT entry becomes an
    unrostered row, every ONTEAM entry is left for transform_rosters."""
    s = env
    s.commit()
    payload = raw.land(s, source="espn", endpoint="dynasty/kona_player_info",
                       params={}, body=FIX.read_bytes(), snapshot=True)
    s.commit()
    fixture = json.loads(FIX.read_text(encoding="utf-8"))
    expected = sum(1 for e in fixture["players"] if e.get("status") == "FREEAGENT")
    on_team = sum(1 for e in fixture["players"] if e.get("status") == "ONTEAM")
    assert expected and on_team, "fixture must contain both to discriminate"

    n = espn.transform_free_agents(s, payload, league_id=DYNASTY, season=2026,
                                   as_of=AS_OF, needs_review=[], no_counterpart=[])
    s.commit()
    assert n == expected
    rows = s.scalars(select(EspnRoster)).all()
    assert len(rows) == expected
    assert all(r.is_free_agent and r.espn_team_id is None for r in rows)
