"""Schema-invariant tests for the review corrections (spec §5.2.1).

Each test pins one correction so a future edit that regresses it fails loudly.
Runs against an isolated in-memory SQLite (StaticPool keeps it one connection)
with the same FK pragma db.py installs.
"""

from datetime import date, timezone

import pytest
from sqlalchemy.exc import IntegrityError

from store.identity import hockey_day, player_natural_key, utcnow
from store.models import NhlStat, Player, Team


def _player(session, **kw):
    kw.setdefault("full_name", "Test Player")
    kw.setdefault("normalized_name", "test player")
    kw.setdefault(
        "natural_key",
        player_natural_key(nhl_id=kw.get("nhl_id"), espn_id=kw.get("espn_id"),
                           normalized_name=kw["normalized_name"]),
    )
    p = Player(**kw)
    session.add(p)
    session.commit()
    return p


# --- Blocker 8: foreign keys are enforced ----------------------------------
def test_orphan_foreign_key_insert_raises(Session):
    with Session() as s:
        s.add(NhlStat(player_id=999999, season=2026, split="total", source="espn"))
        with pytest.raises(IntegrityError):
            s.commit()


# --- Blocker 2: capture history is preserved, not overwritten ---------------
def test_stat_history_kept_across_capture_dates(Session):
    with Session() as s:
        p = _player(s, nhl_id=8478402)
        s.add(NhlStat(player_id=p.player_id, season=2026, split="last7",
                      source="espn", points=5, as_of_date=date(2026, 12, 3)))
        s.add(NhlStat(player_id=p.player_id, season=2026, split="last7",
                      source="espn", points=9, as_of_date=date(2026, 12, 10)))
        s.commit()  # two captures of the same split must coexist
        rows = s.query(NhlStat).filter_by(player_id=p.player_id, split="last7").all()
        assert len(rows) == 2


def test_same_capture_date_duplicate_rejected(Session):
    with Session() as s:
        p = _player(s, nhl_id=8478402)
        d = date(2026, 12, 3)
        s.add(NhlStat(player_id=p.player_id, season=2026, split="last7",
                      source="espn", as_of_date=d))
        s.commit()
        s.add(NhlStat(player_id=p.player_id, season=2026, split="last7",
                      source="espn", as_of_date=d))
        with pytest.raises(IntegrityError):
            s.commit()


# --- Correction 10: natural_key is unique (forces the manual-review queue) --
def test_natural_key_collision_rejected(Session):
    with Session() as s:
        s.add(Team(tricode="CAR", full_name="Carolina Hurricanes"))
        s.commit()
        _player(s, full_name="Sebastian Aho", normalized_name="sebastian aho",
                team_tricode="CAR", nhl_id=8480222)
        dupe = Player(full_name="Sebastian Aho", normalized_name="sebastian aho",
                      team_tricode="CAR",
                      natural_key=player_natural_key(nhl_id=8480222))
        s.add(dupe)
        with pytest.raises(IntegrityError):
            s.commit()


# --- Blocker 1: league_id scopes fantasy rows so the two leagues don't collide
def test_same_player_two_leagues_ok_same_league_dupe_rejected(Session):
    from store.models import EspnRoster
    with Session() as s:
        p = _player(s, nhl_id=8478402)
        d = date(2026, 12, 3)
        s.add(EspnRoster(league_id=1408458224, player_id=p.player_id,
                         season=2026, as_of_date=d))
        s.add(EspnRoster(league_id=781698385, player_id=p.player_id,
                         season=2026, as_of_date=d))
        s.commit()  # same player, two leagues -> fine
        assert s.query(EspnRoster).count() == 2
        s.add(EspnRoster(league_id=1408458224, player_id=p.player_id,
                         season=2026, as_of_date=d))
        with pytest.raises(IntegrityError):
            s.commit()  # same league dupe -> rejected


# --- Correction 11 / Bug 7: tz-aware time helpers --------------------------
def test_time_helpers():
    assert utcnow().tzinfo is not None
    assert utcnow().utcoffset() == timezone.utc.utcoffset(None)
    assert isinstance(hockey_day(), date)


# --- Correction 10: natural_key priority order -----------------------------
def test_natural_key_priority():
    assert player_natural_key(nhl_id=1, espn_id=2) == "nhl:1"
    assert player_natural_key(espn_id=2) == "espn:2"
    assert player_natural_key(normalized_name="x", team_tricode="EDM",
                              position="Center") == "name:x|EDM|Center"
