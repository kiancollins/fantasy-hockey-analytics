"""Report, and on an explicit instruction heal, players split across two rows.

    python -m scripts.merge_players                      # report candidates
    python -m scripts.merge_players --keep 878 --drop 1781
    python -m scripts.merge_players --all --dry-run      # what --all would do
    python -m scripts.merge_players --all                # heal every candidate

Merging deletes a `players` row and repoints every spoke that referenced it,
and "these two rows are one man" is a judgment, so the default is to report and
nothing else. --all exists because the eight live cases were each checked by
hand; it still prints what it did.
"""

import argparse
import sys

from store.db import SessionLocal
from store.merge import merge_players, split_candidates


def _describe(c) -> str:
    def side(p):
        return (f"{p.player_id:>5} {p.full_name:<24} "
                f"{p.team_tricode or '--':<4}{p.primary_position or '--':<3} "
                f"espn={p.espn_id or '-':<9} nhl={p.nhl_id or '-'}")
    return f"  {c.similarity:.3f}\n      keep {side(c.keep)}\n      drop {side(c.drop)}"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep", type=int, help="player_id that survives")
    parser.add_argument("--drop", type=int, help="player_id folded into it")
    parser.add_argument("--all", action="store_true",
                        help="merge every proposed candidate")
    parser.add_argument("--dry-run", action="store_true",
                        help="say what would change, write nothing")
    args = parser.parse_args(argv)

    if bool(args.keep) != bool(args.drop):
        parser.error("--keep and --drop go together")
    if args.keep and args.all:
        parser.error("--keep/--drop and --all are alternatives")

    session = SessionLocal()

    if args.keep:
        pairs = [(args.keep, args.drop)]
    else:
        candidates = split_candidates(session)
        print(f"{len(candidates)} split candidate(s):")
        for c in candidates:
            print(_describe(c))
        if not args.all:
            print("\nNothing written. Re-run with --all, or with --keep/--drop "
                  "for one pair.")
            return 0
        pairs = [(c.keep.player_id, c.drop.player_id) for c in candidates]

    print()
    for keep, drop in pairs:
        report = merge_players(session, keep=keep, drop=drop)
        learned = ", ".join(f"{f}={v}" for f, v in report.learned) or "nothing"
        print(f"  {drop} -> {keep}: moved {report.total_moved} row(s) "
              f"{report.moved or '{}'}, dropped {report.collided or '{}'}, "
              f"learned {learned}")

    if args.dry_run:
        session.rollback()
        print("\n--dry-run: rolled back, nothing written.")
    else:
        session.commit()
        print("\nCommitted. Re-run scripts.dashboard to rebuild the page.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
