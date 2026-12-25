"""NHL Edge on the player card: a handful of tracking metrics per season,
each with a league percentile.

Two kinds of metric, ranked two ways, because the NHL's own percentile only
means what we want for one of them:

- "max" and "rate" metrics (top speed, zone starts and zone time, shooting
  %, save %) are independent of how many games a player played. The NHL's
  percentile is used as-is.
- "per_game" metrics (bursts, high-danger shots) are SEASON TOTALS
  in Edge, and the NHL ranks the total -- so a player who missed half the
  season ranks low however fast he skates. They are shown per game, ranked by
  our own percentile among players with enough games (the same rule as the
  cutoffs: players under the floor are measured against the pool but do not
  shape it).
"""

import math

from sqlalchemy import func, select

from store.models import EdgeStat, GoalieStat, NhlStat

# (metric, label, unit, kind). The page shows them in this order.
#
# Hardest shot is stored but not shown: shot speed says little about scoring
# (McDavid, 48 goals in 2025-26, sat at the 31st percentile). Distance skated
# is stored but not shown either: per game it is ice time under another name -- r = 0.95 against
# TOI/game across 665 skaters with 20+ GP in 2025-26 -- and TOI is already on
# the card.
SKATER = [
    ("speed_max", "Top speed", "mph", "max"),
    ("bursts_over_20", "20+ mph bursts / game", "", "per_game"),
    ("oz_start_pct", "Offensive-zone starts", "%", "rate"),
    ("oz_pct", "Offensive-zone time", "%", "rate"),
    ("shots_high", "High-danger shots / game", "", "per_game"),
    ("shooting_pct_all", "Shooting %", "%", "rate"),
]
GOALIE = [
    ("save_pct_all", "Save %", "", "rate"),
    ("save_pct_5v5", "5v5 save %", "", "rate"),
    ("save_pct_5v5_close", "5v5 save %, close game", "", "rate"),
    ("save_pct_high", "High-danger save %", "", "rate"),
    ("games_above_900", "Games above .900", "%", "rate"),
    ("gaa", "GAA", "", "rate"),
    ("goal_support", "Goal support / game", "", "rate"),
]
MIN_GAMES = 20


def defs() -> dict:
    """The metric list, for the page to label the values with."""
    return {kind: [{"metric": m, "label": l, "unit": u, "kind": k} for m, l, u, k in spec]
            for kind, spec in (("skater", SKATER), ("goalie", GOALIE))}


def _games(session, season: int) -> dict[int, int]:
    """Games played per player in a season, off the ESPN season line."""
    out: dict[int, int] = {}
    for model in (NhlStat, GoalieStat):
        latest = session.scalars(select(func.max(model.as_of_date)).filter_by(
            season=season, source="espn", split="total")).first()
        if latest is None:
            continue
        for pid, gp in session.execute(select(model.player_id, model.games_played).filter_by(
                season=season, source="espn", split="total", as_of_date=latest)):
            if gp:
                out[pid] = gp
    return out


def floor_for(games: list[int]) -> int:
    """Games needed to shape a per-game pool: the usual 20, or half the most
    anyone has played while a season is young (three games in, 20 would leave
    an empty pool and every percentile blank)."""
    if not games:
        return MIN_GAMES
    return min(MIN_GAMES, max(1, math.ceil(max(games) / 2)))


def percentile(value: float, pool: list[float]) -> float | None:
    """Mid-rank share of the pool below `value`, 0-1 like the NHL's."""
    if not pool:
        return None
    below = sum(1 for v in pool if v < value)
    equal = sum(1 for v in pool if v == value)
    return round((below + 0.5 * equal) / len(pool), 4)


def by_player(session, seasons: list[int], *, goalies: set[int]) -> dict[int, dict]:
    """player_id -> {season: {"gp", "v": [...], "p": [...]}}, values and
    percentiles in the SKATER or GOALIE order. A season with no Edge rows for
    a player is simply missing; a metric he lacks is None in both lists."""
    out: dict[int, dict] = {}
    for season in seasons:
        latest = session.scalars(select(func.max(EdgeStat.as_of_date)).filter_by(
            season=season)).first()
        if latest is None:
            continue
        rows: dict[int, dict[str, EdgeStat]] = {}
        for r in session.scalars(select(EdgeStat).filter_by(season=season, as_of_date=latest)):
            rows.setdefault(r.player_id, {})[r.metric] = r
        gp = _games(session, season)

        # Per-game pools, built only from players with enough games.
        pools: dict[str, list[float]] = {}
        for m, _, _, kind in SKATER:
            if kind != "per_game":
                continue
            eligible = [pid for pid in rows if pid not in goalies and gp.get(pid)]
            need = floor_for([gp[p] for p in eligible])
            pools[m] = [rows[p][m].value / gp[p] for p in eligible
                        if gp[p] >= need and m in rows[p] and rows[p][m].value is not None]

        for pid, metrics in rows.items():
            spec = GOALIE if pid in goalies else SKATER
            values, pcts = [], []
            for m, _, _, kind in spec:
                r = metrics.get(m)
                if r is None or r.value is None:
                    values.append(None)
                    pcts.append(None)
                elif kind == "per_game":
                    games = gp.get(pid)
                    v = r.value / games if games else None
                    values.append(round(v, 3) if v is not None else None)
                    pcts.append(percentile(v, pools[m]) if v is not None else None)
                else:
                    values.append(round(r.value, 4))
                    pcts.append(r.percentile)
            out.setdefault(pid, {})[str(season)] = {"gp": gp.get(pid), "v": values, "p": pcts}
    return out
