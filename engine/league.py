"""The league page: standings, this week's matchups, and the scoring rules.

Two things here are ours rather than ESPN's, because ESPN cannot answer them:

  last_week_rank  ESPN serves only the current standings. Where a team stood a
                  week ago comes from OUR earlier capture, and is None until we
                  have one -- an absent history, not a tie.
  playoff_line    the rank at which the table is cut. Read from the league's
                  own playoffTeamCount rather than assumed to be half.
"""

from __future__ import annotations

import json
from datetime import timedelta

from sqlalchemy import func, select

from store.models import (DraftPick, FantasyMatchup, FantasyTeam,
                          LeagueSettings, Player)
from store.stat_dictionary import lookup


def _latest(session, model, **filters):
    return session.scalars(
        select(func.max(model.as_of_date)).filter_by(**filters)).first()


def _rank_on(session, *, league_id: int, season: int, on_or_before) -> dict:
    """Every team's rank at the most recent capture at or before a date."""
    as_of = session.scalars(
        select(func.max(FantasyTeam.as_of_date)).where(
            FantasyTeam.league_id == league_id,
            FantasyTeam.season == season,
            FantasyTeam.as_of_date <= on_or_before)).first()
    if as_of is None:
        return {}
    return {row.espn_team_id: row.playoff_seed
            for row in session.scalars(select(FantasyTeam).filter_by(
                league_id=league_id, season=season, as_of_date=as_of))}


def standings(session, *, league_id: int, season: int) -> list[dict]:
    as_of = _latest(session, FantasyTeam, league_id=league_id, season=season)
    if as_of is None:
        return []
    prior = _rank_on(session, league_id=league_id, season=season,
                     on_or_before=as_of - timedelta(days=7))

    rows = session.scalars(select(FantasyTeam).filter_by(
        league_id=league_id, season=season, as_of_date=as_of)).all()
    rows.sort(key=lambda r: (r.playoff_seed is None, r.playoff_seed or 0))

    out = []
    for row in rows:
        was = prior.get(row.espn_team_id)
        out.append({
            "team_id": row.espn_team_id, "name": row.name,
            "abbrev": row.abbrev, "owner": row.owner,
            "rank": row.playoff_seed,
            "wins": row.wins, "losses": row.losses, "ties": row.ties,
            "points_for": row.points_for, "points_against": row.points_against,
            "streak_type": row.streak_type, "streak_length": row.streak_length,
            "waiver_rank": row.waiver_rank,
            "last_week_rank": was,
            # None when we have no prior capture. 0 would read as "unchanged",
            # which is a claim we cannot make.
            "rank_delta": (was - row.playoff_seed)
                          if was is not None and row.playoff_seed else None,
        })
    return out


def matchups(session, *, league_id: int, season: int,
             period: int | None = None) -> list[dict]:
    as_of = _latest(session, FantasyMatchup, league_id=league_id, season=season)
    if as_of is None:
        return []
    query = select(FantasyMatchup).filter_by(
        league_id=league_id, season=season, as_of_date=as_of)
    if period is not None:
        query = query.filter_by(matchup_period=period)

    names = {t["team_id"]: t["name"]
             for t in standings(session, league_id=league_id, season=season)}
    out = []
    for row in session.scalars(query.order_by(FantasyMatchup.matchup_period)):
        out.append({
            "period": row.matchup_period,
            "home": {"team_id": row.home_team_id,
                     "name": names.get(row.home_team_id),
                     "points": row.home_points},
            # A bye stays a bye all the way to the page rather than becoming a
            # matchup against a team that does not exist.
            "away": None if row.away_team_id is None else {
                "team_id": row.away_team_id,
                "name": names.get(row.away_team_id),
                "points": row.away_points},
            "winner": row.winner,
        })
    return out


def next_opponent(session, *, league_id: int, season: int,
                  period: int) -> dict[int, str | None]:
    """Who each team plays in `period`. Both sides of a matchup see the other."""
    out: dict[int, str | None] = {}
    for game in matchups(session, league_id=league_id, season=season,
                         period=period):
        home, away = game["home"], game["away"]
        if away is None:
            out[home["team_id"]] = None          # bye
            continue
        out[home["team_id"]] = away["name"]
        out[away["team_id"]] = home["name"]
    return out


def scoring_rules(session, *, league_id: int, season: int) -> list[dict]:
    """The league's scoring, as human-readable rows for the League tab.

    Only stats that actually carry points, each labelled from the stat
    dictionary rather than by its raw id -- "statId 38: 0.5" tells a reader
    nothing.
    """
    row = session.scalars(select(LeagueSettings).filter_by(
        league_id=league_id, season=season)).first()
    if row is None:
        return []
    out = []
    for stat_id, points in json.loads(row.scoring_json).items():
        if not points:
            continue
        for player_type in ("skater", "goalie"):
            found = lookup(stat_id, player_type)
            if found:
                out.append({"stat_id": stat_id, "label": found.label,
                            "player_type": player_type, "points": float(points)})
                break
        else:
            # Scored but unmapped: worth showing as a gap rather than hiding,
            # since it means our scoring conversion is ignoring real points.
            out.append({"stat_id": stat_id, "label": f"statId {stat_id}",
                        "player_type": "unknown", "points": float(points)})
    out.sort(key=lambda r: (r["player_type"], -abs(r["points"])))
    return out


