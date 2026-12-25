"""Spec §4.3 + Blocker 9 — failures and unmapped players must be LOUD.

Task 13 splits the single unmapped bucket in two: `needs_review` (ambiguous
or fuzzy-only matches — a human must resolve these, so the run fails) and
`no_counterpart` (no counterpart exists yet in any source that can create
one — see ingestion.runner's own module docstring for why only Daily
Faceoff can ever populate this bucket; recorded and surfaced but must NOT
fail the run, because unmapped_count == 0 is unachievable by definition
otherwise).
"""

import pytest
from sqlalchemy.exc import IntegrityError

from ingestion.runner import UnmappedPlayersError, ingest_run
from store.models import IngestRun, NhlStat


def test_successful_run_is_marked_ok(Session):
    with Session() as s:
        with ingest_run(s, "nhl") as stats:
            stats.rows_written = 42
        row = s.query(IngestRun).one()
        assert row.status == "ok"
        assert row.rows_written == 42
        assert row.finished_at is not None


def test_failed_run_records_the_error_and_reraises(Session):
    with Session() as s:
        with pytest.raises(ValueError, match="layout changed"):
            with ingest_run(s, "dailyfaceoff"):
                raise ValueError("layout changed")
        row = s.query(IngestRun).one()
        assert row.status == "failed"
        assert "layout changed" in row.error
        assert row.finished_at is not None


def test_failed_flush_still_records_the_error_and_reraises(Session):
    """Regression test for the Critical fix: the OLD except-branch called
    session.commit() directly on a session a failed flush had already
    poisoned. SQLAlchemy raises PendingRollbackError on ANY statement
    (including that very commit) until an explicit rollback() runs first —
    so the ingest_runs row, the entire observability guarantee this context
    manager exists for, was never written, and the caller saw
    PendingRollbackError instead of the real violation.

    The test above (test_failed_run_records_the_error_and_reraises) raises a
    plain `ValueError` from Python code, which leaves the session healthy —
    it is a real test of a case that cannot fail this way. This one raises a
    REAL IntegrityError from a failed flush (an orphan foreign key insert),
    the most likely production failure mode given how many
    UniqueConstraints/FKs the schema carries, and asserts the ORIGINAL
    exception propagates — not PendingRollbackError — and the row still
    records status='failed'."""
    with Session() as s:
        with pytest.raises(IntegrityError):
            with ingest_run(s, "nhl") as stats:
                stats.rows_written = 3
                # player_id 999999 does not exist -> FK violation on flush.
                s.add(NhlStat(player_id=999999, season=2026, split="total",
                              source="nhl"))
                s.flush()
        row = s.query(IngestRun).one()
        assert row.status == "failed"
        assert "IntegrityError" in row.error
        assert row.finished_at is not None


def test_needs_review_players_fail_the_run(Session):
    """A nonzero needs_review count is a failure, not a log line (Blocker 9)."""
    with Session() as s:
        with pytest.raises(UnmappedPlayersError) as exc:
            with ingest_run(s, "espn") as stats:
                stats.rows_written = 10
                stats.needs_review.append("Mitch Marner (TOR, F)")
                stats.needs_review.append("Alex Wennberg (SJS, F)")
        assert "Mitch Marner" in str(exc.value)
        row = s.query(IngestRun).one()
        assert row.status == "failed"
        assert row.unmapped_count == 2
        assert row.needs_review_count == 2


def test_run_rows_are_queryable_for_observability(Session):
    with Session() as s:
        with ingest_run(s, "nhl") as stats:
            stats.rows_written = 1
        with pytest.raises(RuntimeError):
            with ingest_run(s, "nhl"):
                raise RuntimeError("boom")
        assert s.query(IngestRun).filter_by(status="ok").count() == 1
        assert s.query(IngestRun).filter_by(status="failed").count() == 1


def test_no_counterpart_alone_does_not_fail_the_run(Session):
    """A player named on a Daily Faceoff line-combos page that neither ESPN
    nor the NHL API has created a Player row for yet is real ambiguity, but
    it's not actionable — unmapped_count == 0 is unachievable by definition
    until the other sources catch up. This must NOT raise, and the run must
    finish 'ok'."""
    with Session() as s:
        with ingest_run(s, "espn") as stats:
            stats.rows_written = 5
            stats.no_counterpart.append("Rookie McRookieface (?, ?) [espn #123]")
            stats.no_counterpart.append("Another Newbie (?, ?) [espn #456]")
        row = s.query(IngestRun).one()
        assert row.status == "ok"
        assert row.needs_review_count == 0
        assert row.unmapped_count == 2


def test_needs_review_and_no_counterpart_both_present_still_fails(Session):
    """Mixing both kinds: the run must still fail (needs_review is
    non-empty), both counts persist correctly, and the raised error names
    ONLY the review case, not the counterpart-less one."""
    with Session() as s:
        with pytest.raises(UnmappedPlayersError) as exc:
            with ingest_run(s, "espn") as stats:
                stats.rows_written = 20
                stats.needs_review.append("Sebastian Aho (?, ?) [espn #1]")
                stats.no_counterpart.append("Rookie McRookieface (?, ?) [espn #2]")
        message = str(exc.value)
        assert "Sebastian Aho" in message
        assert "Rookie McRookieface" not in message, (
            "the failure message must name the actionable review cases, "
            "not the counterpart-less ones — those aren't a reason to act"
        )
        row = s.query(IngestRun).one()
        assert row.status == "failed"
        assert row.needs_review_count == 1
        assert row.unmapped_count == 2
