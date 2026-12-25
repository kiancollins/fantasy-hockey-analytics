"""Spec Gaps 3/4/5 and §4.3 — the tables Phase 2 and the ELT layer need."""

from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from store.models import (
    EspnMarket,
    IngestRun,
    LeagueSettings,
    NhlSchedule,
    Player,
    RawPayload,
)
from store.identity import player_natural_key

DYNASTY = 1408458224
REDRAFT = 781698385


def _player(session, nhl_id=8478402):
    p = Player(
        full_name="Connor McDavid",
        normalized_name="connor mcdavid",
        nhl_id=nhl_id,
        natural_key=player_natural_key(nhl_id=nhl_id),
    )
    session.add(p)
    session.commit()
    return p


# --- Gap 3: the market side, league- and capture-scoped ---------------------
def test_market_is_scoped_by_league_and_date(Session):
    with Session() as s:
        p = _player(s)
        d = date(2026, 12, 3)
        s.add(EspnMarket(player_id=p.player_id, league_id=DYNASTY, season=2026,
                         as_of_date=d, percent_owned=99.9, adp=1.2))
        s.add(EspnMarket(player_id=p.player_id, league_id=REDRAFT, season=2026,
                         as_of_date=d, percent_owned=100.0, adp=1.1))
        s.commit()
        assert s.query(EspnMarket).count() == 2


def test_market_same_league_same_day_duplicate_rejected(Session):
    with Session() as s:
        p = _player(s)
        d = date(2026, 12, 3)
        s.add(EspnMarket(player_id=p.player_id, league_id=DYNASTY, season=2026,
                         as_of_date=d))
        s.commit()
        s.add(EspnMarket(player_id=p.player_id, league_id=DYNASTY, season=2026,
                         as_of_date=d))
        with pytest.raises(IntegrityError):
            s.commit()


def test_market_history_accumulates(Session):
    """Ownership % is snapshot-only — it cannot be re-fetched retroactively."""
    with Session() as s:
        p = _player(s)
        for day, owned in ((3, 41.0), (10, 78.5), (17, 95.2)):
            s.add(EspnMarket(player_id=p.player_id, league_id=DYNASTY, season=2026,
                             as_of_date=date(2026, 12, day), percent_owned=owned))
        s.commit()
        rows = s.query(EspnMarket).order_by(EspnMarket.as_of_date).all()
        assert [r.percent_owned for r in rows] == [41.0, 78.5, 95.2]


def test_market_orphan_player_rejected(Session):
    with Session() as s:
        s.add(EspnMarket(player_id=999999, league_id=DYNASTY, season=2026,
                         as_of_date=date(2026, 12, 3)))
        with pytest.raises(IntegrityError):
            s.commit()


# --- Gap 4: schedule ---------------------------------------------------------
def test_schedule_game_id_is_the_primary_key(Session):
    with Session() as s:
        s.add(NhlSchedule(game_id=2025020500, game_date=date(2026, 3, 10),
                          home_tricode="EDM", away_tricode="CGY", state="FUT"))
        s.commit()
        s.add(NhlSchedule(game_id=2025020500, game_date=date(2026, 3, 10),
                          home_tricode="EDM", away_tricode="CGY", state="OFF"))
        with pytest.raises(IntegrityError):
            s.commit()


def test_schedule_supports_who_plays_tonight(Session):
    with Session() as s:
        s.add(NhlSchedule(game_id=1, game_date=date(2026, 3, 10),
                          home_tricode="EDM", away_tricode="CGY", state="FUT"))
        s.add(NhlSchedule(game_id=2, game_date=date(2026, 3, 11),
                          home_tricode="TOR", away_tricode="MTL", state="FUT"))
        s.commit()
        tonight = s.query(NhlSchedule).filter_by(game_date=date(2026, 3, 10)).all()
        assert {t for g in tonight for t in (g.home_tricode, g.away_tricode)} == {"EDM", "CGY"}


# --- Gap 5: league settings, per (league, season) ---------------------------
def test_settings_are_per_league_per_season(Session):
    """Dynasty expands 9 -> 10 in 2027, so the count must vary by season."""
    with Session() as s:
        s.add(LeagueSettings(league_id=DYNASTY, season=2026, name="Keeper",
                             team_count=9, keeper_count=8, scoring_json="{}"))
        s.add(LeagueSettings(league_id=DYNASTY, season=2027, name="Keeper",
                             team_count=10, keeper_count=8, scoring_json="{}"))
        s.add(LeagueSettings(league_id=REDRAFT, season=2026, name="ReDraft",
                             team_count=14, keeper_count=0, scoring_json="{}"))
        s.commit()
        counts = {
            (r.league_id, r.season): r.team_count
            for r in s.query(LeagueSettings).all()
        }
        assert counts == {(DYNASTY, 2026): 9, (DYNASTY, 2027): 10, (REDRAFT, 2026): 14}


def test_settings_duplicate_rejected(Session):
    with Session() as s:
        s.add(LeagueSettings(league_id=DYNASTY, season=2026, name="a",
                             team_count=9, scoring_json="{}"))
        s.commit()
        s.add(LeagueSettings(league_id=DYNASTY, season=2026, name="b",
                             team_count=9, scoring_json="{}"))
        with pytest.raises(IntegrityError):
            s.commit()


# --- §4.3: the raw index (bytes live on disk, not in the DB) ---------------
def test_raw_payload_indexes_a_file_not_bytes(Session):
    with Session() as s:
        r = RawPayload(source="nhl", endpoint="skater/summary",
                       params_json='{"season": 20252026}',
                       file_path="data/raw/nhl/2026-09-01/skater-summary.json.gz",
                       content_hash="abc123", byte_size=48210)
        s.add(r)
        s.commit()
        assert not hasattr(r, "body")
        assert not hasattr(r, "payload")
        assert r.fetched_at is not None


def test_raw_payload_content_hash_is_indexed_for_skip_detection(Session):
    """content_hash drives 'unchanged since last fetch -> skip' (§4.3)."""
    with Session() as s:
        for i in (1, 2):
            s.add(RawPayload(source="nhl", endpoint="e", params_json="{}",
                             file_path=f"f{i}", content_hash="same", byte_size=1))
        s.commit()
        assert s.query(RawPayload).filter_by(content_hash="same").count() == 2


def test_ingest_run_records_failure_loudly(Session):
    """A failed daily capture must be visible, not silent (§4.3)."""
    with Session() as s:
        run = IngestRun(source="dailyfaceoff", status="running")
        s.add(run)
        s.commit()
        run.status = "failed"
        run.error = "layout changed: no table.lines found"
        run.rows_written = 0
        s.commit()
        failed = s.query(IngestRun).filter_by(status="failed").all()
        assert len(failed) == 1
        assert "layout changed" in failed[0].error
