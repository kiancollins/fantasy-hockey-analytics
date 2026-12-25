"""NHL Edge — player and puck tracking (speed, distance, shot speed, zone
time, shot and save locations), each with the NHL's own league percentile.

    GET https://api-web.nhle.com/v1/edge/skater-detail/{nhl_id}/{YYYYYYYY}/2
    GET https://api-web.nhle.com/v1/edge/skater-zone-time/{nhl_id}/{YYYYYYYY}/2
    GET https://api-web.nhle.com/v1/edge/goalie-detail/{nhl_id}/{YYYYYYYY}/2
    GET https://api-web.nhle.com/v1/edge/goalie-5v5-detail/{nhl_id}/{YYYYYYYY}/2

Established against real payloads on 2026-10-02 (fixtures in tests/fixtures/
edge_*.json): one request per player per season, ~5 KB; season ids are the
NHL's 8-digit form (20252026); game type 2 is the regular season. A player
with no Edge data for that season (a rookie, a skater asked for as a goalie)
is a plain HTTP 404 -- stored as no rows, never as zeros.

Edge is keyed by the NHL's player id, so there is no name matching here: we
ask only about players whose hub row already carries an nhl_id.

Landed in data/raw (gitignored), not data/snapshots: ~1000 payloads a day, and
the season-to-date numbers are re-fetchable as of today. The edge_stats rows
keep a per-day history in the DB.
"""

import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import select

from ingestion.http import fetch_bytes
from store import raw
from store.models import EdgeStat, EspnRoster, Player

URL = "https://api-web.nhle.com/v1/edge/{kind}-{endpoint}/{nhl_id}/{season_id}/2"
# A request that keeps failing is retried this many times, then skipped and
# reported -- one slow response must not throw away a thousand good ones. More
# than MAX_FAILED_SHARE of requests failing is not flakiness; the run fails.
ATTEMPTS = 3
MAX_FAILED_SHARE = 0.05


class EdgeFetchFailed(RuntimeError):
    """Too many Edge requests failed for the run to count as a capture."""


def season_id(season: int) -> str:
    """Our END-year season (2026) -> the NHL's 8-digit id (20252026)."""
    return f"{season - 1}{season}"


def _triple(block: dict | None, value_key: str, pct_key: str = "percentile",
            avg_key: str = "leagueAvg", avg_sub: str | None = None):
    if not block or block.get(value_key) is None:
        return None
    avg = block.get(avg_key)
    if isinstance(avg, dict):
        avg = avg.get(avg_sub or value_key)
    return block.get(value_key), block.get(pct_key), avg


def skater_metrics(data: dict) -> dict[str, tuple]:
    """metric -> (value, percentile, league_avg), from a skater-detail payload.
    Imperial units (mph, miles), as the NHL shows them to North American fans."""
    out: dict[str, tuple] = {}
    speed = data.get("skatingSpeed") or {}
    pairs = {
        "speed_max": _triple(speed.get("speedMax"), "imperial"),
        "bursts_over_20": _triple(speed.get("burstsOver20"), "value"),
        "distance_total": _triple(data.get("totalDistanceSkated"), "imperial"),
        "distance_max_game": _triple(data.get("distanceMaxGame"), "imperial"),
        "shot_speed_max": _triple(data.get("topShotSpeed"), "imperial"),
    }
    zone = data.get("zoneTimeDetails") or {}
    for metric, stem in (("oz_pct", "offensiveZone"), ("oz_ev_pct", "offensiveZoneEv"),
                         ("nz_pct", "neutralZone"), ("dz_pct", "defensiveZone")):
        if zone.get(f"{stem}Pctg") is not None:
            pairs[metric] = (zone[f"{stem}Pctg"], zone.get(f"{stem}Percentile"),
                             zone.get(f"{stem}LeagueAvg"))
    for loc in data.get("sogSummary") or []:
        code = loc.get("locationCode")
        for metric, key in (("shots", "shots"), ("goals", "goals"),
                            ("shooting_pct", "shootingPctg")):
            if loc.get(key) is not None:
                pairs[f"{metric}_{code}"] = (loc[key], loc.get(f"{key}Percentile"),
                                             loc.get(f"{key}LeagueAvg"))
    for metric, triple in pairs.items():
        if triple is not None:
            out[metric] = triple
    return out


