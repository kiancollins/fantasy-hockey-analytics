"""Resolve a source row to our canonical player_id (spec Blocker 9).

Priority order, exactly as the spec sets it out:
  1. numeric id where both sources expose one
  2. normalized_name + team + position
  3. the hand-maintained alias table for short forms
  4. fuzzy match above a similarity threshold — SURFACED FOR REVIEW, never
     auto-accepted

Anything that falls through is reported, not guessed. A missing player looks
identical to a player with no data, so silence is the actual failure mode.
"""

from dataclasses import dataclass
from difflib import SequenceMatcher

from sqlalchemy import select

from store.identity import player_natural_key
from store.models import ManualMapping, Player
from store.normalize import name_variants, normalize_name

# Below this, we do not even offer it for review.
FUZZY_THRESHOLD = 0.88

# MapResult.method values where player_id is None (see resolve() below --
# these are the only three). Task 13 splits ingestion callers' reporting on
# this set: 'ambiguous'/'fuzzy_review' means a candidate DOES exist but is
# not safe to auto-accept -- a human must resolve it, so the run fails.
# 'unmapped' (the remaining None-player_id method) means no candidate
# existed at all -- recorded, but must not fail the run (see
# ingestion.runner's module docstring for why only a caller with
# create_missing=False can ever reach this case).
NEEDS_REVIEW_METHODS = frozenset({"ambiguous", "fuzzy_review"})


@dataclass(frozen=True)
class SourceRow:
    """One player as some source describes them."""

    source: str                 # 'espn' | 'nhl' | 'dailyfaceoff'
    source_id: int | None
    full_name: str
    team_tricode: str | None
    position: str | None
    is_goalie: bool = False


@dataclass(frozen=True)
class MapResult:
    player_id: int | None
    # nhl_id|espn_id|name_team_pos|alias|fuzzy_review|created|unmapped
    # plus the manual-verdict methods (Priority 0): manual|manual_distinct|ignored
    method: str
    needs_review: bool = False


def _id_column(source: str):
    return Player.nhl_id if source == "nhl" else Player.espn_id


def _by_source_id(session, row: SourceRow) -> Player | None:
    if row.source_id is None or row.source not in ("nhl", "espn"):
        return None
    col = _id_column(row.source)
    return session.scalars(select(Player).where(col == row.source_id)).first()


def _manual_verdict(session, row: SourceRow) -> ManualMapping | None:
    """A human verdict recorded for this exact (source, source_id), if any."""
    if row.source_id is None:
        return None
    return session.scalars(
        select(ManualMapping).where(
            ManualMapping.source == row.source,
            ManualMapping.source_id == row.source_id,
        )
    ).first()


def _candidates_by_name(session, row: SourceRow) -> list[Player]:
    """Every player matching ANY normalized variant of this name.

    Excludes a candidate whose OWN source id is already confirmed to a
    DIFFERENT value than this row's. Without this, two distinct real players
    who share a name (e.g. two NHL players named "Sebastian Aho") silently
    collapse into one Player row whenever a source's rows carry no
    team/position to disambiguate on: the first "Sebastian Aho" row creates a
    Player and stamps its espn_id; the second — a DIFFERENT real person with
    a DIFFERENT espn_id — matches by name alone (len(candidates) == 1, so
    _narrow never gets a chance to look at team/position) and gets merged
    onto the first player's row. Verified live 2026-09-02: ESPN's own
    kona_player_info market view contains two distinct "Sebastian Aho"
    entries (plus "Ilya Solovyov", "Matt Murray", "Andrew Agozzino") with
    different ESPN player ids, and ingestion.espn.transform_market passes no
    team/position at all for market rows, which used to trigger exactly this
    silent merge -- surfacing later as a UNIQUE constraint violation when both
    rows tried to write the same (league, player, as_of_date) key. A
    same-source id mismatch is definitive: ids from one source are unique by
    construction, so this is never a false exclusion.
    """
    variants = name_variants(row.full_name)
    if not variants:
        return []
    candidates = list(
        session.scalars(select(Player).where(Player.normalized_name.in_(variants)))
    )
    if row.source_id is not None and row.source in ("nhl", "espn"):
        col_name = "nhl_id" if row.source == "nhl" else "espn_id"
        candidates = [
            c for c in candidates
            if getattr(c, col_name) is None or getattr(c, col_name) == row.source_id
        ]
    return candidates


