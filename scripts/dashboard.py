"""Emit the dashboard's data as JSON, one file per league.

    python -m scripts.dashboard                      # every league -> build/dashboard-<key>.json
    python -m scripts.dashboard --league redraft     # just one

Runs entirely off what is already in the database, so it needs no network.
Re-run it after `scripts.ingest` to refresh the page.
"""

import argparse
import gzip
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from engine import edge as edge_engine
from engine import league as league_engine
from engine import matchup as matchup_engine
from engine import roster
from league_settings import LAST_COMPLETE_SEASON, LEAGUES, SEASON
from store.db import SessionLocal
from store.models import LeagueSettings, NhlSchedule, Team
from store import raw
from store.identity import hockey_day


def _schedule_by_team(session, season: int) -> dict[str, list[dict]]:
    """Every regular-season game per NHL team, soonest first.

    Keyed by tricode because that is what a player carries. A game appears
    under BOTH teams, each seeing the other as the opponent. Preseason games
    share the season in nhl_schedule and are left out here by game id.
    """
    out: dict[str, list[dict]] = defaultdict(list)
    lo, hi = matchup_engine._regular_season_ids(season)
    games = session.scalars(
        select(NhlSchedule).filter_by(season=season).where(
            NhlSchedule.game_id >= lo, NhlSchedule.game_id < hi).order_by(
            NhlSchedule.game_date)).all()
    for game in games:
        for side, opponent in ((game.home_tricode, game.away_tricode),
                               (game.away_tricode, game.home_tricode)):
            if not side:
                continue
            out[side].append({
                "date": str(game.game_date),
                "opponent": opponent,
                "home": side == game.home_tricode,
                "game_id": game.game_id,
            })
    return dict(out)


def _weeks(session, period: int) -> dict | None:
    opener = matchup_engine.opening_night(session, SEASON)
    if opener is None:
        return None
    out = {}
    for key, p in (("this", period), ("next", period + 1)):
        start, end = matchup_engine.week_dates(opener, p)
        out[key] = {"period": p, "start": start.isoformat(), "end": end.isoformat()}
    return out


def _projected_per_game(cards: list[dict]) -> None:
    """What one game is worth to each player, for the schedule panel: his
    per-game value (our average, else ESPN's projection) and for a goalie
    that times his chance of starting -- the Matchup page's own number."""
    for card in cards:
        v = matchup_engine.expected(card)
        card["proj_game"] = round(v, 2) if v is not None else None


# The card fields that depend on WHICH season's stats are shown. Each card
# carries them per season under `by_season`, and the page's season toggle
# copies one set onto the card; nothing else on the card changes with it.
SEASON_FIELDS = ("fpts_per_game", "fpts_total", "games_played", "position_rank",
                 "position_count", "start_group", "start_rank", "start_pool",
                 "starters", "tier", "qualified", "toi_seconds", "atoi_seconds",
                 "games_started", "stat_line", "basis", "proj_games", "pts_last_week")


def next_matches(session, league_id: int, current_period: int) -> dict[int, tuple]:
    """team_id -> (next week's opponent name, is_bye), for the League page's
    "Next match" column. NEXT week -- the current week is the matchup already
    under way (the column used to show it). A team in a bye week is
    (None, True); a team past the last week of the schedule has no entry --
    no next match is not a bye."""
    # A bye is read off the matchup (no away team), never off a missing name:
    # an opponent whose name we lack is still an opponent.
    out: dict[int, tuple] = {}
    for game in league_engine.matchups(session, league_id=league_id, season=SEASON,
                                       period=current_period + 1):
        home, away = game["home"], game["away"]
        if away is None:
            out[home["team_id"]] = (None, True)
            continue
        out[home["team_id"]] = (away["name"], False)
        out[away["team_id"]] = (home["name"], False)
    return out


def captured_at(session, league_key: str, season: int) -> str | None:
    """When this league's data was last captured from ESPN (UTC, ISO), read
    off the newest landed roster payload for the season. This, not when the
    JSON was built, is how fresh the page is: rebuilding stale data does not
    make it current."""
    landed = raw.latest(session, "espn", f"{league_key}/mRoster", params={"season": season})
    if landed is None or landed.fetched_at is None:
        return None
    return landed.fetched_at.replace(microsecond=0).isoformat() + "Z"


def _label(season: int) -> str:
    return f"{season - 1}-{str(season)[2:]}"