def goalie_metrics(data: dict) -> dict[str, tuple]:
    """metric -> (value, percentile, league_avg), from a goalie-detail payload.
    The NHL's percentiles are already oriented so higher is better: a GAA of
    2.50 against a 2.99 league average sits at the 90th (Shesterkin 2025-26)."""
    out: dict[str, tuple] = {}
    stats = data.get("stats") or {}
    for metric, key in (("gaa", "goalsAgainstAvg"), ("games_above_900", "gamesAbove900"),
                        ("goal_diff_per60", "goalDifferentialPer60"),
                        ("goal_support", "goalSupportAvg"), ("point_pct", "pointPctg")):
        triple = _triple(stats.get(key), "value")
        if triple is not None:
            out[metric] = triple
    for loc in data.get("shotLocationSummary") or []:
        code = loc.get("locationCode")
        for metric, key in (("save_pct", "savePctg"), ("saves", "saves"),
                            ("goals_against", "goalsAgainst")):
            if loc.get(key) is not None:
                out[f"{metric}_{code}"] = (loc[key], loc.get(f"{key}Percentile"),
                                           loc.get(f"{key}LeagueAvg"))
    return out


def zone_metrics(data: dict) -> dict[str, tuple]:
    """metric -> (value, percentile, league_avg), from a skater-zone-time payload.

    Zone STARTS are deployment -- where the coach sends him out -- and carry
    no league average in the payload. Zone TIME is split by strength
    (all/es/pp/pk). For defensive-zone numbers the NHL's percentile is already
    flipped so less is better: McDavid's 22.8% PP defensive-zone time is the
    97th (2025-26), so percentiles are stored exactly as sent."""
    out: dict[str, tuple] = {}
    starts = data.get("zoneStarts") or {}
    for metric, stem in (("oz_start_pct", "offensiveZoneStarts"),
                         ("nz_start_pct", "neutralZoneStarts"),
                         ("dz_start_pct", "defensiveZoneStarts")):
        if starts.get(f"{stem}Pctg") is not None:
            out[metric] = (starts[f"{stem}Pctg"], starts.get(f"{stem}PctgPercentile"), None)
    for row in data.get("zoneTimeDetails") or []:
        code = row.get("strengthCode")
        for zone, stem in (("oz", "offensiveZone"), ("nz", "neutralZone"), ("dz", "defensiveZone")):
            if row.get(f"{stem}Pctg") is not None:
                out[f"{zone}_pct_{code}"] = (row[f"{stem}Pctg"], row.get(f"{stem}Percentile"),
                                             row.get(f"{stem}LeagueAvg"))
    return out


def goalie_5v5_metrics(data: dict) -> dict[str, tuple]:
    """metric -> (value, percentile, league_avg), from a goalie-5v5-detail
    payload. 5-on-5 save % strips out his team's penalty kill; "close" is
    5-on-5 with the score within a goal (or tied in the third)."""
    out: dict[str, tuple] = {}
    d = data.get("savePctg5v5Details") or {}
    for metric, key in (("save_pct_5v5", "savePctg"), ("save_pct_5v5_close", "savePctgClose"),
                        ("shots_5v5", "shots"), ("shots_per60_5v5", "shotsPer60")):
        triple = _triple(d.get(key), "value")
        if triple is not None:
            out[metric] = triple
    return out


# Per position: (endpoint, parser, marker metrics). A finished season counts as
# fetched for an endpoint once the player has any of its marker metrics.
ENDPOINTS = {
    "skater": [("detail", skater_metrics, ("speed_max", "shots_all", "oz_pct")),
               ("zone-time", zone_metrics, ("oz_start_pct", "oz_pct_all"))],
    "goalie": [("detail", goalie_metrics, ("save_pct_all", "gaa")),
               ("5v5-detail", goalie_5v5_metrics, ("save_pct_5v5", "shots_5v5"))],
}


def fetch(nhl_id: int, season: int, *, goalie: bool, endpoint: str = "detail",
          sleep=time.sleep) -> bytes | None:
    """The payload, or None when Edge has nothing for him that season (404).

    A timeout or a server error is retried with a short backoff; a 404 is an
    answer, not a failure, and is never retried."""
    url = URL.format(kind="goalie" if goalie else "skater", endpoint=endpoint,
                     nhl_id=nhl_id, season_id=season_id(season))
    for attempt in range(ATTEMPTS):
        try:
            return fetch_bytes(url)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if e.code < 500 or attempt == ATTEMPTS - 1:
                raise
        except (TimeoutError, urllib.error.URLError):
            if attempt == ATTEMPTS - 1:
                raise
        sleep(2 ** attempt)


