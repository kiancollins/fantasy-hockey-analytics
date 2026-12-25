"""Shared, NON-SECRET league config — safe to commit, identical for everyone.

These describe the leagues themselves, not any individual's login. Personal
auth cookies (ESPN_S2 / SWID) and MY_TEAM_ID live in .env and are never
committed.

Team counts are deliberately absent. The dynasty league expands 9 -> 10 teams
in 2027 (spec §7.4), so replacement level is keyed on (league, season) and the
count is read from the ingested `league_settings` table — never from here.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class LeagueRef:
    """Stable identity for one ESPN league. Season-varying facts live in the DB."""

    key: str          # short slug used in CLI args and file paths
    league_id: int    # ESPN's league id, from the league URL
    name: str         # display name, as ESPN returns it
    is_keeper: bool   # dynasty keeps 8 of 21; redraft keeps none


LEAGUES: dict[str, LeagueRef] = {
    "dynasty": LeagueRef(
        key="dynasty",
        league_id=1408458224,
        name="Steves Fantasy Island Keeper",
        is_keeper=True,
    ),
    "redraft": LeagueRef(
        key="redraft",
        league_id=781698385,
        name="Steve's Fantasy Island ReDraft",
        is_keeper=False,
    ),
}

# The year the season ENDS. 2025-26 season = 2026.
#
# SEASON is the season being PLAYED: which ESPN league-year to capture rosters,
# ownership, ADP and settings from. It moved to 2027 on 2026-09-23, once the
# 2026-27 leagues went live and drafted -- until then every daily capture was
# re-archiving a finished season, which is why the payloads had gone
# byte-identical day to day.
SEASON = 2027

# The most recent season with a COMPLETE stat record. Not the same thing as
# SEASON, and conflating them is a trap: between the leagues going live and
# opening night, SEASON has no games in it at all. Anything that needs real
# stats -- the §9 reconciliation gate, valuation history, a backfill -- pins
# this instead, so it keeps checking real numbers rather than going green (or
# red) on an empty season.
#
# It advances only when a season finishes, NOT when SEASON does.
LAST_COMPLETE_SEASON = 2026

_BY_ID = {lg.league_id: lg for lg in LEAGUES.values()}


def league_by_id(league_id: int) -> LeagueRef:
    """Look up a league by its ESPN id. Raises KeyError if unknown."""
    try:
        return _BY_ID[league_id]
    except KeyError:
        known = ", ".join(str(i) for i in _BY_ID)
        raise KeyError(f"Unknown league_id {league_id}. Known: {known}") from None
