"""Draft board: what a player is worth to US, against what the room is paying.

The spec's §7 thesis in its simplest honest form. Three numbers per player:

  projection  ESPN's own season projection, already converted to OUR league's
              scoring by ESPN (statSourceId 1 -> appliedTotal).
  last_season the same player's ACTUAL points last season, under the same
              scoring (statSourceId 0). Not a projection -- what happened.
  adp         where the room is actually drafting him.

Value is deliberately NOT a black box: `value` is a stated blend of the first
two, and both components travel with it so a human can disagree with the blend
and still use the board.

Why value-above-replacement rather than raw points: a 70-point D and a 70-point
forward are not worth the same pick, because the pool of forwards who score 70
is far deeper. Replacement level is the last player at each position who would
actually start in this league -- derived from the league's OWN lineup slot
counts, not a rule of thumb.
"""

from __future__ import annotations

import gzip
import json
from dataclasses import dataclass, asdict
from pathlib import Path

from store.espn_enums import LINEUP_SLOTS, position_for, tricode_for

# How much the blend trusts ESPN's forward-looking projection versus last
# season's realised production. ESPN over-projected 74% of players last season
# (median +18.4 pts), so last season's actuals are a real corrective -- but they
# are also backward-looking and punish anyone who was injured, which is why this
# is not 50/50 and why both components stay visible on the board.
PROJECTION_WEIGHT = 0.65
ACTUALS_WEIGHT = 1.0 - PROJECTION_WEIGHT

# ESPN's "this player went undrafted" default. Real ADP saturates here (758 of
# 1686 players sit on exactly 230.0), so anything at or above it carries no
# information and must not be read as "drafted 230th".
ADP_SENTINEL = 229.0


@dataclass(frozen=True)
class Player:
    espn_id: int
    name: str
    position: str
    team: str | None
    available: bool
    on_team_id: int | None
    adp: float | None
    projection: float | None
    last_season: float | None
    games_played: int | None
    injury_status: str | None
    value: float
    vor: float
    market_rank: int | None
    value_rank: int
    edge: float | None

    def as_dict(self) -> dict:
        return asdict(self)


def _block(player: dict, source_id: int, season: int) -> dict | None:
    """One season-total stat block: statSplitTypeId 0 is the full season, not
    the last-7/15/30 splits that share the same statSourceId."""
    for b in player.get("stats") or []:
        if (b.get("statSourceId") == source_id
                and b.get("statSplitTypeId") == 0
                and b.get("seasonId") == season):
            return b
    return None


def _starters_per_position(lineup_slot_counts: dict) -> dict[str, float]:
    """How many of each position the league starts, league-wide per team.

    UTIL is skater-only (verified: slot 6 admits every skater and no goalie), so
    it is spread across the skater positions rather than handed to any one of
    them. F slots are forward-generic and split the same way.
    """
    counts: dict[str, float] = {"C": 0.0, "LW": 0.0, "RW": 0.0, "D": 0.0, "G": 0.0}
    forwards = ("C", "LW", "RW")
    for slot_id, n in (lineup_slot_counts or {}).items():
        if not n:
            continue
        slot = LINEUP_SLOTS.get(int(slot_id))
        if slot in ("BE", "IR", None):
            continue          # a bench seat is not a lineup that must be filled
        if slot in counts:
            counts[slot] += n
        elif slot == "F":
            for p in forwards:
                counts[p] += n / len(forwards)
        elif slot == "UTIL":
            for p in forwards + ("D",):
                counts[p] += n / (len(forwards) + 1)
    return counts


def _replacement_levels(players: list[dict], starters: dict[str, float],
                        team_count: int) -> dict[str, float]:
    """The value of the last startable player at each position.

    This is what makes positions comparable: a player is worth the points he
    produces ABOVE what you could have had for free at his position.

    Replacement is measured over the AVAILABLE pool only. In a keeper league
    the already-kept players are not an alternative you could have taken, so
    counting them sets the bar at a player nobody can draft -- which drags every
    VOR toward zero and makes the board say nothing. With no available players
    at a position, the level falls back to the whole pool rather than 0.0, since
    a replacement of zero would make the first name that appears look infinitely
    valuable.
    """
    levels: dict[str, float] = {}
    for position, per_team in starters.items():
        pool = sorted((p["value"] for p in players
                       if p["position"] == position and p["available"]),
                      reverse=True)
        if not pool:
            pool = sorted((p["value"] for p in players
                           if p["position"] == position), reverse=True)
        if not pool:
            levels[position] = 0.0
            continue
        # The Nth-best player at the position, where N is how many the league
        # starts in total. One past the end means the position is thin enough
        # that even the worst available player would start -- replacement is
        # then the floor of the pool, not zero.
        index = max(0, min(len(pool) - 1, round(per_team * team_count) - 1))
        levels[position] = pool[index]
    return levels