def _season_view(card: dict | None, position: str) -> dict:
    """A card's season-dependent fields, or the empty set for a season he has
    no line in (absent, not zero)."""
    if card is not None:
        return {f: card[f] for f in SEASON_FIELDS}
    out = {f: None for f in SEASON_FIELDS}
    out.update(tier="none", qualified=False, stat_line=[],
               start_group=roster.group_for(position))
    return out


def _attach_seasons(cards: list[dict], alt: dict[int, dict], base_key: str,
                    alt_key: str) -> None:
    for c in cards:
        c["by_season"] = {base_key: _season_view(c, c["position"]),
                          alt_key: _season_view(alt.get(c["player_id"]), c["position"])}


def _slim_stat_lines(cards: list[dict]) -> dict[str, list[dict]]:
    """Move each stat's label and weight out of the cards into one table.

    They are identical for every player of a type, and repeating them on 800
    free-agent cards (and per season) more than doubles the file. Returns the
    definitions, keyed by player type, in the league's order.
    """
    defs: dict[str, list[dict]] = {}
    for card in cards:
        kind = "goalie" if card["position"] == "G" else "skater"
        for view in card["by_season"].values():
            if kind not in defs and view["stat_line"]:
                defs[kind] = [{"column": r["column"], "label": r["label"],
                               "weight": r["weight"]} for r in view["stat_line"]]
            view["stat_line"] = {r["column"]: [r["total"], r["per_game"],
                                               r["fpts_per_game"]]
                                 for r in view["stat_line"]}
        # The page copies the selected season onto the card; the top-level
        # copy would only duplicate one of them.
        for f in SEASON_FIELDS:
            card.pop(f, None)
    return defs


def my_team(session, league_key: str, season: int) -> int | None:
    """Your team in a league: the one whose owners include the SWID in .env.

    Read off the newest landed mTeam payload for that league and season -- the
    same payload currentMatchupPeriod comes from. Verified 2026-09-27: dynasty
    resolves to 10 (matching MY_TEAM_ID) and redraft to 11, so no per-league
    team id has to be configured by hand.
    """
    import os
    swid = (os.environ.get("SWID") or "").strip().upper()
    landed = raw.latest(session, "espn", f"{league_key}/mTeam", params={"season": season})
    if not swid or landed is None:
        return None
    data = json.loads(gzip.open(raw.DATA_ROOT / landed.file_path).read())
    for team in data.get("teams") or []:
        if swid in [o.upper() for o in team.get("owners") or []]:
            return team["id"]
    return None


def _league_name(session, league) -> str:
    row = session.scalars(select(LeagueSettings).filter_by(
        league_id=league.league_id, season=SEASON)).first()
    return row.name if row else league.name


