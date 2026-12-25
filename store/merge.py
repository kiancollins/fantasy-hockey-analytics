"""Fold two `players` rows that are one human into one.

The plan's Global Constraints state the invariant — "when the mapper learns a
player's nhl_id, it MERGES the espn-keyed row into the nhl-keyed row" — and the
Phase 1 follow-ups recorded it as asserted but never implemented, and *benign*,
on the reasoning that the mapper reaches the same row by name before a second
one is created.

It is not benign. Measured on the live DB, 2026-10-15:

    Danil Zhilkin (WPG C)          vs  Danny Zhilkin (WPG C)
    Max Crozier (TBL D)            vs  Maxwell Crozier (TBL D)
    Zachary Bolduc (MTL RW)        vs  Zack Bolduc (MTL LW)
    Maksim Tsyplakov (NJD RW)      vs  Maxim Tsyplakov (CGY RW)
    Mats Zuccarello Aasen (MIN RW) vs  Mats Zuccarello (LAK RW)

Name-by-name matching cannot bridge those, so each man has an NHL-keyed row
carrying his NHL-sourced stats and an ESPN-keyed row carrying his roster,
market and ESPN stats. The cost is visible on the page: time on ice comes from
the nhl-source rows (ESPN's dictionary has no skater TOI at all), so all five
show a blank TOI while 874 of 1072 other cards have one -- Zack Bolduc with 78
games played and no ice time.

Merging is destructive and the decision "these two are one man" is a human one,
so nothing here runs automatically. `split_candidates()` reports; `merge_players
()` acts on an explicit pair, and `scripts/merge_players.py` is the CLI.
"""

from dataclasses import dataclass
from difflib import SequenceMatcher

from sqlalchemy import select

from store.models import (AdvancedStat, DraftPick, EdgeStat, EspnMarket,
                          EspnRoster, GoalieStat, Injury, LineDeployment,
                          NhlStat, Player)

# Every spoke keyed on players.player_id, with the rest of its uniqueness key.
# A merge has to repoint each one, and two rows that would collide on that key
# are the same measurement reached from both sides -- the keeper's wins.
SPOKES = (
    (NhlStat, ("season", "split", "source", "as_of_date")),
    (GoalieStat, ("season", "split", "source", "as_of_date")),
    (AdvancedStat, ("season", "source", "situation", "as_of_date")),
    (EdgeStat, ("season", "metric", "as_of_date")),
    (EspnRoster, ("league_id", "season", "as_of_date")),
    (EspnMarket, ("league_id", "season", "as_of_date")),
    (LineDeployment, ("as_of_date",)),
    (Injury, ("as_of_date",)),
    (DraftPick, None),          # keyed on the league's pick, not the player
)


# Name similarity above which two rows are PROPOSED as one human.
#
# Chosen from where the live DB actually separates, which is not where it first
# looks like it does. Every nhl-only row against its closest espn-only name,
# 2026-10-15:
#
#     0.903  Maksim Tsyplakov        -> Maxim Tsyplakov        same man
#     0.846  Max Crozier             -> Maxwell Crozier        same man
#     0.846  Danil Zhilkin           -> Danny Zhilkin          same man
#     0.833  Mats Zuccarello Aasen   -> Mats Zuccarello        same man
#     0.800  Zachary Bolduc          -> Zack Bolduc            same man
#     0.788  Freddy Gaudreau         -> Frederick Gaudreau     same man
#     0.783  Thomas Novak            -> Tommy Novak            same man
#     0.783  Samuel Blais            -> Sammy Blais            same man
#     0.611  Anthony-John (AJ) Greer -> Anthony Greco          DIFFERENT men
#
# A threshold of 0.80 looks clean and is not: it cuts three real pairs, because
# a shortened first name (Freddy/Frederick, Tommy/Thomas, Sammy/Samuel) costs
# more ratio than a respelled one. The only real gap is 0.783 -> 0.611, so the
# cut goes at 0.70 and every one of the eight is proposed.
#
# A proposal threshold, never an auto-merge threshold -- 0.611 is a reminder
# that two men can share a club, a position and most of a surname.
SIMILARITY = 0.70


@dataclass
class SplitCandidate:
    keep: Player        # the espn-keyed row, which carries roster and market
    drop: Player        # the nhl-keyed orphan, which carries only stats
    similarity: float


@dataclass
class MergeReport:
    keep_id: int
    drop_id: int
    moved: dict          # table -> rows repointed
    collided: dict       # table -> rows dropped because the keeper had one
    learned: tuple       # crosswalk ids copied onto the keeper

    @property
    def total_moved(self) -> int:
        return sum(self.moved.values())


def _group(position: str | None) -> str | None:
    """F / D / G. Imported lazily: engine imports store, not the other way."""
    from engine.roster import group_for
    return group_for(position)


def _stat_seasons(session, player_id: int, source: str) -> set:
    """Seasons this player has a season-total line from one source."""
    out = set()
    for model in (NhlStat, GoalieStat):
        out |= {season for (season,) in session.execute(
            select(model.season).where(model.player_id == player_id,
                                       model.source == source,
                                       model.split == "total"))}
    return out


