"""The matchup page: this week's head-to-head, decided mostly by games played.

In a daily-lineup points league a week is usually won on VOLUME -- how many of
your players' games land in a lineup slot -- more than on who is better per
game. So everything here is built night by night: who plays, who fits into the
lineup, who is left on the bench, and which slots nobody can fill.

Week boundaries are derived, not read. ESPN's settings number the matchup
periods but never say which calendar days belong to each, and the NHL knows
nothing about fantasy weeks. Last season's per-day matchup points (the only
place the mapping is observable) show a fixed rule: week 1 runs from opening
night to the first Sunday, every later week Monday to Sunday. The exception is
a long week around a schedule break (2025-26 week 18 ran 21 days, over the
Olympics) -- see `week_dates`.
"""

from __future__ import annotations

import json
from datetime import date, timedelta

from sqlalchemy import func, select

from engine import roster as roster_engine
from engine.league import _latest, standings
from store.espn_enums import LINEUP_SLOTS, slot_for
from store.models import (EspnRoster, FantasyMatchup, LeagueSettings,
                          NhlSchedule)

FORWARDS = roster_engine.FORWARDS
# A regular season NHL game id is SSSS TT NNNN with TT = 02 (01 preseason,
# 03 playoffs). Preseason games are in nhl_schedule and must never count.
REGULAR_SEASON = "02"
# Goalies: last season's starts over a full schedule is the chance he starts
# any given night his team plays.
TEAM_GAMES = 82
SPECIFIC_FORWARD_SLOTS = ("C", "LW", "RW")


def game_type(game_id: int) -> str:
    return str(game_id)[4:6]


def _regular_season_ids(season: int) -> tuple[int, int]:
    """[lo, hi) game ids of one regular season. The id's year is the season's
    START year (2026 for 2026-27, which this project calls 2027)."""
    lo = (season - 1) * 1_000_000 + int(REGULAR_SEASON) * 10_000
    return lo, lo + 10_000


def opening_night(session, season: int) -> date | None:
    lo, hi = _regular_season_ids(season)
    return session.scalars(select(func.min(NhlSchedule.game_date)).where(
        NhlSchedule.game_id >= lo, NhlSchedule.game_id < hi)).first()


def week_dates(opener: date, period: int) -> tuple[date, date]:
    """Calendar span of matchup `period`: week 1 is opening night to the first
    Sunday, every later week Monday to Sunday.

    Right for the regular weekly cadence, which is every week near the start
    of a season. NOT yet right for a stretched week over a schedule break (an
    All-Star or Olympic pause): ESPN folds those days into one longer matchup,
    and nothing we ingest says where. Once a week has been played, its real
    days are visible in the matchup payload's pointsByScoringPeriod, which is
    how this rule was established; checking it there is the follow-up.
    """
    first_sunday = opener + timedelta(days=(6 - opener.weekday()))
    if period <= 1:
        return opener, first_sunday
    start = first_sunday + timedelta(days=1 + 7 * (period - 2))
    return start, start + timedelta(days=6)


def lineup_slots(roster_slots_json: str | None) -> dict[str, int]:
    """Startable slots by kind, decoded from the league's own settings."""
    out: dict[str, int] = {}
    for slot_id, n in json.loads(roster_slots_json or "{}").items():
        name = LINEUP_SLOTS.get(int(slot_id))
        if n and name not in (None, "BE", "IR"):
            out[name] = out.get(name, 0) + n
    return out


def per_game(card: dict) -> tuple[float | None, str | None]:
    """What a player is expected to score in a game, and where it came from.

    Our own average from last season first -- it is what he actually did, and
    it reconciles with ESPN's totals. For a player with no average (injured
    all season, or a rookie) ESPN's own projection, put per game. Neither ->
    None, and the page says the game cannot be projected rather than scoring
    it as zero.
    """
    if card.get("fpts_per_game") is not None:
        # A card whose line IS ESPN's projection (a rookie) says so: the value
        # equals ESPN's own projected points per game.
        return card["fpts_per_game"], ("espn" if card.get("basis") == "projection"
                                       else "actual")
    if card.get("espn_proj_per_game") is not None:
        return card["espn_proj_per_game"], "espn"
    return None, None


def start_chance(card: dict) -> float | None:
    """For a goalie: the chance he starts a night his team plays."""
    if card.get("games_started") is not None and card.get("fpts_per_game") is not None:
        return min(1.0, card["games_started"] / TEAM_GAMES)
    if card.get("espn_proj_games"):
        return min(1.0, card["espn_proj_games"] / TEAM_GAMES)
    return None


OUT_STATUSES = ("OUT", "INJURY_RESERVE", "SUSPENSION")


