"""A player's recent games for the schedule panel: his team's last few
regular-season games, each either what he scored or why he has no line.

The game list comes from the NHL schedule, not from his stat lines, so a game
he sat out is still there -- a line that is absent is a game he did not play,
never a zero. Why he did not play is read off the injury report: on it that
day (and not yet past his expected return) is "inj"; otherwise "dnp" -- a
backup goalie's night off, a healthy scratch.
"""

from bisect import bisect_right
from datetime import date

from sqlalchemy import select

from engine import scoring
from store.models import GoalieStat, Injury, NhlSchedule, NhlStat

GAME_SPLIT = "game"          # see ingestion.espn.GAME_SPLIT
RECENT = 5


def game_lines(session, season: int) -> dict[int, dict[date, object]]:
    """player_id -> {game date: stat row} for every game line we hold."""
    out: dict[int, dict[date, object]] = {}
    for model in (NhlStat, GoalieStat):
        for row in session.scalars(select(model).filter_by(
                season=season, split=GAME_SPLIT, source="espn")):
            out.setdefault(row.player_id, {})[row.as_of_date] = row
    return out


def team_games(session, season: int, before: date) -> dict[str, list[dict]]:
    """tricode -> his team's regular-season games before `before`, newest first."""
    from engine.matchup import _regular_season_ids   # matchup imports roster
    lo, hi = _regular_season_ids(season)
    out: dict[str, list[dict]] = {}
    for g in session.scalars(select(NhlSchedule).where(
            NhlSchedule.game_id >= lo, NhlSchedule.game_id < hi,
            NhlSchedule.game_date < before).order_by(NhlSchedule.game_date.desc())):
        for side, opp, home in ((g.home_tricode, g.away_tricode, True),
                                (g.away_tricode, g.home_tricode, False)):
            if side:
                out.setdefault(side, []).append(
                    {"date": g.game_date, "opponent": opp, "home": home})
    return out


class InjuryHistory:
    """Was a player on the injury report on a given day? Answered from the
    newest snapshot on or before that day, so a day we did not capture falls
    back to the last one we did -- and a player past his expected return
    date counts as back."""

    def __init__(self, session):
        self.by_day: dict[date, dict[int, Injury]] = {}
        for row in session.scalars(select(Injury)):
            self.by_day.setdefault(row.as_of_date, {})[row.player_id] = row
        self.days = sorted(self.by_day)

    def injured(self, player_id: int, day: date) -> bool:
        i = bisect_right(self.days, day)
        if i == 0:
            return False
        row = self.by_day[self.days[i - 1]].get(player_id)
        return row is not None and (row.return_date is None or day < row.return_date)


def recent(player_id: int, team: str | None, *, lines: dict, schedule: dict,
           injuries: InjuryHistory, vector: dict, goalie: bool,
           limit: int = RECENT) -> list[dict]:
    """His team's last `limit` games: fpts where he played, else why not."""
    mine = lines.get(player_id, {})
    out = []
    for g in (schedule.get(team) or [])[:limit]:
        row = mine.get(g["date"])
        if row is not None:
            pts = scoring.points_from_row(row, vector,
                                          player_type="goalie" if goalie else "skater")
            out.append({**g, "date": g["date"].isoformat(), "fpts": round(pts, 2),
                        "status": "played"})
        else:
            out.append({**g, "date": g["date"].isoformat(), "fpts": None,
                        "status": "inj" if injuries.injured(player_id, g["date"]) else "dnp"})
    return out
