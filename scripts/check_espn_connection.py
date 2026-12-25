"""ESPN Fantasy Hockey — connection test.

First milestone: prove we can authenticate against the private league and pull
real data. Prints league info, teams + records, standings, and one full roster
so we can see the actual shape of the player objects (which will inform the
`players` lookup table later).

Run:
    .venv/Scripts/python.exe -m scripts.check_espn_connection
"""

import sys

from espn_api.hockey import League

import config


def owner_name(team) -> str:
    """ESPN owners come back as a list of dicts; pull a readable display name."""
    owners = getattr(team, "owners", None) or []
    if owners and isinstance(owners[0], dict):
        first = owners[0].get("firstName", "").strip()
        last = owners[0].get("lastName", "").strip()
        display = (first + " " + last).strip()
        return display or owners[0].get("displayName", "Unknown")
    if owners:
        return str(owners[0])
    return "Unknown"


def record(team) -> str:
    # In ESPN hockey, "ties" is the OTL/tie bucket depending on league settings.
    wins = getattr(team, "wins", "?")
    losses = getattr(team, "losses", "?")
    ties = getattr(team, "ties", 0)
    return f"{wins}-{losses}-{ties}"


def main() -> int:
    dynasty_id = config.LEAGUES["dynasty"].league_id
    print(f"Connecting to league {dynasty_id}, season {config.SEASON} ...\n")

    try:
        league = League(
            league_id=dynasty_id,
            year=config.SEASON,
            espn_s2=config.ESPN_S2,
            swid=config.SWID,
        )
    except Exception as exc:  # noqa: BLE001 — we want a friendly catch-all here
        msg = str(exc).lower()
        print("ERROR: could not connect to the league.\n")
        if "401" in msg or "unauthorized" in msg or "cookie" in msg:
            print(
                "  Looks like an auth problem. Your espn_s2 / SWID cookies are\n"
                "  probably expired or copied wrong. Re-copy them from DevTools\n"
                "  (see README.md) and update .env. Keep the { } braces on SWID."
            )
        elif "404" in msg or "not found" in msg:
            print(
                "  League/season not found. Check league_settings.LEAGUES, and try SEASON=2025\n"
                "  if 2026 doesn't exist yet for your league."
            )
        else:
            print(f"  Raw error: {exc}")
        return 1

    # --- League summary -----------------------------------------------------
    name = getattr(getattr(league, "settings", None), "name", "(unknown)")
    print("=" * 60)
    print(f"LEAGUE: {name}")
    print(f"Season: {config.SEASON}   Teams: {len(league.teams)}")
    print("=" * 60)

    # --- Teams + records ----------------------------------------------------
    print("\nTEAMS  (name | owner | W-L-T | playoff seed)")
    print("-" * 60)
    for team in league.teams:
        seed = getattr(team, "standing", "?")
        print(f"  {team.team_name:<28} {owner_name(team):<20} "
              f"{record(team):<10} seed:{seed}")

    # --- Standings ----------------------------------------------------------
    try:
        print("\nSTANDINGS")
        print("-" * 60)
        for i, team in enumerate(league.standings(), start=1):
            print(f"  {i:>2}. {team.team_name}  ({record(team)})")
    except Exception as exc:  # noqa: BLE001
        print(f"  (standings unavailable: {exc})")

    # --- One roster, plus a raw field dump of the first player --------------
    if league.teams:
        first_team = league.teams[0]
        print(f"\nROSTER — {first_team.team_name}")
        print("-" * 60)
        roster = getattr(first_team, "roster", []) or []
        for p in roster:
            pos = getattr(p, "position", None) or getattr(p, "lineupSlot", "?")
            pro = getattr(p, "proTeam", "?")
            print(f"  {getattr(p, 'name', '?'):<24} {pos:<6} {pro}")

        if roster:
            print("\nRAW FIELDS of first player (schema for the lookup table):")
            print("-" * 60)
            for key, val in vars(roster[0]).items():
                print(f"  {key}: {val!r}")

    print("\nOK — ESPN connection works end-to-end.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
