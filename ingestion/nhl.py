"""NHL API ingestion — schedule and season stats.

NOTE: every request goes through ingestion.http, which sets the browser
User-Agent the NHL API requires. A default Python UA gets HTTP 403.

Two different hosts:
  api-web.nhle.com  — schedule, rosters, game detail
  api.nhle.com      — the /stats/rest reports (summary, realtime, timeonice)
"""

import json
from datetime import date, datetime

from ingestion.http import fetch_bytes, fetch_json
from ingestion.runner import record_unmapped
from store import raw
from store.mapper import SourceRow, resolve
from store.models import GoalieStat, NhlSchedule, NhlStat, Player
from store.upsert import upsert

SCHEDULE_URL = "https://api-web.nhle.com/v1/schedule/{start_date}"


def fetch_schedule_week(session, start_date: date):
    """Fetch the 7-day schedule window beginning at start_date, and land it."""
    url = SCHEDULE_URL.format(start_date=start_date.isoformat())
    return raw.land_or_replay(
        session,
        source="nhl",
        endpoint="schedule",
        params={"date": start_date.isoformat()},
        fetch=lambda: fetch_bytes(url),
    )


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def transform_schedule(session, payload) -> int:
    """Raw schedule payload -> nhl_schedule rows. Idempotent, keyed on game_id.

    NOTE: recon against a live payload (2026-09-01) found no per-game
    'gameDate' field — the NHL's date grouping lives at the day-container
    level (gameWeek[].date). That day-level date is still the NHL's own
    hockey-day bucket, not something derived from startTimeUTC, so it is
    used for every game in that day (Correction 11 still holds).
    """
    data = raw.load_json(payload)
    written = 0

    for day in data.get("gameWeek", []):
        game_date = date.fromisoformat(day["date"])
        for game in day.get("games", []):
            game_id = int(game["id"])
            # The NHL's season id joins the two calendar years (20252026); store
            # the END year (2026) that every other table uses, so a schedule <->
            # stats join on `season` actually matches instead of silently
            # returning zero rows. Inverse of fetch_report's int(f"{s-1}{s}").
            nhl_season = game.get("season")
            # flush: this site used session.get(), whose identity-map hit
            # quietly covered a hazard the shared SELECT does not. scripts
            # .ingest fetches SCHEDULE_WEEKS_AHEAD windows into ONE uncommitted
            # session, so a game landing in two of them is looked up twice, and
            # with autoflush=False the second lookup would miss the pending row
            # and die on the primary key. The windows step by exactly 7 days
            # and the NHL returns exactly 7 (checked on the 10/12, 10/19 and
            # 10/26 payloads: 7 days each, no shared game ids), so they do not
            # overlap today -- but that is an alignment, not a guarantee.
            upsert(session, NhlSchedule, {"game_id": game_id}, {
                # game_date is the NHL's own hockey day (gameWeek[].date) --
                # never derived from startTimeUTC, which rolls over for late
                # West-coast starts.
                "game_date": game_date,
                "home_tricode": game["homeTeam"]["abbrev"],
                "away_tricode": game["awayTeam"]["abbrev"],
                "start_time_utc": _parse_utc(game.get("startTimeUTC")),
                "state": game.get("gameState"),
                "season": nhl_season % 10000 if nhl_season else None,
            }, flush=True)
            written += 1

    return written


def ingest_schedule(session, start_date: date) -> int:
    """Fetch + land + transform one schedule window. Returns rows written."""
    payload = fetch_schedule_week(session, start_date)
    return transform_schedule(session, payload)


# ---------------------------------------------------------------------------
# Season stats: skaters need three reports joined on playerId (see module
# docstring). Goalies need only one, but gamesStarted must be stored rather
# than derived — GS != GP for goalies (relief appearances), and the §7.6
# goalie valuation model runs on projected starts.
# ---------------------------------------------------------------------------

STATS_URL = "https://api.nhle.com/stats/rest/en/{player_type}/{report}"
PAGE_SIZE = 100


