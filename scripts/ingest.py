"""Daily capture CLI.

    python -m scripts.ingest --all
    python -m scripts.ingest --sources espn,nhl
    python -m scripts.ingest --sources dailyfaceoff
    python -m scripts.ingest --sources edge
    python -m scripts.ingest --all --replay      # re-derive, fetch nothing

Every source runs inside an ingest_run, so a failure is recorded and visible
rather than silent. A nonzero needs_review count fails the run (Blocker 9);
no_counterpart entries are recorded and surfaced but do not (see
ingestion.runner's module docstring for the needs_review/no_counterpart
split and why it exists).

NOTE on Daily Faceoff team coverage: this deliberately iterates
`ingestion.dailyfaceoff.ACTIVE_TRICODES` (32 currently-active teams), not the
33-entry `store.seed_teams.NHL_TEAMS` / `dailyfaceoff._TEAM_SLUGS`. NHL_TEAMS
retains ARI for pre-relocation historical backfill, but the Coyotes no longer
play games — Daily Faceoff has no current line-combinations page for them, so
its slug is a permanent 404. A per-team scrape failure lands in
`needs_review` (see ingestion.dailyfaceoff.ingest_lines), which fails the
whole run, so scraping ARI here would make this source permanently red for a
reason nobody can act on. ACTIVE_TRICODES exists specifically so callers like
this one get "every team we might plausibly need today" without that trap.
"""

import argparse
import sys
from datetime import timedelta

from ingestion import dailyfaceoff, espn, espn_injuries, nhl, nhl_edge
from ingestion.runner import UnmappedPlayersError, ingest_run
from league_settings import LAST_COMPLETE_SEASON, LEAGUES, SEASON
from sqlalchemy import select

from store import raw
from store.db import SessionLocal
from store.identity import hockey_day, pinned_day
from store.models import RawPayload

# edge runs last: it asks about whoever is on a roster or the free-agent list
# in the newest ESPN capture, which espn writes first.
SOURCES = ("espn", "nhl", "dailyfaceoff", "edge")
SCHEDULE_WEEKS_AHEAD = 3


def _run_nhl(session, season: int) -> int:
    with ingest_run(session, "nhl") as stats:
        # Fantasy matchup weeks run Monday to Sunday, so fetch whole weeks from
        # THIS Monday: a window starting today would miss the days of the
        # current matchup already played, and end mid-way through the next.
        # Three weeks: this matchup, the next, and one more to plan pickups on.
        monday = hockey_day()
        monday -= timedelta(days=monday.weekday())
        for week in range(SCHEDULE_WEEKS_AHEAD):
            stats.rows_written += nhl.ingest_schedule(
                session, monday + timedelta(days=7 * week))
        stats.rows_written += nhl.ingest_nhl_stats(
            session, season, needs_review=stats.needs_review,
            no_counterpart=stats.no_counterpart)
        session.commit()
        return stats.rows_written


def _run_espn(session, season: int) -> int:
    with ingest_run(session, "espn") as stats:
        for league in LEAGUES.values():
            stats.rows_written += espn.ingest_league(
                session, league, season, needs_review=stats.needs_review,
                no_counterpart=stats.no_counterpart)
            stats.rows_written += espn.ingest_market(
                session, league, season, needs_review=stats.needs_review,
                no_counterpart=stats.no_counterpart)
            stats.rows_written += espn.ingest_league_standings(
                session, league, season)
        # League-independent: per-game lines (the same stats in every league)
        # and one injury report for the whole NHL, each captured once.
        stats.rows_written += espn.ingest_game_lines(
            session, next(iter(LEAGUES.values())), season,
            needs_review=stats.needs_review, no_counterpart=stats.no_counterpart)
        stats.rows_written += espn_injuries.ingest_injuries(
            session, no_counterpart=stats.no_counterpart)
        session.commit()
        return stats.rows_written


def _run_dailyfaceoff(session, season: int) -> int:  # noqa: ARG001 — uniform signature
    with ingest_run(session, "dailyfaceoff") as stats:
        stats.rows_written += dailyfaceoff.ingest_lines(
            session, dailyfaceoff.ACTIVE_TRICODES, needs_review=stats.needs_review,
            no_counterpart=stats.no_counterpart)
        session.commit()
        return stats.rows_written


def _run_edge(session, season: int) -> int:
    """NHL Edge for both the last complete season and the one being played.

    The finished season never changes, so it is fetched once per player; the
    season being played is re-fetched every day, one row per metric per day.
    """
    seasons = [(season, True)]
    if season != LAST_COMPLETE_SEASON:
        seasons.insert(0, (LAST_COMPLETE_SEASON, False))
    with ingest_run(session, "edge") as stats:
        stats.rows_written += nhl_edge.ingest_edge(session, seasons, as_of=hockey_day())
        session.commit()
        return stats.rows_written


RUNNERS = {"espn": _run_espn, "nhl": _run_nhl, "dailyfaceoff": _run_dailyfaceoff,
           "edge": _run_edge}


