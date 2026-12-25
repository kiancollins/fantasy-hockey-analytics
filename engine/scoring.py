"""Raw stats -> fantasy points, under a specific league's own scoring (§7.3).

This is the number every surface is really asking for. "Avg fpts" on a roster
card, a player's position rank, whether a waiver pickup is an upgrade, what a
trade costs -- all of it is this conversion, and none of it existed before.

The conversion is verifiable rather than asserted: ESPN ships its OWN computed
season total for every player (`appliedTotal` on the actuals block), so our
arithmetic can be reconciled against theirs player by player instead of trusted.
tests/test_scoring.py does exactly that across the whole fixture.

Two leagues, two vectors: dynasty and redraft score differently, so a player is
worth different points in each and every function here takes the vector rather
than reaching for a global.
"""

from __future__ import annotations

import json
from collections.abc import Mapping

from sqlalchemy import select

from store.models import LeagueSettings
from store.stat_dictionary import canonical_column


class ScoringCollision(ValueError):
    """Two scored stat ids resolve to the same column.

    ESPN's dictionary has genuine duplicates -- statIds 30 and 34 are both
    games played -- and a league that scored both would have its column read
    twice, silently inflating every total. Both are worth 0.0 in our leagues,
    so this has never fired, but it is exactly the kind of thing that would
    produce plausible-looking numbers if it ever did.
    """


def scoring_vector(session, *, league_id: int, season: int) -> dict[str, float]:
    """The {statId: points} vector this league scores, from ingested settings.

    Never a hardcoded constant: the two leagues differ, and a commissioner can
    change scoring between seasons. Raises if the settings row is missing --
    silently scoring everything zero would make every surface read "nobody is
    worth anything" rather than fail.
    """
    row = session.scalars(
        select(LeagueSettings).filter_by(league_id=league_id, season=season)
    ).first()
    if row is None:
        raise LookupError(
            f"no league_settings for league {league_id} season {season} — "
            f"run `python -m scripts.ingest --sources espn` first")
    return {k: float(v) for k, v in json.loads(row.scoring_json).items()}


def scored_columns(vector: Mapping[str, float], *,
                   player_type: str) -> list[tuple[str, str, float]]:
    """(stat_id, column, points) for every stat that actually carries points.

    Entries worth 0.0 are dropped -- they are the majority of the vector, and
    carrying them means reading a column per player to multiply it by nothing.
    A scored stat id we cannot resolve to a column is skipped rather than
    guessed; store.stat_dictionary returns None instead of inventing a mapping,
    and that judgement is the whole reason it exists.
    """
    out: list[tuple[str, str, float]] = []
    seen: dict[str, str] = {}
    for stat_id, points in vector.items():
        if not points:
            continue
        column = canonical_column(stat_id, player_type)
        if column is None:
            continue
        if column in seen:
            raise ScoringCollision(
                f"statIds {seen[column]} and {stat_id} both score to column "
                f"{column!r} for {player_type}s — reading it twice would "
                f"inflate every total")
        seen[column] = stat_id
        out.append((stat_id, column, points))
    return out


def points_from_stats(stats: Mapping[str, float],
                      vector: Mapping[str, float]) -> float:
    """Fantasy points from a RAW ESPN {statId: value} map.

    This is the form ESPN's payload uses, so it is the form that can be
    reconciled directly against `appliedTotal`.
    """
    return sum(float(stats.get(stat_id) or 0.0) * points
               for stat_id, points in vector.items() if points)


def points_from_row(row, vector: Mapping[str, float], *,
                    player_type: str) -> float:
    """Fantasy points from a stored NhlStat / GoalieStat row.

    A column that is NULL contributes nothing rather than raising: early in a
    season, and in the narrow windows, plenty of stats are genuinely absent and
    that is not the same as an error.
    """
    return sum(float(getattr(row, column, None) or 0.0) * points
               for _stat_id, column, points in scored_columns(
                   vector, player_type=player_type))


def per_game(points: float, games_played: int | None) -> float | None:
    """Fantasy points per game -- the number ESPN shows on a player card, and
    the one the dashboard's roster cards use.

    None when no games have been played. NOT 0.0: a player who has not played
    is not a player who plays badly, and averaging him at zero would sort him
    beneath everyone rather than out of the comparison.
    """
    if not games_played:
        return None
    return points / games_played