def fetch_report(session, report: str, season: int, *, player_type: str = "skater"):
    """Fetch one full stats report, paging until exhausted, and land it.

    The API caps a page well below the ~977 skaters in a season, so this pages
    on `start` and lands the concatenated result as a single payload.

    gameTypeId=2 restricts to the regular season. Verified live 2026-09-02
    against Task 12's reconciliation gate: omitting it silently ADDS playoff
    totals on top of the regular season for any player whose team made the
    playoffs — e.g. Connor McDavid came back gamesPlayed=88 / goals=49
    instead of the regular-season 82 GP / 48 G that ESPN's fantasy actuals
    report (statSourceId 0, splitTypeId 0 — regular season only). Left
    unfiltered, this would poison every `NhlStat`/`GoalieStat` season total
    for a deep playoff run — exactly the "quietly poisons every projection
    downstream" failure mode §9 exists to catch, just from our own ingestion
    query rather than an ESPN stat renumbering.

    Paging termination does NOT rely solely on `total`: a page missing that
    key entirely used to fall back to `len(collected)`, which made
    `start >= total` true after the very first page regardless of how much
    data actually remained -- silently truncating the whole report to one
    page while still reporting success. Terminate on a short/empty page
    (the unambiguous "no more data" signal) OR on `total` when the API does
    supply it, whichever comes first.
    """
    season_id = int(f"{season - 1}{season}")
    url = STATS_URL.format(player_type=player_type, report=report)

    def _page_through() -> bytes:
        collected, start = [], 0
        while True:
            page = fetch_json(url, params={
                "limit": PAGE_SIZE,
                "start": start,
                "cayenneExp": f"seasonId={season_id} and gameTypeId=2",
            })
            rows = page.get("data", [])
            collected.extend(rows)
            total = page.get("total")
            start += PAGE_SIZE
            if not rows or len(rows) < PAGE_SIZE or (total is not None
                                                     and start >= total):
                break
        return json.dumps({"total": len(collected), "data": collected}).encode()

    return raw.land_or_replay(
        session,
        source="nhl",
        endpoint=f"{player_type}/{report}",
        params={"season": season_id},
        fetch=_page_through,
    )


def _rows_by_player(payload) -> dict[int, dict]:
    """Collapse a report to one row per player.

    A traded player (skater or goalie) gets MULTIPLE rows per playerId from
    the NHL API: one aggregate row for the season with comma-joined
    teamAbbrevs (e.g. 'LAK,TBL'), plus one row per team stint (e.g. just
    'TBL' for the games played after the trade). A plain dict comprehension
    keeps whichever row happens to come last and silently discards the
    season aggregate in favour of a partial stint — exactly the kind of
    plausible-but-wrong number this task is themed around.

    Resolve duplicates explicitly: prefer the row whose teamAbbrevs contains
    a comma, since that identifies the aggregate row precisely (by
    construction, only the season-total row spans more than one team). Fall
    back to the row with the higher gamesPlayed when neither/both rows have
    a comma — the same "more complete" signal without depending on comma
    formatting holding in every edge case.
    """
    best: dict[int, dict] = {}
    for row in raw.load_json(payload).get("data", []):
        player_id = int(row["playerId"])
        current = best.get(player_id)
        if current is None or _is_season_aggregate(row, current):
            best[player_id] = row
    return best


def _is_season_aggregate(candidate: dict, current: dict) -> bool:
    """True if candidate should replace current as the authoritative row."""
    candidate_multi = "," in (candidate.get("teamAbbrevs") or "")
    current_multi = "," in (current.get("teamAbbrevs") or "")
    if candidate_multi != current_multi:
        return candidate_multi
    return (candidate.get("gamesPlayed") or 0) > (current.get("gamesPlayed") or 0)


def _team(row: dict) -> str | None:
    """teamAbbrevs is comma-separated for traded players; take the current one."""
    value = row.get("teamAbbrevs") or ""
    return value.split(",")[-1].strip() or None