def league_page(session, *, league_id: int, season: int) -> dict:
    settings = session.scalars(select(LeagueSettings).filter_by(
        league_id=league_id, season=season)).first()
    table = standings(session, league_id=league_id, season=season)
    periods = session.scalars(
        select(func.max(FantasyMatchup.matchup_period)).filter_by(
            league_id=league_id, season=season)).first()
    return {
        "name": settings.name if settings else None,
        "team_count": settings.team_count if settings else len(table),
        "matchup_periods": (settings.matchup_periods if settings else None),
        "total_periods": periods,
        "playoff_team_count": settings.playoff_team_count if settings else None,
        "standings": table,
        "scoring": scoring_rules(session, league_id=league_id, season=season),
    }


def draft_board(session, *, league_id: int, season: int) -> list[dict]:
    """Every pick made, in order. Empty before a draft happens."""
    names = {t["team_id"]: t["name"]
             for t in standings(session, league_id=league_id, season=season)}
    players = {p.player_id: p for p in session.scalars(select(Player))}

    out = []
    for pick in session.scalars(select(DraftPick).filter_by(
            league_id=league_id, season=season).order_by(DraftPick.overall_pick)):
        player = players.get(pick.player_id) if pick.player_id else None
        out.append({
            "overall": pick.overall_pick, "round": pick.round_id,
            "round_pick": pick.round_pick,
            "team_id": pick.espn_team_id,
            "team": names.get(pick.espn_team_id, f"Team {pick.espn_team_id}"),
            "player": player.full_name if player else None,
            "position": player.primary_position if player else None,
            "nhl_team": player.team_tricode if player else None,
            "player_id": pick.player_id,
            # In a keeper league the early rounds are not selections at all.
            # Presenting a keeper as a first-round pick misstates what the
            # team actually spent to get him.
            "keeper": pick.keeper,
            "auto": pick.auto_drafted,
        })
    return out


def _bracket_order(size: int) -> list[int]:
    """Seed order for a single-elimination bracket of `size`.

    Built by the standard recursive reflection, so the top two seeds can only
    meet in the final: [1] -> [1,2] -> [1,4,2,3] -> [1,8,4,5,2,7,3,6].
    """
    order = [1]
    while len(order) < size:
        n = len(order) * 2
        order = [s if i % 2 == 0 else n + 1 - order[i // 2]
                 for i, s in enumerate(
                     [order[j // 2] for j in range(n)])]
    return order


def playoff_bracket(session, *, league_id: int, season: int) -> dict:
    """The bracket as it would stand if the playoffs began today.

    A PROJECTION from the current standings, not a schedule ESPN has published:
    mMatchup carries only the regular season until the playoff periods are
    actually set. The structure comes from the league's own settings --
    playoffTeamCount, and the periods beyond matchupPeriodCount -- rather than
    a guess about how many rounds there are.

    Byes are real: six teams in an eight-slot bracket means the top two seeds
    sit out round one.
    """
    settings = session.scalars(select(LeagueSettings).filter_by(
        league_id=league_id, season=season)).first()
    count = (settings.playoff_team_count if settings else None) or 0
    table = standings(session, league_id=league_id, season=season)
    if not count or not table:
        return {"rounds": [], "playoff_team_count": count, "byes": []}

    by_seed = {t["rank"]: t for t in table if t["rank"]}
    qualified = [by_seed[s] for s in sorted(by_seed) if s <= count]

    size = 1
    while size < count:
        size *= 2
    order = _bracket_order(size)

    slots = []
    for seed in order:
        slots.append(by_seed.get(seed) if seed <= count else None)

    first_period = ((settings.matchup_periods or 0) + 1) if settings else None
    rounds, byes = [], []
    games = []
    for i in range(0, len(slots), 2):
        home, away = slots[i], slots[i + 1]
        if home is not None and away is None:
            byes.append(home)
            games.append({"home": home, "away": None, "bye": True})
        else:
            games.append({"home": home, "away": away, "bye": False})
    rounds.append({"round": 1, "period": first_period, "games": games})

    # Later rounds cannot name teams yet; they name the games they come from.
    round_no, period = 2, (first_period + 1) if first_period else None
    prior = games
    while len(prior) > 1:
        nxt = []
        for i in range(0, len(prior), 2):
            nxt.append({"home": None, "away": None, "bye": False,
                        "from": [i, i + 1]})
        rounds.append({"round": round_no, "period": period, "games": nxt})
        prior = nxt
        round_no += 1
        period = (period + 1) if period else None

    return {
        "rounds": rounds,
        "byes": byes,
        "qualified": qualified,
        "playoff_team_count": count,
        "bracket_size": size,
        "seeding_rule": None,
        "eliminated": [t for t in table if t["rank"] and t["rank"] > count],
    }