def split_candidates(session, *, threshold: float = SIMILARITY) -> list:
    """Pairs that look like one human split across two rows.

    Three tests, and the THIRD is the one that carries the weight:

    1. similar names -- Danil/Danny, Max/Maxwell, Zachary/Zack. This is why the
       mapper's exact-name step could not bridge them in the first place.
    2. the same position GROUP, and both skaters or both goalies. Group, not
       exact position: the two sources disagree about which wing a man plays
       often enough to matter -- Bolduc is LW on ESPN and RW on the NHL side,
       and exact matching silently refused him. Forward/defence/goalie is the
       distinction that is never in doubt, and it is the same grouping the
       lineup itself uses (engine.roster.group_for: slot 3 takes any forward).
    3. the ESPN-keyed row and the NHL-keyed row both carry a season line for
       the SAME SEASON. That is not corroboration, it is the definition: a
       split is one man's production filed under two ids, so the two rows
       necessarily overlap in time. Two different men do not.

    Name similarity alone was the original rule and it broke the moment the
    pool grew. Calibrated against the 9 nhl-only players the DB held on
    2026-10-15, 0.70 was clean. After the five-season backfill on 2026-11-11
    added several hundred retirees it returned 51 pairs, nearly all nonsense --
    Jakub Dvorak against Jakub Voracek, Carey Terrance against Carey Price,
    Michael Hage against Michael Stone. A threshold tuned on a small pool
    silently becomes wrong when the pool grows; the shared-season test does
    not, because it is about the data rather than the spelling.

    With all three: 51 -> 8, every one real, and it found a pair the loose rule
    had buried (Matt Dumba / Mathew Dumba).

    This proposes; a human decides. scripts/merge_players.py reports by default.
    """
    espn_only = session.scalars(select(Player).where(
        Player.espn_id.is_not(None), Player.nhl_id.is_(None))).all()
    nhl_only = session.scalars(select(Player).where(
        Player.nhl_id.is_not(None), Player.espn_id.is_(None))).all()

    pairs = []
    for n in nhl_only:
        nhl_seasons = _stat_seasons(session, n.player_id, "nhl")
        if not nhl_seasons:
            # A prospect or retiree the NHL lists with no season line of his
            # own cannot be shown to be anyone. Strictly an OPTIMISATION -- the
            # shared-season test below reaches the same verdict, since an empty
            # set intersects to empty -- but it skips the whole inner loop for
            # the several hundred stat-less rows the backfill added.
            continue
        best, score = None, 0.0
        for e in espn_only:
            if bool(e.is_goalie) != bool(n.is_goalie):
                continue
            if _group(e.primary_position) != _group(n.primary_position):
                continue
            ratio = SequenceMatcher(
                None, n.normalized_name, e.normalized_name).ratio()
            if ratio <= score:
                continue
            if not (_stat_seasons(session, e.player_id, "espn") & nhl_seasons):
                continue
            best, score = e, ratio
        if best is not None and score >= threshold:
            pairs.append(SplitCandidate(keep=best, drop=n, similarity=score))
    return sorted(pairs, key=lambda c: -c.similarity)


def merge_players(session, *, keep: int, drop: int) -> MergeReport:
    """Move every spoke row from `drop` onto `keep`, then delete `drop`.

    `keep` is the row that survives, so it should be the one other things
    already point at -- in practice the espn-keyed row, which carries the
    roster, market and draft history, while the nhl-keyed orphan carries only
    stats.

    natural_key is NOT merged or rewritten: Correction 10 makes it immutable
    because persisted derived artifacts reference it. The dropped row's key
    simply goes away with it.
    """
    if keep == drop:
        raise ValueError("keep and drop are the same player_id")
    keeper = session.get(Player, keep)
    doomed = session.get(Player, drop)
    if keeper is None or doomed is None:
        raise ValueError(f"no such player: {keep if keeper is None else drop}")

    moved, collided = {}, {}
    for model, rest in SPOKES:
        rows = session.scalars(
            select(model).filter_by(player_id=drop)).all()
        for row in rows:
            clash = None
            if rest is not None:
                keys = {field: getattr(row, field) for field in rest}
                clash = session.scalars(select(model).filter_by(
                    player_id=keep, **keys)).first()
            if clash is not None:
                # The same measurement reached from both sides. Keeping both
                # would break the uniqueness key; the keeper's row wins.
                session.delete(row)
                collided[model.__tablename__] = collided.get(
                    model.__tablename__, 0) + 1
            else:
                row.player_id = keep
                moved[model.__tablename__] = moved.get(
                    model.__tablename__, 0) + 1
        session.flush()

    # Fold the crosswalk: the whole point is that the survivor ends up carrying
    # both source ids. Only fills a slot the keeper has left empty -- a keeper
    # that already has an id of its own keeps it, and the merge is then only
    # about the rows.
    learned = []
    for field in ("espn_id", "nhl_id"):
        theirs = getattr(doomed, field)
        if theirs is not None and getattr(keeper, field) is None:
            setattr(doomed, field, None)    # release the unique index first
            session.flush()
            setattr(keeper, field, theirs)
            learned.append((field, theirs))

    session.delete(doomed)
    session.flush()
    return MergeReport(keep_id=keep, drop_id=drop, moved=moved,
                       collided=collided, learned=tuple(learned))