# Task 13 fix round 1, Finding 1: the NHL stats API's `positionCode` is a
# bare letter ('C', 'L', 'R', 'D') -- but store.espn_enums.position_for
# decodes ESPN's defaultPositionId to the conventional fantasy-hockey
# abbreviations ('C', 'LW', 'RW', 'D', 'G'). Both are written into the SAME
# Player.primary_position column, and store.mapper._narrow disambiguates
# same-name candidates with a literal (case-insensitive) string comparison
# on that column -- so unless both sources agree on the STRING, not just the
# real-world position, a winger or goalie created by one source can never be
# position-matched against a same-named candidate from the other. 'C' and
# 'D' already coincide; only the wing codes and the goalie literal needed a
# translation. ESPN's vocabulary was kept as canonical (not the NHL API's
# bare letters) because it is the more legible, already-conventional
# fantasy-hockey abbreviation set, and translating it requires touching only
# this one function plus one literal, versus reworking store.espn_enums'
# already cross-verified (Step 1 recon) POSITIONS table.
_POSITION_CODES = {"L": "LW", "R": "RW"}

# The NHL goalie report carries no positionCode at all (goalies aren't part
# of the skater positionCode enum) -- transform_goalie_stats writes this
# fixed literal instead. Kept as a module constant, not a repeated string
# literal, specifically so tests/test_mapper.py's vocabulary-parity test can
# pin it against store.espn_enums.position_for(5) without duplicating the
# value by hand.
GOALIE_POSITION = "G"


def _position_for_code(code: str | None) -> str | None:
    """Translate NHL's bare positionCode letter to the shared vocabulary.
    'C'/'D' pass through unchanged; unrecognized codes pass through as-is
    too (never fabricated), consistent with store.espn_enums.position_for
    never guessing an unknown id."""
    if code is None:
        return None
    return _POSITION_CODES.get(code, code)


def transform_skater_stats(session, summary, realtime, timeonice, *,
                           season: int, as_of, needs_review: list,
                           no_counterpart: list) -> int:
    """Join the three skater reports on playerId and write NhlStat rows.

    summary   goals, assists, points, shots, ppGoals, ppPoints, shPoints, GP
    realtime  hits, blockedShots            <- ~1/3 of skater value (§2.2)
    timeonice shifts, timeOnIce, timeOnIcePerGame
    """
    summaries = _rows_by_player(summary)
    realtimes = _rows_by_player(realtime)
    times = _rows_by_player(timeonice)
    written = 0

    for nhl_id, s in summaries.items():
        rt = realtimes.get(nhl_id, {})
        toi = times.get(nhl_id, {})

        row = SourceRow(source="nhl", source_id=nhl_id,
                        full_name=s["skaterFullName"], team_tricode=_team(s),
                        position=_position_for_code(s.get("positionCode")),
                        is_goalie=False)
        result = resolve(session, row)
        if result.player_id is None:
            record_unmapped(needs_review, no_counterpart, result, row)
            continue

        pp_goals = s.get("ppGoals")
        pp_points = s.get("ppPoints")
        upsert(
            session, NhlStat,
            {"player_id": result.player_id, "season": season, "split": "total",
             "source": "nhl", "as_of_date": as_of},
            {
                "games_played": s.get("gamesPlayed"),
                "goals": s.get("goals"),
                "assists": s.get("assists"),
                "points": s.get("points"),
                "plus_minus": s.get("plusMinus"),
                "pim": s.get("penaltyMinutes"),
                "shots_on_goal": s.get("shots"),
                "ppg": pp_goals,
                "ppp": pp_points,
                "ppa": (pp_points - pp_goals)
                       if pp_points is not None and pp_goals is not None else None,
                "shp": s.get("shPoints"),
                "shg": s.get("shGoals"),
                "gwg": s.get("gameWinningGoals"),
                "hits": rt.get("hits"),
                "blocks": rt.get("blockedShots"),
                "shifts": toi.get("shifts"),
                "toi_seconds": (int(toi["timeOnIce"])
                               if toi.get("timeOnIce") is not None else None),
                "atoi_seconds": toi.get("timeOnIcePerGame"),
            },
        )
        written += 1

    return written