def build(team_id: int, league_key: str = "dynasty") -> dict:
    session = SessionLocal()
    league = LEAGUES[league_key]

    settings = session.scalars(select(LeagueSettings).filter_by(
        league_id=league.league_id, season=SEASON)).first()
    if settings is None:
        raise SystemExit(
            f"no league_settings for {league_key} season {SEASON} — "
            f"run `python -m scripts.ingest --sources espn` first")

    # Every average comes from LAST_COMPLETE_SEASON until 2026-27 has games.
    # When Fpts/game moves to the season being played, the player screen's
    # "2025-26 total fpts" tile must keep reading last season's total -- Kian
    # asked for it to stay pinned -- so that switch needs a separate total
    # season, not just a new stats_season.
    page = roster.team_page(session, league_id=league.league_id, season=SEASON,
                            team_id=team_id, stats_season=LAST_COMPLETE_SEASON)

    # The Scouting tab: every free agent, as the same card the team page uses,
    # so the two sides of a comparison are described identically.
    market = roster.market_page(session, league_id=league.league_id,
                                season=SEASON, stats_season=LAST_COMPLETE_SEASON)

    league_page = league_engine.league_page(session, league_id=league.league_id,
                                            season=SEASON)
    # Which matchup period we are in is a live value ESPN reports on the team
    # view; it is not in league_settings and changes weekly, so it is read from
    # the newest landed payload rather than stored.
    current_period = 1
    landed = raw.latest(session, "espn", f"{league.key}/mTeam",
                        params={"season": SEASON})
    if landed is not None:
        status = json.loads(
            gzip.open(raw.DATA_ROOT / landed.file_path).read()).get("status") or {}
        current_period = status.get("currentMatchupPeriod") or 1
    league_page["current_period"] = current_period
    league_page["matchups"] = league_engine.matchups(
        session, league_id=league.league_id, season=SEASON,
        period=current_period)
    nxt = next_matches(session, league.league_id, current_period)
    for row in league_page["standings"]:
        row["next_opponent"], row["next_bye"] = nxt.get(row["team_id"], (None, False))

    # The Matchup tab: this week, both sides, night by night.
    matchup = matchup_engine.matchup_page(
        session, league_id=league.league_id, season=SEASON, team_id=team_id,
        period=current_period, stats_season=LAST_COMPLETE_SEASON,
        today=hockey_day())

    league_page["draft"] = league_engine.draft_board(
        session, league_id=league.league_id, season=SEASON)
    league_page["playoffs"] = league_engine.playoff_bracket(
        session, league_id=league.league_id, season=SEASON)

    # Every other team's roster too, so the League tab can open any of them in
    # the same view as your own. Your own is already built above.
    teams = {team_id: {"groups": page["groups"]}}
    for row in league_page["standings"]:
        if row["team_id"] == team_id:
            continue
        other = roster.team_page(session, league_id=league.league_id,
                                 season=SEASON, team_id=row["team_id"],
                                 stats_season=LAST_COMPLETE_SEASON)
        teams[row["team_id"]] = {"groups": other["groups"]}

    # The same pages again on the season being played, for the season toggle.
    # Projections (proj_game, the matchup) stay on the base season either way.
    base_key, alt_key = str(LAST_COMPLETE_SEASON), str(SEASON)
    alt_pages = {row["team_id"]: roster.team_page(
        session, league_id=league.league_id, season=SEASON, team_id=row["team_id"],
        stats_season=SEASON) for row in league_page["standings"]}
    alt_market = roster.market_page(session, league_id=league.league_id,
                                    season=SEASON, stats_season=SEASON)
    alt = {c["player_id"]: c for pg in alt_pages.values()
           for g in pg["groups"].values() for c in g}
    alt.update({c["player_id"]: c for c in alt_market["free_agents"]})
    alt_meta = next(iter(alt_pages.values()), None) or alt_market

    cards = ([c for t in teams.values() for g in t["groups"].values() for c in g]
             + market["free_agents"] + matchup.get("extra_cards", []))
    _projected_per_game(cards)
    _attach_seasons(cards, alt, base_key, alt_key)
    # A free agent with games THIS season but no average last season is not in
    # the base list at all; he joins it with an empty base season.
    known = {c["player_id"] for c in cards}
    for c in alt_market["free_agents"]:
        if c["player_id"] in known:
            continue
        c["by_season"] = {base_key: _season_view(None, c["position"]),
                          alt_key: _season_view(c, c["position"])}
        c.update(c["by_season"][base_key])      # project off the base season
        _projected_per_game([c])
        market["free_agents"].append(c)
        cards.append(c)
    # The matchup's Per gm column follows the toggle too; its projections don't.
    for side in [matchup.get("me"), matchup.get("opponent")] + [
            x for g in matchup.get("other_games", []) for x in (g["home"], g["away"])]:
        for p in (side or {}).get("players", []):
            hit = alt.get(p["player_id"])
            p["per_game_alt"] = hit["fpts_per_game"] if hit else None
    alt_gp = max((c["games_played"] or 0 for c in alt.values()), default=0)
    stat_defs = _slim_stat_lines(cards)

    return {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        # For the page's freshness badge.
        "captured_at": captured_at(session, league_key, SEASON),
        "season": SEASON,
        "season_label": f"{SEASON - 1}-{str(SEASON)[2:]}",
        "stats_season": LAST_COMPLETE_SEASON,
        # Every average on the page comes from this season, and it is NOT the
        # one being played. Saying so on the page is the difference between a
        # number you can act on and one that quietly misleads.
        "stats_label": f"{LAST_COMPLETE_SEASON - 1}-{str(LAST_COMPLETE_SEASON)[2:]}",
        "league": {"id": league.league_id, "name": settings.name,
                   "teams": settings.team_count, "key": league_key},
        "team": {"id": team_id},
        # Every league, for the switcher at the top of the page. Each league's
        # data lives in its own file, dashboard-<key>.json.
        "leagues": [{"key": lg.key, "name": _league_name(session, lg)}
                    for lg in LEAGUES.values()],
        "as_of": page["as_of"],
        "league_page": league_page,
        "groups": page["groups"],
        # Keyed by ESPN team id; your own team's entry is the same object as
        # "groups", so it is serialised twice but never diverges.
        "teams": teams,
        "matchup": matchup,
        "today": hockey_day().isoformat(),
        "free_agents": market["free_agents"],
        # [total, per game, fpts per game] per column, labelled by stat_defs.
        "stat_defs": stat_defs,
        # Labels and kinds for each card's `edge` values, in their order.
        "edge_defs": edge_engine.defs(),
        # The season toggle: each season's label and the cutoffs its colours
        # and ranks come from. Opens on last season until this one's leaders
        # have played 20 games (the owner's call, 2026-10-02).
        "seasons": {
            base_key: {"label": _label(LAST_COMPLETE_SEASON), "cutoffs": page.get("cutoffs", {}),
                       "starters": page.get("starters", {}), "min_games": page.get("min_games")},
            alt_key: {"label": _label(SEASON), "cutoffs": alt_meta.get("cutoffs", {}),
                      "starters": alt_meta.get("starters", {}),
                      "min_games": alt_meta.get("min_games")},
        },
        "default_season": alt_key if alt_gp >= roster.MIN_GAMES_FOR_POOL else base_key,
        "cutoffs": page.get("cutoffs", {}),
        "starters": page.get("starters", {}),
        "min_games": page.get("min_games"),
        "schedule": _schedule_by_team(session, SEASON),
        # The fantasy weeks the schedule panel splits into: this matchup week
        # and the next, by the same rule as the Matchup page.
        "weeks": _weeks(session, current_period),
        "team_names": {t.tricode: t.full_name
                       for t in session.scalars(select(Team))},
    }