def out_on(card: dict, day: date) -> bool:
    """Is he unavailable on `day`?

    With an expected return date from the injury report, he misses exactly the
    nights before it -- trusted as given (Kian's call: we cannot beat the beat
    reporters without building a news tool). The report's date wins over the
    fantasy status, which only ever says "OUT": for week 1 of 2026-27 the
    fantasy API had Makar, Barzal and Brady Tkachuk OUT, while the report had
    all three back by opening night or the day after.

    With no return date, the fantasy status decides, for the whole week: an OUT
    player with no date is out until something says otherwise.
    """
    if card.get("injury_return"):
        return day < date.fromisoformat(card["injury_return"])
    return card.get("injury_status") in OUT_STATUSES


def _night(players: list[dict], slots: dict[str, int]) -> tuple[dict, dict]:
    """Fill one night's lineup, best expected score first.

    Specific C/LW/RW slots take their own position, then F takes any forward,
    D takes defence, UTIL takes the best skater left, G takes goalies. Returns
    {player_id: "start" | "bench"} and {slot: [filled, available]}.
    """
    def value(c):
        v, _ = per_game(c)
        return v if v is not None else -1.0      # unknowns start last, not never

    status: dict[int, str] = {}
    filled: dict[str, list[int]] = {}
    pool = sorted(players, key=value, reverse=True)

    def take(slot: str, fits) -> None:
        n = slots.get(slot, 0)
        if not n:
            return
        chosen = [c for c in pool if c["player_id"] not in status and fits(c)][:n]
        for c in chosen:
            status[c["player_id"]] = "start"
        filled[slot] = [len(chosen), n]

    for pos in SPECIFIC_FORWARD_SLOTS:
        take(pos, lambda c, p=pos: c["position"] == p)
    take("F", lambda c: c["position"] in FORWARDS)
    take("D", lambda c: c["position"] == "D")
    take("UTIL", lambda c: c["position"] != "G")
    take("G", lambda c: c["position"] == "G")
    for c in pool:
        status.setdefault(c["player_id"], "bench")
    return status, filled


def _side(cards: list[dict], days: list[date], plays: dict[str, set],
          slots: dict[str, int], today: date,
          results: dict[int, dict[str, float]] | None = None) -> dict:
    players, nights, lost = [], [], []
    projected = remaining = 0.0
    unprojected = 0
    open_slots: dict[str, int] = {k: 0 for k in slots}

    by_id = {c["player_id"]: c for c in cards}
    marks: dict[int, dict[str, str]] = {c["player_id"]: {} for c in cards}
    # Each player's share of the projected total: only nights he is IN the
    # lineup, so a benched or injured night adds nothing to his week.
    own: dict[int, float] = {c["player_id"]: 0.0 for c in cards}

    for day in days:
        iso = day.isoformat()
        playing = [c for c in cards if iso in plays.get(c["nhl_team"], ())]
        able = [c for c in playing if not out_on(c, day)]
        status, filled = _night(able, slots)
        for c in playing:
            marks[c["player_id"]][iso] = "out" if out_on(c, day) else status[c["player_id"]]

        night_pts = 0.0
        for pid, st in status.items():
            c = by_id[pid]
            if st == "bench":
                lost.append({"player_id": pid, "date": iso})
                continue
            v, _ = per_game(c)
            if v is None:
                unprojected += 1
                continue
            if c["position"] == "G":
                chance = start_chance(c)
                v = v * chance if chance is not None else None
                if v is None:
                    unprojected += 1
                    continue
            night_pts += v
            own[pid] += v
        for slot, (n, cap) in filled.items():
            open_slots[slot] += cap - n
        for slot, cap in slots.items():
            if slot not in filled:
                open_slots[slot] += cap
        projected += night_pts
        if day >= today:
            remaining += night_pts
        nights.append({"date": iso, "playing": len(playing),
                       "slots": {k: filled.get(k, [0, v]) for k, v in slots.items()},
                       "projected": round(night_pts, 2)})

    for c in cards:
        v, source = per_game(c)
        players.append({
            "player_id": c["player_id"], "name": c["name"], "position": c["position"],
            "nhl_team": c["nhl_team"], "injury_status": c["injury_status"],
            # On the injury report at all: his games from the return date on
            # count only if that return actually happens, and the page says so.
            "injury_type": c.get("injury_type"),
            "injury_return": c.get("injury_return"),
            "on_report": c.get("injury_report") is not None,
            "per_game": round(v, 2) if v is not None else None, "source": source,
            "start_chance": round(start_chance(c), 2)
                            if c["position"] == "G" and start_chance(c) is not None else None,
            "nights": marks[c["player_id"]],
            "games": len(marks[c["player_id"]]),
            # What he actually scored on each night already played, and the
            # week so far. None until he has played a game this week -- a
            # week of missed nights is no score, not a score of zero. This
            # counts every game he played, benched or not; the team total is
            # ESPN's, which counts only the active lineup.
            "results": (results or {}).get(c["player_id"], {}),
            "actual": (round(sum((results or {}).get(c["player_id"], {}).values()), 2)
                       if (results or {}).get(c["player_id"]) else None),
            "projected": round(own[c["player_id"]], 2) if v is not None else None,
        })
    # Best average first within each group, as on the team page -- the same
    # order the nightly lineup is filled in, so a benched game (the lowest
    # average left that night) sits toward the bottom. No average sorts last.
    players.sort(key=lambda p: (["F", "D", "G"].index(
        "G" if p["position"] == "G" else "D" if p["position"] == "D" else "F"),
        p["per_game"] is None, -(p["per_game"] or 0)))

    return {
        "projected": round(projected, 2),
        "projected_remaining": round(remaining, 2),
        "player_games": sum(p["games"] for p in players),
        "started_games": sum(1 for p in players for s in p["nights"].values() if s == "start"),
        "lost": lost,
        "open_slots": open_slots,
        "unprojected_games": unprojected,
        "nights": nights,
        "players": players,
    }


