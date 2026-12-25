"""Ingestion run lifecycle (spec §4.3) and the unmapped-players gate.

Two guarantees:
  1. Every attempt writes an ingest_runs row, so a failed daily capture is
     VISIBLE rather than silent.
  2. A nonzero NEEDS_REVIEW count FAILS the run. Spec §5.2.1 Blocker 9 is
     explicit that a genuinely ambiguous match is a failure, not a warning —
     a missing player looks identical to a player with no data, and silence
     is the actual bug.

Task 13 splits what used to be one `unmapped` bucket into two, because it was
conflating two different causes (`store.mapper.MapResult.method` already
distinguishes them — this just routes on it):
  - needs_review: `method` is 'ambiguous' or 'fuzzy_review' — a human must
    resolve these. FAILS the run.
  - no_counterpart: `method` is 'unmapped' — no candidate exists at all.
    ESPN's and the NHL API's ingestion call `resolve()` with the default
    `create_missing=True`, so an unmatched row there is auto-created rather
    than ever landing here. Only `ingestion.dailyfaceoff` calls `resolve()`
    with `create_missing=False` (a line-combinations scrape cannot originate
    a player's identity, only describe deployment for one some OTHER source
    must have already created), so this bucket is populated exclusively by
    Daily Faceoff naming someone neither ESPN nor the NHL API has created a
    Player row for yet. Recorded and surfaced, but does NOT fail the run:
    unmapped_count == 0 is unachievable by definition until the other
    sources catch up, and a permanently-red check trains whoever runs it to
    ignore red (the same failure mode as ARI in Task 11).
"""

from contextlib import contextmanager
from dataclasses import dataclass, field

from store.identity import utcnow
from store.mapper import NEEDS_REVIEW_METHODS, MapResult, SourceRow, describe_unmapped
from store.models import IngestRun


class UnmappedPlayersError(RuntimeError):
    """Raised when an ingestion run has any player needing manual review."""


@dataclass
class RunStats:
    rows_written: int = 0
    # Ambiguous / fuzzy-only matches — a human must resolve these. Non-empty
    # fails the run.
    needs_review: list[str] = field(default_factory=list)
    # No counterpart exists yet in any source that can create one (only
    # Daily Faceoff can populate this — see module docstring). Recorded and
    # surfaced, but never fails the run on its own.
    no_counterpart: list[str] = field(default_factory=list)


def record_unmapped(needs_review: list, no_counterpart: list,
                    result: MapResult, row: SourceRow) -> None:
    """Route one unresolved SourceRow into the correct bucket (Blocker 9 /
    Task 13). The single place that consults NEEDS_REVIEW_METHODS, so the
    five ingestion call sites (espn.py x2, nhl.py x2, dailyfaceoff.py) cannot
    drift from each other or from what MapResult.needs_review means."""
    # 'ignored' is a recorded human verdict (manual_mappings): a stale/duplicate
    # source id we deliberately skip. It is neither a failure (needs_review) nor
    # a missing-counterpart gap (no_counterpart) — it is settled. Drop it so it
    # cannot keep the run red or clutter the no-counterpart log.
    if result.method == "ignored":
        return
    target = needs_review if result.method in NEEDS_REVIEW_METHODS else no_counterpart
    target.append(describe_unmapped(row))


@contextmanager
def ingest_run(session, source: str):
    """Wrap one ingestion attempt. Marks the row ok/failed and re-raises.

    Usage:
        with ingest_run(session, "nhl") as stats:
            stats.rows_written = transform(...)
    """
    run = IngestRun(source=source, status="running")
    session.add(run)
    session.commit()
    run_id = run.id

    stats = RunStats()
    try:
        yield stats
    except BaseException as exc:
        # The exception may have come from a failed flush (e.g. an
        # IntegrityError on a UniqueConstraint/FK) — the schema is full of
        # both. A failed flush poisons the session (SQLAlchemy raises
        # PendingRollbackError on the next statement until an explicit
        # rollback()), so `run` may not even be safely usable anymore and
        # committing straight away would raise PendingRollbackError instead
        # of ever writing this row — the exact opposite of the observability
        # this context manager exists to guarantee. Roll back first, then
        # re-fetch the row by id on the now-healthy session.
        session.rollback()
        run = session.get(IngestRun, run_id)
        run.status = "failed"
        run.error = f"{type(exc).__name__}: {exc}"[:4000]
        run.rows_written = stats.rows_written
        run.needs_review_count = len(stats.needs_review)
        run.unmapped_count = len(stats.needs_review) + len(stats.no_counterpart)
        run.finished_at = utcnow()
        session.commit()
        raise

    run.rows_written = stats.rows_written
    run.needs_review_count = len(stats.needs_review)
    run.unmapped_count = len(stats.needs_review) + len(stats.no_counterpart)
    run.finished_at = utcnow()

    if stats.needs_review:
        preview = ", ".join(stats.needs_review[:10])
        more = (f" (+{len(stats.needs_review) - 10} more)"
                if len(stats.needs_review) > 10 else "")
        run.status = "failed"
        run.error = f"{len(stats.needs_review)} players need manual review: {preview}{more}"
        session.commit()
        raise UnmappedPlayersError(run.error)

    run.status = "ok"
    if stats.no_counterpart:
        preview = ", ".join(stats.no_counterpart[:10])
        more = (f" (+{len(stats.no_counterpart) - 10} more)"
                if len(stats.no_counterpart) > 10 else "")
        # Surfaced in the run log, but deliberately NOT written to run.error
        # (that field means "this run failed") and does NOT raise — a Daily
        # Faceoff deployment row with no counterpart yet is not an
        # actionable failure (see module docstring).
        print(f"[{source}] {len(stats.no_counterpart)} player(s) have no "
              f"NHL counterpart yet, not a failure: {preview}{more}")
    session.commit()