def _narrow(candidates: list[Player], row: SourceRow) -> list[Player]:
    """Disambiguate duplicates on team, then position. Two Sebastian Ahos
    resolve here; a free agent with neither goes to review."""
    if len(candidates) <= 1:
        return candidates

    if row.team_tricode:
        by_team = [c for c in candidates if c.team_tricode == row.team_tricode]
        if len(by_team) == 1:
            return by_team
        if by_team:
            candidates = by_team
        else:
            # The stated team matches NONE of the name candidates. That's a
            # contradiction, not "team unknown" — do not let position-only
            # filtering fall back to the un-narrowed pool and manufacture a
            # false-confident match against the wrong player. Leave the full
            # candidate set intact so the caller lands on "ambiguous".
            return candidates

    if row.position:
        pos = row.position.strip().casefold()
        by_pos = [
            c for c in candidates
            if (c.primary_position or "").strip().casefold() == pos
        ]
        if len(by_pos) == 1:
            return by_pos

    return candidates


def _fuzzy_candidate(session, row: SourceRow) -> Player | None:
    """Closest name above the threshold, scoped to the team when we have one."""
    target = normalize_name(row.full_name)
    if not target:
        return None

    query = select(Player)
    if row.team_tricode:
        query = query.where(Player.team_tricode == row.team_tricode)

    best, best_score = None, 0.0
    for player in session.scalars(query):
        score = SequenceMatcher(None, target, player.normalized_name).ratio()
        if score > best_score:
            best, best_score = player, score

    return best if best_score >= FUZZY_THRESHOLD else None


def _create(session, row: SourceRow) -> Player:
    normalized = normalize_name(row.full_name)
    nhl_id = row.source_id if row.source == "nhl" else None
    espn_id = row.source_id if row.source == "espn" else None

    player = Player(
        full_name=row.full_name,
        normalized_name=normalized,
        team_tricode=row.team_tricode,
        primary_position=row.position,
        is_goalie=row.is_goalie,
        nhl_id=nhl_id,
        espn_id=espn_id,
        natural_key=player_natural_key(
            nhl_id=nhl_id,
            espn_id=espn_id,
            normalized_name=normalized,
            team_tricode=row.team_tricode,
            position=row.position,
        ),
    )
    session.add(player)
    session.flush()
    return player


def _learn_team(player: Player, row: SourceRow) -> None:
    """Follow a player to his new club.

    team_tricode was written once by _create() and never again, so a traded
    player kept his old club forever. On 2026-10-27 that was THIRTY players in
    one league -- Hellebuyck still on WPG a week after ESPN moved him to NJD,
    Marchenko still on CBJ, Perron still on DET.

    It is not cosmetic. The page reads a player's games as
    schedule[nhl_team], so a stale club means his schedule panel lists another
    team's fixtures and the matchup projection counts the wrong nights.

    Only ever SET from a row that states a club, never cleared: a market row
    for an unsigned player carries proTeamId 0, which decodes to None, and
    "ESPN did not say" must not erase what we know. In practice this changes a
    player only when he was matched by source id or a manual verdict -- a
    name+team match already agrees by construction.
    """
    if row.team_tricode and player.team_tricode != row.team_tricode:
        player.team_tricode = row.team_tricode


def _learn_source_id(player: Player, row: SourceRow) -> None:
    """Backfill the crosswalk when we matched on something other than the id.

    Deliberately does NOT touch natural_key — Correction 10 makes it immutable,
    because persisted derived artifacts reference it.
    """
    if row.source_id is None:
        return
    if row.source == "nhl" and player.nhl_id is None:
        player.nhl_id = row.source_id
    elif row.source == "espn" and player.espn_id is None:
        player.espn_id = row.source_id