def week_results(ctx, days: list[date], today: date) -> dict[int, dict[str, float]]:
    """player_id -> {night: fpts} for this week's nights already played, from
    the per-game lines (engine.games), scored under the league's vector."""
    from engine import scoring
    past = [d for d in days if d < today]
    goalies = {pid for pid, p in ctx.players.items() if p.is_goalie}
    out: dict[int, dict[str, float]] = {}
    for pid, lines in ctx.game_lines.items():
        for d in past:
            row = lines.get(d)
            if row is not None:
                out.setdefault(pid, {})[d.isoformat()] = round(scoring.points_from_row(
                    row, ctx.vector, player_type="goalie" if pid in goalies else "skater"), 2)
    return out


def expected(card: dict) -> float | None:
    """Expected points from one game he plays: per-game value, and for a goalie
    that times his chance of starting."""
    v, _ = per_game(card)
    if v is None:
        return None
    if card["position"] == "G":
        chance = start_chance(card)
        return v * chance if chance is not None else None
    return v


def pickups(free_agents: list[dict], roster: list[dict], days: list[date],
            plays: dict[str, set], slots: dict[str, int], today: date) -> list[dict]:
    """Every free agent who would add games to this week's lineup.

    A game counts when he plays that night AND adding him to the roster puts him
    in the lineup without moving any current starter to the bench -- checked by
    re-running the night's fill with him included, so an F slot, an open UTIL,
    or (for a defenceman) either D or UTIL all count, but outscoring a starter
    does not: that would be a swap, not an add. Only tonight onward, since a
    game already played cannot be picked up for; an injured free agent counts
    from his expected return.
    """
    nights = {}
    for day in days:
        if day < today:
            continue
        iso = day.isoformat()
        able = [c for c in roster if iso in plays.get(c["nhl_team"], ())
                and not out_on(c, day)]
        status, _ = _night(able, slots)
        nights[day] = (able, {pid for pid, st in status.items() if st == "start"})

    out = []
    for fa in free_agents:
        value = expected(fa)
        if value is None:
            continue
        marks, usable = {}, 0
        for day, (able, starters) in nights.items():
            iso = day.isoformat()
            if iso not in plays.get(fa["nhl_team"], ()):
                continue
            if out_on(fa, day):
                marks[iso] = "out"
                continue
            status, _ = _night(able + [fa], slots)
            fits = (status[fa["player_id"]] == "start"
                    and all(status[pid] == "start" for pid in starters))
            marks[iso] = "start" if fits else "full"
            usable += fits
        if not usable:
            continue
        v, source = per_game(fa)
        out.append({
            "player_id": fa["player_id"], "name": fa["name"],
            "position": fa["position"], "nhl_team": fa["nhl_team"],
            "per_game": round(v, 2), "source": source,
            "qualified": fa.get("qualified", False),
            "games_played": fa.get("games_played"),
            "percent_owned": fa.get("percent_owned"),
            "injury_type": fa.get("injury_type"), "injury_return": fa.get("injury_return"),
            "forward_line": fa.get("forward_line"), "defense_pair": fa.get("defense_pair"),
            "pp_unit": fa.get("pp_unit"),
            "games": usable, "plus_fpts": round(usable * value, 2),
            "nights": marks,
        })
    # By what the add is worth this week. Sorting by games first handed the top
    # of the list to whichever team plays most -- ten Rangers in week 1, with
    # Kartye's 0.99 x 4 (+3.96) above Foerster's 1.62 x 3 (+4.86).
    out.sort(key=lambda p: (-p["plus_fpts"], -p["per_game"]))
    return out