def transform(session, payload, *, player_id: int, season: int, goalie: bool,
              as_of, endpoint: str = "detail") -> int:
    """One landed payload -> edge_stats rows. Idempotent per day."""
    data = raw.load_json(payload)
    parser = dict((e, f) for e, f, _ in ENDPOINTS["goalie" if goalie else "skater"])[endpoint]
    metrics = parser(data)
    written = 0
    for metric, (value, pct, avg) in metrics.items():
        keys = dict(player_id=player_id, season=season, metric=metric, as_of_date=as_of)
        row = session.scalars(select(EdgeStat).filter_by(**keys)).first()
        if row is None:
            row = EdgeStat(**keys)
            session.add(row)
        row.value, row.percentile, row.league_avg = value, pct, avg
        written += 1
    # The session is autoflush=False: without this, a second pass over the same
    # player and day before a commit misses these rows in its existence check
    # and dies on the UNIQUE constraint (CLAUDE.md, "Session semantics").
    session.flush()
    return written


def players_to_fetch(session) -> list[Player]:
    """Everyone the dashboards can show: on a roster or the free-agent list of
    either league in its newest capture, with an NHL id to ask about."""
    from sqlalchemy import func
    ids: set[int] = set()
    for (league_id,) in session.execute(select(EspnRoster.league_id).distinct()):
        latest = session.scalars(select(func.max(EspnRoster.as_of_date)).filter_by(
            league_id=league_id)).first()
        ids |= set(session.scalars(select(EspnRoster.player_id).filter_by(
            league_id=league_id, as_of_date=latest)))
    return list(session.scalars(select(Player).where(
        Player.player_id.in_(ids), Player.nhl_id.is_not(None))))


def _has_season(session, season: int, markers) -> set[int]:
    return set(session.scalars(select(EdgeStat.player_id).filter_by(season=season).where(
        EdgeStat.metric.in_(markers)).distinct()))


def ingest_edge(session, seasons: list[tuple[int, bool]], *, as_of,
                workers: int = 8) -> int:
    """Fetch and store Edge for every player the dashboards show.

    `seasons` is [(season, refresh)]: a refresh season is fetched every day
    (the one being played); a finished one only for players who have no rows
    for it yet, since its numbers no longer change.
    """
    players = players_to_fetch(session)
    jobs = []
    for season, refresh in seasons:
        for kind, endpoints in ENDPOINTS.items():
            for endpoint, _, markers in endpoints:
                done = set() if refresh else _has_season(session, season, markers)
                jobs += [(p, season, endpoint) for p in players
                         if bool(p.is_goalie) == (kind == "goalie")
                         and p.player_id not in done]

    if raw.is_replaying():
        # Edge is the one source that cannot go through raw.land_or_replay():
        # it fetches in a thread pool and a Session cannot cross threads, so
        # the landed payload has to be resolved here on the main thread.
        #
        # A missing payload is SKIPPED rather than raising ReplayMiss, which is
        # the opposite of every other source. That is not a shortcut: a player
        # with no Edge tracking is a 404 that lands nothing by design, so "no
        # payload" is this source's normal empty case rather than evidence that
        # the capture never ran.
        written = 0
        for p, season, endpoint in jobs:
            kind = "goalie" if p.is_goalie else "skater"
            payload = raw.latest(session, "nhl_edge", f"{kind}-{endpoint}",
                                 {"nhl_id": p.nhl_id, "season": season})
            if payload is None:
                continue
            written += transform(session, payload, player_id=p.player_id,
                                 season=season, goalie=bool(p.is_goalie),
                                 as_of=as_of, endpoint=endpoint)
        return written

    def get(job):
        p, season, endpoint = job
        try:
            return job, fetch(p.nhl_id, season, goalie=bool(p.is_goalie),
                              endpoint=endpoint), None
        except Exception as exc:  # noqa: BLE001 -- counted and reported below
            return job, None, exc

    written = 0
    failed: list[str] = []
    # Fetch in parallel; land and transform on this thread -- a Session is not
    # safe to share across threads.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for (p, season, endpoint), body, exc in pool.map(get, jobs):
            if exc is not None:
                failed.append(f"{p.full_name} ({season} {endpoint}): {type(exc).__name__}")
                continue
            if body is None:
                continue
            kind = "goalie" if p.is_goalie else "skater"
            payload = raw.land(session, source="nhl_edge", endpoint=f"{kind}-{endpoint}",
                               params={"nhl_id": p.nhl_id, "season": season}, body=body)
            written += transform(session, payload, player_id=p.player_id, season=season,
                                 goalie=bool(p.is_goalie), as_of=as_of, endpoint=endpoint)
    if failed:
        print(f"[edge] {len(failed)} of {len(jobs)} request(s) failed after "
              f"{ATTEMPTS} tries, skipped: {', '.join(failed[:10])}"
              + (f" (+{len(failed) - 10} more)" if len(failed) > 10 else ""))
        if len(failed) > MAX_FAILED_SHARE * len(jobs):
            raise EdgeFetchFailed(f"{len(failed)} of {len(jobs)} Edge requests failed")
    return written
