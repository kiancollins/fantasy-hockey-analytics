"""The team page: one fantasy roster, grouped the way a human reads it.

Grouped by POSITION, not by lineup slot. Where a player currently sits in the
ESPN lineup (starting, bench, util) is a decision you change week to week; what
he IS does not. The one exception is IR, which is pulled out as its own group:
an injured-reserve player is unavailable rather than a worse forward, and
showing him among the forwards makes the group read as deeper than it is.

Everything here is "as of the latest snapshot". Rosters, line deployments and
stats each get captured on their own cadence, so each is resolved to its own
most recent capture rather than assuming they share one.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict, field

import json

from sqlalchemy import func, select

from engine import edge as edge_engine
from engine import games as games_engine
from engine import scoring
from store.espn_enums import LINEUP_SLOTS, slot_for
from store.identity import hockey_day
from store.models import (EspnMarket, EspnRoster, GoalieStat, Injury, LeagueSettings,
                          LineDeployment, NhlStat, Player)
from store.stat_dictionary import lookup

FORWARDS = ("C", "LW", "RW")

# A player needs this many games before he can set anyone's bar.
#
# Not a smoothing preference -- without it the pool is nonsense at exactly the
# end that matters. In the 2025-26 data the best "defenceman" by average was
# Oliver Bonk at 3.30 from ONE game, the best "goalie" Dylan Garand at 5.23
# from three, and a 4-game callup sat precisely on the defence replacement
# line. One-game callups were occupying startable seats and pushing real
# starters below replacement.
#
# 20 is about a quarter of a season. It barely moves replacement level
# (forwards 1.65 -> 1.63, defence 1.25 -> 1.20) because the middle of the pool
# is all regulars either way; what it fixes is the top, and the goalie pool,
# which is small enough that noise dominates it (97 -> 66 goalies, replacement
# 2.26 -> 2.01).
#
# A player under the floor is still COLOURED -- he is measured against the
# cutoffs like anyone else, because his average is a real number and a rostered
# prospect deserves to be readable. What he does not get is a RANK, and he
# cannot move the cutoffs. Separating "who sets the bar" from "who is measured
# against it" is the whole point: it keeps Porter Martone (9 GP) visible
# without letting him decide what replacement level is.
MIN_GAMES_FOR_POOL = 20


@dataclass
class PlayerCard:
    player_id: int
    espn_id: int | None
    name: str
    position: str
    nhl_team: str | None
    jersey: str | None
    injury_status: str | None
    on_ir: bool
    lineup_slot: str | None

    fpts_per_game: float | None = None
    fpts_total: float | None = None
    games_played: int | None = None
    position_rank: int | None = None
    position_count: int | None = None
    # Where he sits against everyone who could take the same lineup slot, and
    # whether that is good enough to START in this league. See _start_tiers.
    start_group: str | None = None
    start_rank: int | None = None
    start_pool: int | None = None
    starters: int | None = None
    tier: str = "none"
    # False when he has too few games to be ranked against anyone.
    qualified: bool = False

    forward_line: int | None = None
    defense_pair: int | None = None
    pp_unit: int | None = None
    linemates: list[dict] = field(default_factory=list)

    toi_seconds: int | None = None
    atoi_seconds: int | None = None
    # Goalies only. A goalie's per-game average says nothing about how often
    # he plays: a 30-GP backup and a 55-GP starter can average the same.
    games_started: int | None = None
    # Every stat the league scores, per game, with the points it earns. See
    # _stat_line.
    stat_line: list[dict] = field(default_factory=list)
    # ESPN-wide ownership, from the market capture. A free agent at 9% owned
    # averaging like a starter is the gap this project exists to find.
    percent_owned: float | None = None
    is_free_agent: bool = False
    # ESPN's own projection for the season being played, put per game (its
    # projected points over the games it assumes). Kept separate from
    # fpts_per_game on purpose: that one is what a player DID, this is what
    # ESPN expects, and the gap between them is information, not noise.
    espn_proj_per_game: float | None = None
    espn_proj_games: float | None = None
    # Where fpts_per_game, fpts_total and stat_line came from: "actual" (what
    # he did in the stats season) or "projection" -- ESPN's projection for the
    # season being played, used ONLY for a player with no stats-season line
    # at all (a rookie). A projection is labelled everywhere, sets no cutoff
    # and takes no rank, and games_played stays None: he has played none.
    basis: str | None = None
    proj_games: int | None = None
    # NHL Edge tracking, keyed by season ("2026", "2027"): {"gp", "v", "p"}
    # in engine.edge's metric order. None when Edge has nothing on him.
    edge: dict | None = None
    # His team's last few regular-season games, newest first: fpts where he
    # played, else "inj" / "dnp" (engine.games).
    recent: list[dict] = field(default_factory=list)
    # From the latest injury report capture; all None when he is not on it.
    injury_report: str | None = None          # "Out", "Day-To-Day", "Injured Reserve"
    injury_type: str | None = None            # "Lower Body", "Knee"
    injury_return: str | None = None          # ISO date: ESPN's expected return
    injury_note: str | None = None
    injury_updated: str | None = None         # when ESPN last touched the entry

    # Kept as declared placeholders rather than omitted: the labels belong on
    # the page now, the numbers arrive when the season starts.
    pts_last_week: float | None = None
    projected_this_week: float | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _latest_date(session, model, **filters):
    return session.scalars(
        select(func.max(model.as_of_date)).filter_by(**filters)).first()


def _stat_rows(session, *, season: int, source: str, split: str):
    """The newest stat row per player for this season/source/split.

    Keyed by player so a re-capture on a later date replaces rather than
    duplicates -- stats are snapshotted daily and we want the current view.
    """
    out: dict[int, object] = {}
    for model in (NhlStat, GoalieStat):
        latest = _latest_date(session, model, season=season, source=source,
                              split=split)
        if latest is None:
            continue
        for row in session.scalars(select(model).filter_by(
                season=season, source=source, split=split, as_of_date=latest)):
            out[row.player_id] = row
    return out


def _position_ranks(session, cards_by_pos: dict[str, list],
                    stat_rows: dict, vector: dict,
                    min_games: int = MIN_GAMES_FOR_POOL) -> dict[int, tuple[int, int]]:
    """Rank every player in the league's universe at his own position.

    Ranked against EVERY player we have stats for, not just this roster --
    "3rd best centre you own" is a much weaker statement than "3rd best centre
    in the pool", and the second is what tells you whether to go get one.
    """
    pools: dict[str, list[tuple[float, int]]] = {}
    for player in session.scalars(select(Player)):
        row = stat_rows.get(player.player_id)
        if row is None:
            continue
        player_type = "goalie" if player.is_goalie else "skater"
        points = scoring.points_from_row(row, vector, player_type=player_type)
        avg = scoring.per_game(points, row.games_played)
        # The same games floor as the startable ranking. Without it this rank
        # was still counting one-game callups: Makar read D6 here and D3 there,
        # with Oliver Bonk's single 3.30 game among the five "above" him.
        if avg is None or (row.games_played or 0) < min_games:
            continue
        pools.setdefault(player.primary_position or "?", []).append(
            (avg, player.player_id))

    ranks: dict[int, tuple[int, int]] = {}
    for position, pool in pools.items():
        pool.sort(reverse=True)
        for i, (_avg, player_id) in enumerate(pool):
            ranks[player_id] = (i + 1, len(pool))
    return ranks


def _start_groups(lineup_slot_counts: dict) -> dict[str, int]:
    """How many of each lineup GROUP the league starts, league-wide per team.

    Grouped the way the league actually fills lineups rather than by listed
    position: slot 3 takes any forward, so a centre competes with wingers for
    it, and ranking a centre only against other centres answers a question the
    lineup never asks. Verified from the slot decode: slot 3 admits C/LW/RW and
    never D or G.

    The util slot (6) admits every skater but no goalie. It is counted toward
    forwards because that is what it is nearly always used on, and because
    counting it toward D would overstate how many defencemen the league starts.
    """
    counts = {"F": 0, "D": 0, "G": 0}
    for slot_id, n in (lineup_slot_counts or {}).items():
        if not n:
            continue
        slot = LINEUP_SLOTS.get(int(slot_id))
        if slot in ("BE", "IR", None):
            continue
        if slot in ("C", "LW", "RW", "F", "UTIL"):
            counts["F"] += n
        elif slot == "D":
            counts["D"] += n
        elif slot == "G":
            counts["G"] += n
    return counts


def group_for(position: str | None) -> str | None:
    if position == "G":
        return "G"
    if position == "D":
        return "D"
    if position in FORWARDS:
        return "F"
    return None


def _rostered_counts(session, *, league_id: int, season: int, as_of) -> dict:
    """How many players at each group hold a roster spot in THIS league.

    This is the number that sets replacement level, not `slots x teams`.
    Fantasy hockey has no bench in the football sense: lineups are set per
    NIGHT and NHL teams play on different nights, so a player outside tonight's
    lineup starts tomorrow. Measured on this league's own 2026-27 season, the
    owner lost a player to a full lineup on 10 of 43 game days -- 20 player-games
    out of several hundred. Roughly 95% of a roster's games count.

    So the pool whose production actually competes is everyone ROSTERED (185
    forwards), not everyone who fits in a nightly lineup (120). Anchoring to the
    smaller number painted a third of every roster in the league "below
    replacement" while their points were counting all along.
    """
    rows = session.execute(
        select(Player.primary_position, Player.is_goalie)
        .join(EspnRoster, EspnRoster.player_id == Player.player_id)
        .where(EspnRoster.league_id == league_id, EspnRoster.season == season,
               EspnRoster.as_of_date == as_of,
               EspnRoster.is_free_agent.is_(False))).all()
    counts = {"F": 0, "D": 0, "G": 0}
    for position, is_goalie in rows:
        group = "G" if is_goalie else group_for(position)
        if group in counts:
            counts[group] += 1
    return counts


def _start_tiers(session, *, lineup_slot_counts: dict, team_count: int,
                 stat_rows: dict, vector: dict, min_games: int = MIN_GAMES_FOR_POOL,
                 rostered_counts: dict | None = None):
    """Rank every player with stats inside his lineup group, and tier him by
    whether that rank would START in this league.

    The pool is EVERY player we have stats for, free agents included -- a free
    agent who outscores your winger is exactly the alternative that makes your
    winger replaceable, so excluding him would flatter the roster.

    What makes this readable is that the cut points are counts, not
    percentiles: the league starts a fixed number at each group, so

        green  top half of the startable slots  -- genuinely good
        amber  inside the slots                 -- a real starter
        red    outside them                     -- below replacement

    A percentile cut over the ROSTERED pool (the previous approach) painted
    starters red, because rosters are barely deeper than the lineups they fill:
    12 teams roster 58 defencemen and start 48 of them, so half of "rostered"
    is nowhere near half of "startable".
    """
    per_team = _start_groups(lineup_slot_counts)
    starters = {g: round(n * team_count) for g, n in per_team.items()}
    # What the tiers are measured against. `starters` stays because it is still
    # true and still interesting -- the league fills that many lineup seats a
    # night -- but it is NOT the bar a player has to clear to be worth owning.
    # See _rostered_counts.
    rostered = {g: (rostered_counts or {}).get(g) or starters.get(g)
                for g in ("F", "D", "G")}

    pools: dict[str, list[tuple[float, int]]] = {"F": [], "D": [], "G": []}
    for player in session.scalars(select(Player)):
        row = stat_rows.get(player.player_id)
        group = group_for(player.primary_position)
        if row is None or group is None:
            continue
        points = scoring.points_from_row(
            row, vector, player_type="goalie" if player.is_goalie else "skater")
        avg = scoring.per_game(points, row.games_played)
        if avg is None or (row.games_played or 0) < min_games:
            continue
        pools[group].append((avg, player.player_id))

    ranks: dict[int, tuple[str, int, int]] = {}
    cutoffs: dict[str, dict] = {}
    for group, pool in pools.items():
        if not pool:
            continue
        pool.sort(reverse=True)
        n = rostered.get(group) or starters.get(group) or len(pool)
        at = lambda r: round(pool[min(max(r, 1), len(pool)) - 1][0], 2)
        cutoffs[group] = {
            "pool": len(pool),
            # Nightly lineup capacity, kept for reference; `rostered` is what
            # green_at and replacement are actually cut from.
            "starters": starters.get(group),
            "rostered": n,
            "min_games": min_games,
            "best": at(1),
            # The value you must beat to be green, and the one that separates a
            # startable player from a replaceable one.
            "green_at": at(n // 2),
            "replacement": at(n),
            "worst": round(pool[-1][0], 2),
        }
        for i, (_avg, player_id) in enumerate(pool):
            ranks[player_id] = (group, i + 1, len(pool))
    return ranks, starters, cutoffs


def _deployments(session):
    """Latest line deployment per player, plus a team+line index for linemates."""
    latest = _latest_date(session, LineDeployment)
    by_player: dict[int, LineDeployment] = {}
    by_unit: dict[tuple[str, int], list[int]] = {}
    if latest is None:
        return by_player, by_unit
    for row in session.scalars(
            select(LineDeployment).filter_by(as_of_date=latest)):
        by_player[row.player_id] = row
        if row.forward_line:
            by_unit.setdefault((row.team_tricode, row.forward_line), []).append(
                row.player_id)
        elif row.defense_pair:
            by_unit.setdefault((row.team_tricode, -row.defense_pair), []).append(
                row.player_id)
    return by_player, by_unit


def _stat_line(row, vector: dict, player_type: str) -> list[dict]:
    """Every stat the league scores, as a per-game rate plus the fantasy points
    that rate earns.

    Per GAME, not season totals: comparing an 80-game regular against a
    29-game player on totals paints the regular better at everything simply
    for having played more. Ordered by the league's own weights (biggest first)
    so two players' lines line up row for row.

    A stat whose column is NULL keeps its row with per_game None -- absent is
    not zero, and a row that silently vanished would misalign the comparison.
    """
    games = row.games_played if row is not None else None
    out = []
    for stat_id, column, points in sorted(
            scoring.scored_columns(vector, player_type=player_type),
            key=lambda s: (-abs(s[2]), s[1])):
        sd = lookup(stat_id, player_type)
        value = getattr(row, column, None) if row is not None else None
        rate = value / games if games and value is not None else None
        out.append({
            "stat_id": stat_id, "column": column,
            "label": sd.label if sd else column, "weight": points,
            "total": value,
            "per_game": round(rate, 3) if rate is not None else None,
            "fpts_per_game": round(rate * points, 3) if rate is not None else None,
        })
    return out


@dataclass
class _Context:
    """Everything a card needs that is the same for every player in a league:
    built once, then shared by the team page and the free-agent market so both
    describe a player identically."""
    vector: dict
    stat_rows: dict
    proj_rows: dict
    min_games: int
    toi_rows: dict
    week_rows: dict
    deploy: dict
    by_unit: dict
    players: dict
    ranks: dict
    start_ranks: dict
    starters: dict
    cutoffs: dict
    owned: dict
    projected: dict
    injuries: dict
    edge: dict
    game_lines: dict
    team_games: dict
    injury_history: object
    as_of: object


def _context(session, *, league_id: int, season: int, stats_season: int,
             stats_source: str, lineup_slot_counts: dict | None,
             team_count: int | None) -> _Context:
    settings = session.scalars(select(LeagueSettings).filter_by(
        league_id=league_id, season=season)).first()
    if lineup_slot_counts is None:
        lineup_slot_counts = json.loads(
            settings.roster_slots_json or "{}") if settings else {}
    if team_count is None:
        team_count = (settings.team_count if settings else None) or 12

    vector = scoring.scoring_vector(session, league_id=league_id, season=season)
    stat_rows = _stat_rows(session, season=stats_season, source=stats_source,
                           split="total")
    # Time on ice comes from the NHL API, not ESPN -- ESPN's stat dictionary has
    # no skater TOI at all, so reading it off the espn-sourced row yields None
    # for every skater. Fantasy points still come from the ESPN row, since that
    # is the one reconciled against ESPN's own totals.
    toi_rows = _stat_rows(session, season=stats_season, source="nhl",
                          split="total")
    week_rows = _stat_rows(session, season=stats_season, source=stats_source,
                           split="last7")
    # ESPN's projection for the season being played: the fallback line for a
    # player with nothing in the stats season -- but only when the stats season
    # is a finished one. Viewing the season being played, a player who has not
    # played yet simply has no number.
    proj_rows = (_stat_rows(session, season=season, source=stats_source,
                            split="projected") if stats_season < season else {})
    # Games needed to set the cutoffs and ranks: 20, or half the most anyone
    # has played while a season is young -- three games in, a fixed 20 would
    # leave nobody coloured or ranked at all.
    min_games = edge_engine.floor_for(
        [r.games_played for r in stat_rows.values() if r.games_played])
    deploy, by_unit = _deployments(session)
    roster_date = _latest_date(session, EspnRoster, league_id=league_id,
                               season=season)
    start_ranks, starters, cutoffs = _start_tiers(
        session, lineup_slot_counts=lineup_slot_counts, team_count=team_count,
        stat_rows=stat_rows, vector=vector, min_games=min_games,
        rostered_counts=_rostered_counts(
            session, league_id=league_id, season=season, as_of=roster_date))

    market_date = _latest_date(session, EspnMarket, league_id=league_id,
                               season=season)
    owned, projected = {}, {}
    for m in session.scalars(select(EspnMarket).filter_by(
            league_id=league_id, season=season, as_of_date=market_date)):
        owned[m.player_id] = m.percent_owned
        if m.espn_projected_points is not None and m.espn_projected_games:
            projected[m.player_id] = (m.espn_projected_points / m.espn_projected_games,
                                      m.espn_projected_games)

    players = {p.player_id: p for p in session.scalars(select(Player))}
    edge = edge_engine.by_player(
        session, sorted({stats_season, season}),
        goalies={pid for pid, p in players.items() if p.is_goalie})

    injury_date = _latest_date(session, Injury)
    injuries = {i.player_id: i for i in session.scalars(
        select(Injury).filter_by(as_of_date=injury_date))} if injury_date else {}

    return _Context(
        vector=vector, stat_rows=stat_rows, proj_rows=proj_rows, min_games=min_games,
        toi_rows=toi_rows,
        week_rows=week_rows, deploy=deploy, by_unit=by_unit,
        players=players, edge=edge,
        game_lines=games_engine.game_lines(session, season),
        team_games=games_engine.team_games(session, season, hockey_day()),
        injury_history=games_engine.InjuryHistory(session),
        ranks=_position_ranks(session, {}, stat_rows, vector, min_games),
        start_ranks=start_ranks, starters=starters, cutoffs=cutoffs,
        owned=owned, projected=projected, injuries=injuries,
        as_of=roster_date)


def _card(ctx: _Context, player, entry) -> PlayerCard:
    slot = slot_for(int(entry.lineup_slot)) if entry.lineup_slot else None
    player_type = "goalie" if player.is_goalie else "skater"
    card = PlayerCard(
        player_id=player.player_id, espn_id=player.espn_id,
        name=player.full_name, position=player.primary_position or "?",
        nhl_team=player.team_tricode, jersey=player.jersey,
        injury_status=entry.injury_status or player.injury_status,
        on_ir=(slot == "IR"), lineup_slot=slot,
        percent_owned=ctx.owned.get(player.player_id),
        is_free_agent=bool(entry.is_free_agent),
    )
    hurt = ctx.injuries.get(player.player_id)
    if hurt is not None:
        card.injury_report = hurt.status
        card.injury_type = hurt.injury_type
        card.injury_return = hurt.return_date.isoformat() if hurt.return_date else None
        card.injury_note = hurt.short_comment
        card.injury_updated = hurt.reported_at.date().isoformat() if hurt.reported_at else None
    card.edge = ctx.edge.get(player.player_id)
    card.recent = games_engine.recent(
        player.player_id, player.team_tricode, lines=ctx.game_lines,
        schedule=ctx.team_games, injuries=ctx.injury_history, vector=ctx.vector,
        goalie=bool(player.is_goalie))
    proj = ctx.projected.get(player.player_id)
    if proj:
        card.espn_proj_per_game = round(proj[0], 3)
        card.espn_proj_games = proj[1]

    row = ctx.stat_rows.get(player.player_id)
    actual = row is not None
    if not actual:
        row = ctx.proj_rows.get(player.player_id)
    if row is not None:
        card.basis = "actual" if actual else "projection"
        points = scoring.points_from_row(row, ctx.vector,
                                         player_type=player_type)
        card.fpts_total = round(points, 1)
        if actual:
            card.games_played = row.games_played
        else:
            card.proj_games = row.games_played
        # Averaged from the UNROUNDED total: rounding first moved a 1-game
        # player's average by up to 0.05, enough that his stat line no longer
        # summed to it.
        avg = scoring.per_game(points, row.games_played)
        card.fpts_per_game = round(avg, 2) if avg is not None else None
        if actual:
            toi_row = ctx.toi_rows.get(player.player_id) or row
            card.toi_seconds = getattr(toi_row, "toi_seconds", None)
            card.atoi_seconds = getattr(toi_row, "atoi_seconds", None)
        card.games_started = getattr(row, "games_started", None)
        card.stat_line = _stat_line(row, ctx.vector, player_type)
        rank = ctx.ranks.get(player.player_id)
        if rank:
            card.position_rank, card.position_count = rank
        card.qualified = actual and (row.games_played or 0) >= ctx.min_games
        seat = ctx.start_ranks.get(player.player_id)
        if seat:
            card.start_group, card.start_rank, card.start_pool = seat
        else:
            card.start_group = group_for(player.primary_position)

        # Colour comes from the cutoff VALUES, not from a rank, so a player
        # below the games floor can still be placed against them. He does
        # not set the bar -- he is only measured against it. A rostered
        # prospect with 9 games is worth seeing a colour for; what he must
        # not do is drag replacement level around.
        cut = ctx.cutoffs.get(card.start_group) if card.start_group else None
        if cut and card.fpts_per_game is not None:
            card.starters = ctx.starters.get(card.start_group)
            card.tier = ("good" if card.fpts_per_game >= cut["green_at"]
                         else "warn" if card.fpts_per_game >= cut["replacement"]
                         else "bad")
            if card.start_pool is None:
                card.start_pool = cut["pool"]

    week = ctx.week_rows.get(player.player_id)
    if week is not None and week.games_played:
        card.pts_last_week = round(
            scoring.points_from_row(week, ctx.vector, player_type=player_type), 1)

    dep = ctx.deploy.get(player.player_id)
    if dep is not None:
        card.forward_line = dep.forward_line
        card.defense_pair = dep.defense_pair
        card.pp_unit = dep.pp_unit
        key = ((dep.team_tricode, dep.forward_line) if dep.forward_line
               else (dep.team_tricode, -dep.defense_pair)
               if dep.defense_pair else None)
        for mate_id in ctx.by_unit.get(key, []):
            if mate_id == player.player_id:
                continue
            mate = ctx.players.get(mate_id)
            if mate is None:
                continue
            mate_row = ctx.stat_rows.get(mate_id)
            mate_avg = None
            if mate_row is not None:
                mate_pts = scoring.points_from_row(
                    mate_row, ctx.vector,
                    player_type="goalie" if mate.is_goalie else "skater")
                mate_avg = scoring.per_game(mate_pts, mate_row.games_played)
            card.linemates.append({
                "player_id": mate_id, "name": mate.full_name,
                "position": mate.primary_position,
                "fpts_per_game": round(mate_avg, 2) if mate_avg else None,
            })
    return card


def _best_first(cards: list[PlayerCard]) -> None:
    # A player with no games yet sorts last rather than leading on a None that
    # compares as zero.
    cards.sort(key=lambda c: (c.fpts_per_game is None, -(c.fpts_per_game or 0)))


def team_page(session, *, league_id: int, season: int, team_id: int,
              stats_season: int, stats_source: str = "espn",
              lineup_slot_counts: dict | None = None,
              team_count: int | None = None) -> dict:
    """Everything the team page renders, for one fantasy team."""
    ctx = _context(session, league_id=league_id, season=season,
                   stats_season=stats_season, stats_source=stats_source,
                   lineup_slot_counts=lineup_slot_counts, team_count=team_count)
    roster = session.scalars(select(EspnRoster).filter_by(
        league_id=league_id, season=season, as_of_date=ctx.as_of,
        espn_team_id=team_id)).all()

    cards = [_card(ctx, ctx.players[e.player_id], e)
             for e in roster if e.player_id in ctx.players]

    groups = {"forwards": [], "defense": [], "goalies": [], "ir": [],
              "unknown": []}
    for card in cards:
        if card.on_ir:
            groups["ir"].append(card)
        elif card.position in FORWARDS:
            groups["forwards"].append(card)
        elif card.position == "D":
            groups["defense"].append(card)
        elif card.position == "G":
            groups["goalies"].append(card)
        else:
            # Deliberately NOT filed under forwards. A position we could not
            # decode is a mapping problem to see, and quietly making it a
            # forward both hides that and overstates the forward group.
            groups["unknown"].append(card)

    for group in groups.values():
        _best_first(group)

    return {
        "as_of": str(ctx.as_of) if ctx.as_of else None,
        "stats_season": stats_season,
        "cutoffs": ctx.cutoffs,
        "starters": ctx.starters,
        "min_games": ctx.min_games,
        "groups": {k: [c.as_dict() for c in v] for k, v in groups.items()},
    }


def market_page(session, *, league_id: int, season: int, stats_season: int,
                stats_source: str = "espn",
                lineup_slot_counts: dict | None = None,
                team_count: int | None = None) -> dict:
    """Every free agent the league could pick up, as the same card the team page
    uses, best average first.

    "Available" means ESPN lists him as a free agent in THIS league's latest
    capture. A player we hold stats for but ESPN does not list is not
    necessarily available (retired, unsigned, playing in Europe), so he is left
    out rather than offered.

    Only free agents with an average are returned: one who never played has no
    number to sort or compare on. Players under the games floor ARE included,
    with qualified=False, and the page decides whether to show them -- hiding a
    3.30 from one game is a display choice, not a fact about the data.
    """
    ctx = _context(session, league_id=league_id, season=season,
                   stats_season=stats_season, stats_source=stats_source,
                   lineup_slot_counts=lineup_slot_counts, team_count=team_count)
    entries = session.scalars(select(EspnRoster).filter_by(
        league_id=league_id, season=season, as_of_date=ctx.as_of,
        is_free_agent=True)).all()

    cards = [_card(ctx, ctx.players[e.player_id], e)
             for e in entries if e.player_id in ctx.players]
    cards = [c for c in cards if c.fpts_per_game is not None]
    _best_first(cards)
    return {
        "as_of": str(ctx.as_of) if ctx.as_of else None,
        "free_agents": [c.as_dict() for c in cards],
    }