def _warnings(data: dict) -> None:
    # A rebuilt database under a season that has not been played has NO stats,
    # and every average on the page silently reads "—". That looks like a
    # deliberate empty state rather than a missing ingest, so say so here.
    cards = [c for group in data["groups"].values() for c in group]
    base = str(data["stats_season"])
    if cards and not any(c["by_season"][base]["fpts_per_game"] is not None for c in cards):
        print(f"  WARNING: no {data['stats_label']} stats in the database, so "
              f"every average will be blank.\n"
              f"  Run: python -m scripts.ingest --sources espn,nhl --season "
              f"{data['stats_season']}", file=sys.stderr)
    if cards and not any(c["forward_line"] or c["defense_pair"] for c in cards):
        print("  WARNING: no line deployments captured. "
              "Run: python -m scripts.ingest --sources dailyfaceoff",
              file=sys.stderr)
    m = data.get("matchup") or {}
    if m.get("error"):
        print(f"  WARNING: matchup page empty: {m['error']}", file=sys.stderr)
    elif m.get("schedule_through") and m["schedule_through"] < m["end"]:
        print(f"  WARNING: the NHL schedule we hold ends {m['schedule_through']}, "
              f"before this matchup week does ({m['end']}), so its games are "
              f"undercounted. Run: python -m scripts.ingest --sources nhl",
              file=sys.stderr)


def main() -> int:
    from dotenv import load_dotenv
    load_dotenv()
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--league", default="all", choices=["all", *sorted(LEAGUES)])
    ap.add_argument("--team", type=int,
                    help="override your team id (only with a single --league); "
                         "by default it is found from the SWID in .env")
    ap.add_argument("--out-dir", default="build")
    args = ap.parse_args()
    keys = sorted(LEAGUES) if args.league == "all" else [args.league]
    if args.team is not None and len(keys) > 1:
        ap.error("--team only makes sense with a single --league")

    session = SessionLocal()
    for key in keys:
        team_id = args.team or my_team(session, key, SEASON)
        if team_id is None:
            print(f"  ERROR: could not find your team in {key}: no SWID in .env, "
                  f"or no {key}/mTeam capture for {SEASON}. Pass --team.",
                  file=sys.stderr)
            return 1
        data = build(team_id, key)
        print(f"{key}: team {team_id}", file=sys.stderr)
        _warnings(data)
        out = Path(args.out_dir) / f"dashboard-{key}.json"
        out.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        counts = {k: len(v) for k, v in data["groups"].items() if v}
        counts["free_agents"] = len(data["free_agents"])
        print(f"  wrote {out} ({out.stat().st_size:,} bytes) {counts}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