def transform_goalie_stats(session, summary, *, season: int, as_of,
                           needs_review: list, no_counterpart: list) -> int:
    """Goalie season totals. gamesStarted is stored, never derived (§7.6)."""
    written = 0

    for nhl_id, g in _rows_by_player(summary).items():
        row = SourceRow(source="nhl", source_id=nhl_id,
                        full_name=g["goalieFullName"], team_tricode=_team(g),
                        position=GOALIE_POSITION, is_goalie=True)
        result = resolve(session, row)
        if result.player_id is None:
            record_unmapped(needs_review, no_counterpart, result, row)
            continue

        # Keep the hub flag honest — §7.6 scores goalies separately.
        player = session.get(Player, result.player_id)
        if not player.is_goalie:
            player.is_goalie = True

        upsert(
            session, GoalieStat,
            {"player_id": result.player_id, "season": season, "split": "total",
             "source": "nhl", "as_of_date": as_of},
            {
                "games_played": g.get("gamesPlayed"),
                "games_started": g.get("gamesStarted"),
                "wins": g.get("wins"),
                "losses": g.get("losses"),
                "ot_losses": g.get("otLosses"),
                "shutouts": g.get("shutouts"),
                "saves": g.get("saves"),
                "shots_against": g.get("shotsAgainst"),
                "goals_against": g.get("goalsAgainst"),
                "save_pct": g.get("savePct"),
                "gaa": g.get("goalsAgainstAverage"),
                "toi_seconds": (int(g["timeOnIce"])
                               if g.get("timeOnIce") is not None else None),
            },
        )
        written += 1

    return written


def season_as_of(season: int):
    """The as_of_date a season's TOTALS are stamped with.

    A finished season cannot change, so stamping its totals with the day we
    happened to fetch them is the capture-aware machinery pointed at immutable
    data. It is not harmless: a second `ingest --sources nhl --season 2026` run
    writes a whole second set of rows under a new date. That happened on
    2026-11-11 -- 2026 ended up with both 2026-09-23 and 2026-11-11, 906 dead
    rows sitting under the live 940 -- and it invents a capture history for a
    season that ended in April.

    So a completed season is stamped with the season itself. Same reasoning the
    project already applies to split "game" rows, whose as_of_date is the
    GAME's date because a finished game never changes; the re-capture then
    upserts the same row instead of adding one.

    The season BEING PLAYED keeps the clock. Its totals change every night, and
    "what did this player's line look like last Tuesday" is exactly the
    question the capture history exists to answer.
    """
    from league_settings import LAST_COMPLETE_SEASON
    from store.identity import hockey_day

    if season > LAST_COMPLETE_SEASON:
        return hockey_day()
    # 30 April of the year the season ended: after the regular season, before
    # the next one starts, and a fixed function of the season so a re-run is
    # idempotent rather than additive.
    return date(season, 4, 30)


def ingest_nhl_stats(session, season: int, *, needs_review: list,
                     no_counterpart: list) -> int:
    """Fetch, land and transform every NHL season stat report."""
    as_of = season_as_of(season)
    summary = fetch_report(session, "summary", season)
    realtime = fetch_report(session, "realtime", season)
    timeonice = fetch_report(session, "timeonice", season)
    goalies = fetch_report(session, "summary", season, player_type="goalie")

    total = transform_skater_stats(session, summary, realtime, timeonice,
                                   season=season, as_of=as_of,
                                   needs_review=needs_review,
                                   no_counterpart=no_counterpart)
    total += transform_goalie_stats(session, goalies, season=season, as_of=as_of,
                                    needs_review=needs_review,
                                    no_counterpart=no_counterpart)
    return total