def load_payload(path: str | Path) -> dict:
    """Read a landed kona_player_info snapshot (gzipped JSON)."""
    return json.loads(gzip.open(Path(path)).read())


def build_board(payload: dict, *, lineup_slot_counts: dict, team_count: int,
                season: int, prior_season: int | None = None) -> list[Player]:
    """Rank every player in the payload. Availability comes from ESPN's own
    `status`, so a keeper league's already-kept players are marked rather than
    dropped -- knowing who is off the board is part of reading it."""
    prior_season = prior_season if prior_season is not None else season - 1

    raw: list[dict] = []
    for entry in payload.get("players", []):
        player = entry.get("player") or {}
        position = position_for(player.get("defaultPositionId"))
        if position is None:
            continue

        projection = (_block(player, 1, season) or {}).get("appliedTotal")
        actual_block = _block(player, 0, prior_season) or {}
        last_season = actual_block.get("appliedTotal")
        games = (actual_block.get("stats") or {}).get("30")
        adp = (player.get("ownership") or {}).get("averageDraftPosition")
        if adp is not None and adp >= ADP_SENTINEL:
            adp = None            # sentinel, not a draft position

        if projection is None and last_season is None:
            continue
        if projection is None:
            value = last_season
        elif last_season is None:
            value = projection
        else:
            value = PROJECTION_WEIGHT * projection + ACTUALS_WEIGHT * last_season

        raw.append({
            "espn_id": player.get("id"),
            "name": player.get("fullName", ""),
            "position": position,
            "team": tricode_for(player.get("proTeamId")),
            "available": entry.get("status") != "ONTEAM",
            "on_team_id": entry.get("onTeamId") or None,
            "adp": adp,
            "projection": projection,
            "last_season": last_season,
            "games_played": int(games) if games else None,
            "injury_status": player.get("injuryStatus"),
            "value": float(value),
        })

    starters = _starters_per_position(lineup_slot_counts)
    levels = _replacement_levels(raw, starters, team_count)

    # Market rank is over the players the room actually has an opinion about.
    with_adp = sorted((p for p in raw if p["adp"] is not None),
                      key=lambda p: p["adp"])
    market_rank = {p["espn_id"]: i + 1 for i, p in enumerate(with_adp)}

    raw.sort(key=lambda p: p["value"] - levels.get(p["position"], 0.0), reverse=True)

    board: list[Player] = []
    for i, p in enumerate(raw):
        vor = p["value"] - levels.get(p["position"], 0.0)
        rank = i + 1
        mrank = market_rank.get(p["espn_id"])
        board.append(Player(
            espn_id=p["espn_id"], name=p["name"], position=p["position"],
            team=p["team"], available=p["available"], on_team_id=p["on_team_id"],
            adp=p["adp"], projection=p["projection"], last_season=p["last_season"],
            games_played=p["games_played"], injury_status=p["injury_status"],
            value=round(p["value"], 1), vor=round(vor, 1),
            market_rank=mrank, value_rank=rank,
            # Positive edge = the room ranks him LATER than we do, i.e. he is
            # available cheaper than he is worth. None when the room has no
            # opinion, which is not the same as agreeing with us.
            edge=(mrank - rank) if mrank is not None else None,
        ))
    return board


def replacement_report(payload: dict, *, lineup_slot_counts: dict,
                       team_count: int, season: int) -> dict:
    """The replacement levels the board is built on, for inspection."""
    board = build_board(payload, lineup_slot_counts=lineup_slot_counts,
                        team_count=team_count, season=season)
    starters = _starters_per_position(lineup_slot_counts)
    return {
        "starters_per_team": starters,
        "league_wide_starters": {k: round(v * team_count, 1)
                                 for k, v in starters.items()},
        "replacement_value": _replacement_levels(
            [p.as_dict() for p in board], starters, team_count),
    }
