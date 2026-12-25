"""Offline coverage for scripts/ingest.py.

Fix round 1, Finding 3: nothing exercised main(), run_all(), argument
parsing, or RUNNERS dispatch — and most importantly nothing covered the
per-source session isolation, one of Task 12's headline fixes (a
PendingRollbackError from one source used to cascade into every later
source in the same run misreporting the same stale error). Its only
evidence was a manual live run recorded in prose; a regression here would
not have been caught by `pytest -q`.

Everything below monkeypatches `RUNNERS`/`SessionLocal` with fakes — no
network call, real ingestion function, or live database is ever touched.
"""

import pytest

from scripts import ingest


class _FakeSession:
    """Stands in for a SQLAlchemy Session. Tracks identity (so a test can
    prove two sources got two DIFFERENT session objects) and whether
    rollback() was called (so a test can prove run_all() recovers a shared
    session after a failure instead of leaving it poisoned)."""

    _next_id = 0

    def __init__(self):
        _FakeSession._next_id += 1
        self.id = _FakeSession._next_id
        self.rolled_back = False
        self.committed = False

    def rollback(self):
        self.rolled_back = True

    def commit(self):
        self.committed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


@pytest.fixture(autouse=True)
def _reset_fake_session_counter():
    _FakeSession._next_id = 0
    yield


@pytest.fixture
def fake_runners(monkeypatch):
    """Replace RUNNERS with recording fakes. Returns (calls, configure)
    where configure(name, fn) overrides one source's behaviour."""
    calls = []
    runners = {}

    def _make(name):
        def _runner(session, season):
            calls.append((name, session, season))
            return 1
        return _runner

    for source in ingest.SOURCES:
        runners[source] = _make(source)
    monkeypatch.setattr(ingest, "RUNNERS", runners)

    def configure(name, fn):
        runners[name] = fn

    return calls, configure


# --- argument parsing -------------------------------------------------------

def test_neither_all_nor_sources_is_a_usage_error(fake_runners):
    with pytest.raises(SystemExit) as exc_info:
        ingest.main([])
    assert exc_info.value.code == 2


def test_unknown_source_is_a_usage_error(fake_runners):
    with pytest.raises(SystemExit) as exc_info:
        ingest.main(["--sources", "bogus"])
    assert exc_info.value.code == 2


def test_all_flag_selects_every_source(monkeypatch, fake_runners):
    calls, _ = fake_runners
    monkeypatch.setattr(ingest, "SessionLocal", _FakeSession)

    code = ingest.main(["--all"])

    assert code == 0
    assert [c[0] for c in calls] == list(ingest.SOURCES)


def test_sources_flag_selects_exactly_the_named_subset(monkeypatch, fake_runners):
    calls, _ = fake_runners
    monkeypatch.setattr(ingest, "SessionLocal", _FakeSession)

    code = ingest.main(["--sources", "nhl,espn"])

    assert code == 0
    assert [c[0] for c in calls] == ["nhl", "espn"]  # dailyfaceoff NOT run


# --- RUNNERS dispatch --------------------------------------------------------

def test_each_source_is_dispatched_to_its_own_runner(monkeypatch, fake_runners):
    calls, _ = fake_runners
    monkeypatch.setattr(ingest, "SessionLocal", _FakeSession)

    ingest.main(["--sources", "dailyfaceoff"])

    assert len(calls) == 1
    name, session, season = calls[0]
    assert name == "dailyfaceoff"
    assert season == ingest.SEASON


# --- main()'s per-source session isolation (the headline fix) --------------

def test_main_gives_each_source_a_distinct_session(monkeypatch, fake_runners):
    calls, _ = fake_runners
    monkeypatch.setattr(ingest, "SessionLocal", _FakeSession)

    ingest.main(["--all"])

    sessions = [c[1] for c in calls]
    assert len({s.id for s in sessions}) == len(sessions), (
        "every source must get its OWN session, not one shared across all "
        "of them"
    )