class RunAllFailed(RuntimeError):
    """Raised by run_all() when one or more sources failed.

    run_all() used to share ONE session across every source with no recovery
    on failure — the identical shared-session pattern whose cascade (a
    PendingRollbackError from one source making every LATER source in the
    same run misreport the same stale error) was diagnosed and fixed in
    main()'s own loop. main() doesn't call run_all(), so that fix never
    reached this public entry point — any future caller (Phase 2 code, a
    notebook) hitting run_all() would have walked straight back into the
    same bug.

    run_all()'s signature is `run_all(session, season, *, sources)` — it is
    handed ONE session by its caller, unlike main() which can freely open a
    fresh SessionLocal() per source. So the fix here is not "use separate
    sessions" (that would silently ignore the caller's session) but "roll
    back the given session after each failure before the next source runs",
    which achieves the same isolation — no source's broken transaction can
    ever reach another source — without deviating from the documented
    interface. Every source is still attempted regardless of earlier
    failures, matching main()'s isolation semantics; because dict[str, int]
    has no room to carry per-source failure detail, failures are collected
    and raised together at the end (never fail-fast, so a run_all() caller
    still sees every source's outcome), with the partial results and the
    per-source exceptions available on the raised exception.
    """

    def __init__(self, message: str, *, written: dict, failures: dict):
        super().__init__(message)
        self.written = written
        self.failures = failures


def run_all(session, season: int, *, sources) -> dict:
    """Run each named source against `session`. Returns {source: rows_written}.

    Isolated per source: a failure rolls the session back before the next
    source runs, so one source's broken transaction never poisons another's
    attempt (see RunAllFailed's docstring for why this differs from main()'s
    per-source-session approach despite fixing the same bug). Raises
    RunAllFailed if any source failed, but only once every source has had
    its turn.
    """
    written: dict[str, int] = {}
    failures: dict[str, BaseException] = {}
    for name in sources:
        try:
            written[name] = RUNNERS[name](session, season)
        except BaseException as exc:  # noqa: BLE001 — record, don't swallow
            failures[name] = exc
            session.rollback()

    if failures:
        detail = "; ".join(
            f"{name}: {type(exc).__name__}: {exc}"
            for name, exc in failures.items()
        )
        raise RunAllFailed(
            f"{len(failures)} of {len(sources)} source(s) failed: {detail}",
            written=written, failures=failures,
        ) from next(iter(failures.values()))

    return written


def _replay_day(session, source: str):
    """The hockey day the newest payload for `source` was captured on.

    A replay pins the clock to it (store.identity.pinned_day) so re-derived
    rows carry the CAPTURE's date. Without that, replaying a payload from last
    Tuesday under today's clock writes a row dated today holding last Tuesday's
    ownership -- a capture that never happened, in the tables whose only job is
    to record what was true on a given day.
    """
    newest = session.scalars(
        select(RawPayload)
        .where(RawPayload.source == _PAYLOAD_SOURCE.get(source, source))
        .order_by(RawPayload.fetched_at.desc())
        .limit(1)).first()
    if newest is None:
        raise raw.ReplayMiss(f"nothing has ever been landed for {source}")
    return raw.payload_day(newest)


# `edge` lands under its own source name; every other CLI source name IS the
# raw source name.
_PAYLOAD_SOURCE = {"edge": "nhl_edge"}


def _replay_source(session, name: str, season: int) -> int:
    """Run one source with every fetch served from what was already landed."""
    day = _replay_day(session, name)
    with pinned_day(day), raw.replaying():
        return RUNNERS[name](session, season)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Daily fantasy hockey capture")
    parser.add_argument("--all", action="store_true", help="run every source")
    parser.add_argument("--sources", default="",
                        help=f"comma-separated subset of {','.join(SOURCES)}")
    parser.add_argument("--season", type=int, default=None,
                        help=(f"season to capture (default: the current "
                              f"{SEASON}). Pass {LAST_COMPLETE_SEASON} to "
                              f"backfill the last complete season's stats, "
                              f"which the current one does not have until "
                              f"games are played."))
    parser.add_argument("--replay", action="store_true",
                        help=("re-run transforms over the newest landed "
                              "payloads instead of fetching. Use after adding "
                              "a column or fixing a transform; see CLAUDE.md "
                              "'Schema changes'."))
    args = parser.parse_args(argv)

    if args.all:
        selected = list(SOURCES)
    elif args.sources:
        selected = [s.strip() for s in args.sources.split(",") if s.strip()]
    else:
        parser.error("pass --all or --sources")

    unknown = set(selected) - set(SOURCES)
    if unknown:
        parser.error(f"unknown source(s): {', '.join(sorted(unknown))}")

    season = args.season or SEASON
    if season != SEASON:
        print(f"  (season {season}, not the current {SEASON})", file=sys.stderr)

    failures = 0
    # A separate session PER SOURCE — deliberately, not one shared session for
    # the whole run. SQLAlchemy poisons a session after any failed flush
    # (PendingRollbackError) until an explicit rollback(); sharing one session
    # across sources meant one source's failure (e.g. a UNIQUE constraint hit
    # partway through espn) made every LATER source in the same run report
    # the SAME stale failure too, even though nhl/dailyfaceoff never touched
    # the broken transaction. That defeats the whole point of running each
    # source inside its own ingest_run: failures are supposed to be recorded
    # per source, not fate-shared with whichever source happened to run first.
    for name in selected:
        try:
            with SessionLocal() as session:
                if args.replay:
                    count = _replay_source(session, name, season)
                else:
                    count = RUNNERS[name](session, season)
            print(f"  {name}: {count} rows" + (" (replayed)" if args.replay else ""))
        except UnmappedPlayersError as exc:
            failures += 1
            print(f"  {name}: FAILED — {exc}", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 — report, do not swallow
            failures += 1
            print(f"  {name}: FAILED — {type(exc).__name__}: {exc}",
                  file=sys.stderr)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