def resolve(session, row: SourceRow, *, create_missing: bool = True) -> MapResult:
    """Map one source row to a player_id, or report why we could not."""
    # 0. a human verdict for this exact (source, source_id) — the manual-review
    #    queue's dequeue path (spec §5.2.1). Wins over everything else because
    #    it is the record of a human having looked at a case the mapper is
    #    right to refuse. Only three verdicts exist; each turns a standing
    #    needs_review red into a settled outcome:
    verdict = _manual_verdict(session, row)
    if verdict is not None:
        if verdict.verdict == "ignore":
            # A stale / duplicate source id. Not a player, not a failure.
            return MapResult(None, "ignored", needs_review=False)
        if verdict.verdict == "distinct":
            # Genuinely a different person the auto-mapper collapses onto a
            # namesake. Mint (or, on a later row this run, reuse) their row.
            existing = _by_source_id(session, row)
            if existing is not None:
                _learn_team(existing, row)
                return MapResult(existing.player_id, f"{row.source}_id")
            return MapResult(_create(session, row).player_id, "manual_distinct")
        if verdict.verdict == "same":
            # This id IS an already-identified player, named by a stable key.
            player = session.scalars(
                select(Player).where(Player.natural_key == verdict.target_natural_key)
            ).first()
            if player is not None:
                _learn_team(player, row)
                # Deliberately do NOT _learn_source_id: 'same' exists precisely
                # for a second id on a player whose crosswalk slot is already
                # taken by its canonical id — stamping this one would collide.
                return MapResult(player.player_id, "manual")
            raise ValueError(
                f"manual_mapping {row.source}:{row.source_id} -> "
                f"{verdict.target_natural_key!r} names a player that does not "
                f"exist. Fix the target_natural_key in store/manual_mappings.py."
            )
        raise ValueError(f"unknown manual verdict {verdict.verdict!r}")

    # 1. numeric id
    hit = _by_source_id(session, row)
    if hit is not None:
        _learn_team(hit, row)
        return MapResult(hit.player_id, f"{row.source}_id")

    # 2 + 3. name (including alias variants) narrowed by team/position
    candidates = _candidates_by_name(session, row)
    narrowed = _narrow(candidates, row)
    if len(narrowed) == 1:
        player = narrowed[0]
        _learn_source_id(player, row)
        _learn_team(player, row)
        exact = normalize_name(row.full_name) == player.normalized_name
        return MapResult(player.player_id, "name_team_pos" if exact else "alias")

    if len(narrowed) > 1:
        # Genuinely ambiguous — the manual-review queue, not a coin flip.
        return MapResult(None, "ambiguous", needs_review=True)

    # 4. fuzzy — surfaced, never auto-accepted
    if _fuzzy_candidate(session, row) is not None:
        return MapResult(None, "fuzzy_review", needs_review=True)

    if create_missing:
        return MapResult(_create(session, row).player_id, "created")

    # No candidate exists at all — unlike 'ambiguous'/'fuzzy_review', there is
    # no human review action that would resolve this today (see
    # NEEDS_REVIEW_METHODS above and ingestion.runner's module docstring):
    # needs_review=False so callers that consume this the obvious way
    # (`if result.needs_review`) land in the same no_counterpart bucket
    # ingestion.runner.record_unmapped and every ingestion call site already
    # route 'unmapped' to.
    return MapResult(None, "unmapped", needs_review=False)


def describe_unmapped(row: SourceRow) -> str:
    """One line for the unmapped-players report."""
    team = row.team_tricode or "?"
    pos = row.position or "?"
    ident = f"#{row.source_id}" if row.source_id is not None else "no-id"
    return f"{row.full_name} ({team}, {pos}) [{row.source} {ident}]"