def test_one_source_failing_does_not_block_or_taint_the_others(
        monkeypatch, fake_runners, capsys):
    """The direct regression test for the PendingRollbackError cascade:
    espn raising must not prevent nhl/dailyfaceoff from running, and must
    not make them report espn's failure."""
    calls, configure = fake_runners
    monkeypatch.setattr(ingest, "SessionLocal", _FakeSession)

    def _boom(session, season):
        calls.append(("espn", session, season))
        raise RuntimeError("espn exploded")

    configure("espn", _boom)

    code = ingest.main(["--all"])
    out = capsys.readouterr()

    assert code == 1  # a failure happened somewhere
    ran = [c[0] for c in calls]
    assert ran == ["espn", "nhl", "dailyfaceoff", "edge"], (
        "every other source must still run after espn fails"
    )
    assert "espn: FAILED — RuntimeError: espn exploded" in out.err
    assert "nhl: 1 rows" in out.out
    assert "dailyfaceoff: 1 rows" in out.out
    # nhl/dailyfaceoff must never claim espn's failure.
    assert "nhl: FAILED" not in out.err
    assert "dailyfaceoff: FAILED" not in out.err


def test_unmapped_players_error_is_reported_as_a_failure(
        monkeypatch, fake_runners, capsys):
    calls, configure = fake_runners
    monkeypatch.setattr(ingest, "SessionLocal", _FakeSession)

    def _unmapped(session, season):
        raise ingest.UnmappedPlayersError("3 unmapped players: ...")

    configure("nhl", _unmapped)

    code = ingest.main(["--sources", "nhl"])
    out = capsys.readouterr()

    assert code == 1
    assert "nhl: FAILED — 3 unmapped players" in out.err


# --- run_all() must not reintroduce the shared-session cascade -------------

def test_run_all_returns_rows_written_per_source():
    session = _FakeSession()

    def _espn(session, season):
        return 10

    def _nhl(session, season):
        return 20

    import scripts.ingest as ingest_mod
    original = dict(ingest_mod.RUNNERS)
    ingest_mod.RUNNERS["espn"] = _espn
    ingest_mod.RUNNERS["nhl"] = _nhl
    try:
        result = ingest.run_all(session, 2026, sources=["espn", "nhl"])
    finally:
        ingest_mod.RUNNERS.clear()
        ingest_mod.RUNNERS.update(original)

    assert result == {"espn": 10, "nhl": 20}
    assert session.rolled_back is False  # nothing failed — no rollback needed


def test_run_all_rolls_back_after_a_failure_and_still_runs_the_rest():
    """The direct regression test for Finding 2: run_all() sharing ONE
    session must not let one source's failure poison the session for the
    next source in the same call."""
    session = _FakeSession()
    calls = []

    def _espn(session, season):
        calls.append("espn")
        raise RuntimeError("boom")

    def _nhl(session, season):
        calls.append("nhl")
        assert session.rolled_back, (
            "nhl ran against a session that was never rolled back after "
            "espn's failure — this is the exact cascade bug"
        )
        return 4

    import scripts.ingest as ingest_mod
    original = dict(ingest_mod.RUNNERS)
    ingest_mod.RUNNERS["espn"] = _espn
    ingest_mod.RUNNERS["nhl"] = _nhl
    try:
        with pytest.raises(ingest.RunAllFailed) as exc_info:
            ingest.run_all(session, 2026, sources=["espn", "nhl"])
    finally:
        ingest_mod.RUNNERS.clear()
        ingest_mod.RUNNERS.update(original)

    # both sources were attempted despite espn's failure...
    assert calls == ["espn", "nhl"]
    # ...the session was recovered rather than left poisoned...
    assert session.rolled_back is True
    # ...and the exception carries enough detail to act on.
    assert exc_info.value.written == {"nhl": 4}
    assert "espn" in exc_info.value.failures
    assert isinstance(exc_info.value.failures["espn"], RuntimeError)


def test_the_schedule_is_fetched_in_whole_matchup_weeks_from_monday(Session, monkeypatch):
    """Matchup weeks run Monday to Sunday. Fetching from TODAY (the old
    behaviour) missed the days of the current week already played and stopped
    halfway through the next one, which is exactly the span a matchup page
    needs."""
    from datetime import date
    starts = []
    monkeypatch.setattr(ingest, "hockey_day", lambda: date(2026, 10, 8))   # a Thursday
    monkeypatch.setattr(ingest.nhl, "ingest_schedule",
                        lambda session, start: starts.append(start) or 0)
    monkeypatch.setattr(ingest.nhl, "ingest_nhl_stats", lambda *a, **k: 0)
    ingest._run_nhl(Session(), 2027)
    assert starts == [date(2026, 10, 5), date(2026, 10, 12), date(2026, 10, 19)]
    assert all(d.weekday() == 0 for d in starts)