def free_agent_cards(session, ctx, league_id: int, season: int) -> list[dict]:
    entries = session.scalars(select(EspnRoster).filter_by(
        league_id=league_id, season=season, as_of_date=ctx.as_of,
        is_free_agent=True)).all()
    return [roster_engine._card(ctx, ctx.players[e.player_id], e).as_dict()
            for e in entries if e.player_id in ctx.players]


def matchup_page(session, *, league_id: int, season: int, team_id: int,
                 period: int, stats_season: int, today: date) -> dict:
    """This week's matchup for `team_id`, both sides, night by night."""
    settings = session.scalars(select(LeagueSettings).filter_by(
        league_id=league_id, season=season)).first()
    slots = lineup_slots(settings.roster_slots_json if settings else None)

    as_of = _latest(session, FantasyMatchup, league_id=league_id, season=season)
    game = session.scalars(select(FantasyMatchup).filter_by(
        league_id=league_id, season=season, as_of_date=as_of,
        matchup_period=period).where(
            (FantasyMatchup.home_team_id == team_id)
            | (FantasyMatchup.away_team_id == team_id))).first() if as_of else None
    if game is None:
        return {"period": period, "error": "no matchup captured for this week"}
    home = game.home_team_id == team_id
    opp_id = game.away_team_id if home else game.home_team_id

    opener = opening_night(session, season)
    if opener is None:
        return {"period": period, "error": "no regular-season schedule captured"}
    start, end = week_dates(opener, period)
    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]

    plays: dict[str, set] = {}
    lo, hi = _regular_season_ids(season)
    for g in session.scalars(select(NhlSchedule).where(
            NhlSchedule.game_date >= start, NhlSchedule.game_date <= end,
            NhlSchedule.game_id >= lo, NhlSchedule.game_id < hi)):
        for tri in (g.home_tricode, g.away_tricode):
            plays.setdefault(tri, set()).add(g.game_date.isoformat())

    ctx = roster_engine._context(
        session, league_id=league_id, season=season, stats_season=stats_season,
        stats_source="espn", lineup_slot_counts=None, team_count=None)

    def cards_for(tid):
        entries = session.scalars(select(EspnRoster).filter_by(
            league_id=league_id, season=season, as_of_date=ctx.as_of,
            espn_team_id=tid)).all()
        return [roster_engine._card(ctx, ctx.players[e.player_id], e).as_dict()
                for e in entries if e.player_id in ctx.players
                and slot_for(int(e.lineup_slot or -1)) != "IR"]

    names = {t["team_id"]: t["name"]
             for t in standings(session, league_id=league_id, season=season)}
    started = any(d < today for d in days)
    my_cards = cards_for(team_id)
    results = week_results(ctx, days, today)
    mine = _side(my_cards, days, plays, slots, today, results)
    fa_cards = free_agent_cards(session, ctx, league_id, season)
    picks = pickups(fa_cards, my_cards, days, plays, slots, today)
    def named(side, tid, pts):
        side["team_id"] = tid
        side["name"] = names.get(tid)
        # Points so far only mean something once a night of the week has been
        # played; before that ESPN's 0.0 is "no games yet", not a score.
        side["actual"] = pts if started else None
        return side

    def built(tid, pts):
        return named(_side(cards_for(tid), days, plays, slots, today, results), tid, pts)

    named(mine, team_id, game.home_points if home else game.away_points)
    theirs = built(opp_id, game.away_points if home else game.home_points) if opp_id else None

    # Every other game this week, built the same way, so any matchup in the
    # league reads exactly like yours. A bye keeps `away` as None.
    others = session.scalars(select(FantasyMatchup).filter_by(
        league_id=league_id, season=season, as_of_date=as_of,
        matchup_period=period).where(FantasyMatchup.id != game.id).order_by(
            FantasyMatchup.id)).all()
    other_games = [{
        "home": built(g.home_team_id, g.home_points),
        "away": built(g.away_team_id, g.away_points) if g.away_team_id else None,
    } for g in others]

    return {
        "period": period,
        "start": start.isoformat(), "end": end.isoformat(),
        "days": [d.isoformat() for d in days],
        # The last date our schedule capture reaches. Short of `end`, the week's
        # games are undercounted and every total with them -- the page says so
        # rather than showing a confidently low number.
        "schedule_through": str(session.scalars(select(func.max(
            NhlSchedule.game_date))).first()),
        "slots": slots,
        "me": mine, "opponent": theirs,
        "other_games": other_games,
        "pickups": picks,
        # Full cards for pickups the Scouting list does not carry (no season
        # average, only ESPN's projection), so every pickup's name opens a
        # player screen.
        "extra_cards": [c for c in fa_cards if c["fpts_per_game"] is None
                        and c["player_id"] in {p["player_id"] for p in picks}],
    }
