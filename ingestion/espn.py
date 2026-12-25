"""ESPN fantasy ingestion — settings, rosters, free agents, and the market view.

espn_api is used for convenience reads elsewhere, but NOT here: its hockey
Player class exposes no ownership/ADP attributes (verified 2026-09-01), so the
market view must hit the read API directly. Doing settings the same way keeps
one auth path.
"""

import json
import sys

from sqlalchemy import select

import config
from ingestion.http import fetch_bytes
from league_settings import SEASON
from store import raw
from ingestion.runner import record_unmapped
from store.espn_enums import position_for, tricode_for
from store.mapper import SourceRow, resolve
from store.models import (DraftPick, EspnMarket, EspnRoster, FantasyMatchup,
                          FantasyTeam, GoalieStat, LeagueSettings, NhlStat,
                          Player)
from ingestion.nhl import season_as_of
from store.upsert import upsert
from store.stat_dictionary import STAT_DICTIONARY

# Stats we persist from ESPN — every stored StatDef for the position,
# precomputed once. The dictionary is the single source of truth for
# statId -> column, so neither list is hand-maintained here.
_ESPN_SKATER_STATS = [
    d for (_sid, ptype), d in STAT_DICTIONARY.items()
    if ptype == "skater" and d.stored
]
_ESPN_GOALIE_STATS = [
    d for (_sid, ptype), d in STAT_DICTIONARY.items()
    if ptype == "goalie" and d.stored
]

ESPN_BASE = (
    "https://lm-api-reads.fantasy.espn.com/apis/v3/games/fhl"
    "/seasons/{season}/segments/0/leagues/{league_id}"
)


def espn_headers(extra_filter: dict | None = None) -> dict:
    """Auth headers. Cookies authenticate the ACCOUNT, not the league — the
    same pair works for both leagues (§6)."""
    headers = {"Cookie": f"espn_s2={config.ESPN_S2}; SWID={config.SWID}"}
    if extra_filter:
        headers["X-Fantasy-Filter"] = json.dumps(extra_filter)
    return headers


def fetch_league_view(session, league, season: int, view: str, *,
                      extra_filter: dict | None = None, snapshot: bool = False):
    """Fetch one ESPN view for one league and land it."""
    url = ESPN_BASE.format(season=season, league_id=league.league_id)
    return raw.land_or_replay(
        session,
        source="espn",
        endpoint=f"{league.key}/{view}",
        params={"league_id": league.league_id, "season": season, "view": view},
        fetch=lambda: fetch_bytes(url, params={"view": view},
                                  headers=espn_headers(extra_filter)),
        snapshot=snapshot,
    )


def market_filter(limit: int = 2000) -> dict:
    """X-Fantasy-Filter for kona_player_info, sorted by ownership descending."""
    return {
        "players": {
            "limit": limit,
            "sortPercOwned": {"sortAsc": False, "sortPriority": 1},
        }
    }


def fetch_market(session, league, season: int, *, limit: int = 2000):
    """Fetch the market view for one league. SNAPSHOT-CRITICAL (§4.2):
    ownership % cannot be retrieved retroactively."""
    return fetch_league_view(session, league, season, "kona_player_info",
                             extra_filter=market_filter(limit), snapshot=True)


class ScoringVectorMissing(RuntimeError):
    """Raised when the payload has no usable scoring configuration.

    An empty scoring vector would make every downstream projection silently
    zero (§7.3) — a structural ESPN rename of scoringSettings/scoringItems
    must fail loudly at ingest time, not degrade into `{}` for a later task
    to notice.
    """


def _scoring_vector(settings: dict) -> dict[str, float]:
    """statId -> points, from ESPN's scoringItems.

    Individual malformed items already raise (statId/points are hard-
    subscripted below); this guards the two ways the PARENT keys could go
    missing or get renamed without any single item ever being malformed.
    """
    if "scoringSettings" not in settings:
        raise ScoringVectorMissing(
            "settings.scoringSettings is missing from the payload"
        )
    scoring_settings = settings["scoringSettings"]
    if "scoringItems" not in scoring_settings:
        raise ScoringVectorMissing(
            "settings.scoringSettings.scoringItems is missing from the payload"
        )
    items = scoring_settings["scoringItems"]
    vector = {str(item["statId"]): float(item["points"]) for item in items}
    if not vector:
        raise ScoringVectorMissing(
            "settings.scoringSettings.scoringItems was present but empty"
        )
    return vector


def transform_league_settings(session, payload, *, league_id: int,
                              season: int) -> LeagueSettings:
    """Persist the scoring vector and league shape for this (league, season).

    team_count is READ from the payload, never assumed — dynasty expands
    9 -> 10 in 2027 (§7.4).

    NOTE (2026-09-01 recon): the mSettings view carries no "teams" array at
    all, so team_count falls through to settings.size for this view. Also,
    keeperCountFuture lives under settings.draftSettings, NOT
    settings.rosterSettings as originally assumed — confirmed against the
    live payload before writing this.
    """
    data = raw.load_json(payload)
    settings = data.get("settings", {})
    roster = settings.get("rosterSettings", {})
    schedule = settings.get("scheduleSettings", {})
    acquisition = settings.get("acquisitionSettings", {})
    draft = settings.get("draftSettings", {})

    team_count = len(data.get("teams") or []) or settings.get("size")

    row = upsert(session, LeagueSettings,
                 {"league_id": league_id, "season": season})

    row.name = settings.get("name", "")
    row.team_count = team_count
    row.roster_slots_json = json.dumps(roster.get("lineupSlotCounts", {}))
    row.scoring_json = json.dumps(_scoring_vector(settings))
    row.keeper_count = draft.get("keeperCountFuture")
    row.matchup_periods = schedule.get("matchupPeriodCount")
    row.playoff_team_count = schedule.get("playoffTeamCount")
    row.waiver_period_days = acquisition.get("waiverHours", 0) // 24 or None
    # False in both leagues -> rolling priority, not FAAB (resolved 2026-08-18).
    row.uses_acquisition_budget = acquisition.get("isUsingAcquisitionBudget")

    return row


def _release_dropped(session, *, league_id: int, season: int, as_of,
                     seen_team_ids: set, seen_player_ids: set) -> int:
    """Flip rows this payload no longer rosters back to unrostered.

    transform_rosters() upserts only the players ESPN *sends*, so a player
    absent from the payload keeps whatever row an earlier run wrote. Across
    days that is harmless -- a new as_of_date starts empty and the engine reads
    max(as_of_date). Within ONE day it is not: the scheduled 10 AM capture plus
    any manual ingest both write as_of_date=today, so a player dropped between
    them stays on the team. Seen live on 2026-10-06: Ekman-Larsson was dropped
    for Spurgeon in redraft, both captures recorded the truth, and the
    dashboard showed both men on the roster because nothing cleared the first
    row.

    Scoped to the fantasy teams this payload actually contains. ESPN omits
    teams that have not drafted (which is why settings.size, not len(teams), is
    authoritative for team count), and an omitted team must keep its roster
    rather than have it wiped by a payload that never mentioned it.

    The row is flipped, not deleted: the capture itself is the thing this
    project exists to preserve, and "was unrostered as of today" is the true
    statement. transform_free_agents() runs after this and fills in the
    accurate status for anyone ESPN now lists as FREEAGENT/WAIVERS.

    An empty seen_team_ids needs no guard: IN () is already a false predicate,
    so a payload carrying no teams at all releases nobody.
    """
    stale = session.scalars(
        select(EspnRoster).where(
            EspnRoster.league_id == league_id,
            EspnRoster.season == season,
            EspnRoster.as_of_date == as_of,
            EspnRoster.espn_team_id.in_(seen_team_ids),
            EspnRoster.player_id.notin_(seen_player_ids),
        )
    ).all()

    for row in stale:
        row.espn_team_id = None
        row.fantasy_team_name = None
        row.is_free_agent = True
        row.lineup_slot = None
        row.acquisition_type = None
    return len(stale)


def transform_rosters(session, payload, *, league_id: int, season: int,
                      as_of, needs_review: list, no_counterpart: list) -> int:
    """Land one roster snapshot per league per day (Blocker 1 + Blocker 2)."""
    data = raw.load_json(payload)
    written = 0
    seen_team_ids: set = set()
    seen_player_ids: set = set()

    for team in data.get("teams", []):
        team_id = team.get("id")
        if team_id is not None:
            seen_team_ids.add(team_id)
        # Confirmed against the untrimmed live capture: mRoster team objects
        # carry no "name" field at all (always None), so this is always "".
        # espn_team_id (above) is what actually identifies the fantasy team;
        # kept as its own column rather than removed in case a future ESPN
        # view (e.g. mTeam) starts populating it.
        team_name = team.get("name") or ""
        for entry in team.get("roster", {}).get("entries", []):
            player = entry.get("playerPoolEntry", {}).get("player", {})
            position = position_for(player.get("defaultPositionId"))
            row = SourceRow(
                source="espn",
                source_id=player.get("id"),
                full_name=player.get("fullName", ""),
                team_tricode=tricode_for(player.get("proTeamId")),
                position=position,
                is_goalie=position == "G",
            )
            result = resolve(session, row)
            if result.player_id is None:
                record_unmapped(needs_review, no_counterpart, result, row)
                continue

            record = upsert(session, EspnRoster, {
                "league_id": league_id, "player_id": result.player_id,
                "season": season, "as_of_date": as_of})
            record.espn_team_id = team_id
            record.fantasy_team_name = team_name
            # This player IS on a roster. mRoster lists only rostered players;
            # the unrostered pool comes from the kona view instead, via
            # transform_free_agents() below.
            record.is_free_agent = False
            record.lineup_slot = str(entry.get("lineupSlotId", ""))
            record.acquisition_type = entry.get("acquisitionType")
            record.injury_status = player.get("injuryStatus")

            # eligible_slots lives on the hub player, not the roster row. Stored
            # as a csv of ESPN's raw lineupSlotId codes (e.g. "3,0,6,7,8");
            # decoding them to slot names needs a verified slot map (a separate
            # follow-up) — we do not guess it here.
            eligible = player.get("eligibleSlots") or []
            if eligible:
                hub = session.get(Player, result.player_id)
                hub.eligible_slots = ",".join(str(s) for s in eligible)

            seen_player_ids.add(result.player_id)
            written += 1

    # The new rows must be visible to the reconcile query below, and the
    # session is autoflush=False (see CLAUDE.md "Session semantics").
    session.flush()
    _release_dropped(session, league_id=league_id, season=season, as_of=as_of,
                     seen_team_ids=seen_team_ids,
                     seen_player_ids=seen_player_ids)

    return written


def ingest_league(session, league, season: int, *, needs_review: list,
                  no_counterpart: list) -> int:
    """Settings + rosters for one league. Rosters are snapshot-critical."""
    from store.identity import hockey_day

    as_of = hockey_day()
    settings_payload = fetch_league_view(session, league, season, "mSettings")
    transform_league_settings(session, settings_payload,
                              league_id=league.league_id, season=season)

    roster_payload = fetch_league_view(session, league, season, "mRoster",
                                       snapshot=True)
    return transform_rosters(session, roster_payload, league_id=league.league_id,
                             season=season, as_of=as_of, needs_review=needs_review,
                             no_counterpart=no_counterpart)


def _projection(player: dict, season: int) -> dict | None:
    """ESPN's own projection block: statSourceId 1 (0 is actuals), the
    season-total entry specifically (statSplitTypeId 0, scoringPeriodId 0),
    for THIS season.

    Each filter guards a real duplicate. ESPN returns a per-scoring-period
    projection alongside the season-total one once the season is underway.
    And it keeps LAST season's projection in the same array: in the 2027
    capture Brayden Point carries both a 2027 block (142.9) and a 2026 one
    (181.8). Taking the first match without the season filter only picked the
    right one because ESPN happens to list the newer season first."""
    for stat in player.get("stats") or []:
        if (stat.get("statSourceId") == 1
                and stat.get("statSplitTypeId") == 0
                and stat.get("scoringPeriodId") == 0
                and stat.get("seasonId") == season):
            return stat
    return None


def _projected_points(player: dict, season: int) -> float | None:
    block = _projection(player, season)
    return block.get("appliedTotal") if block else None


def _projected_games(player: dict, season: int) -> float | None:
    """Projected games played: statId 30 in the projection block, established
    against the real 2027 payload -- Barkov 72, McKenna 72, Point 84, and
    appliedTotal / stat 30 reproduces ESPN's own appliedAverage for each
    (2.049, 1.417, 1.701). None, not 0, when ESPN does not say."""
    block = _projection(player, season)
    if not block:
        return None
    return (block.get("stats") or {}).get("30")


def _jersey(player: dict) -> str | None:
    """ESPN's sweater number, or None when he has not got one.

    Established on the 2026-10-06 kona capture (1700 players per league):
    `jersey` is always a string of digits, present on 1624, and absent on 76 --
    prospects and retirees (Michael Hage, Cole Eiserman, Dennis Wideman). Of the
    1624, twelve carry the literal "0": Augustine, Gajan, Gulyayev, Strbak and
    nine other unsigned juniors. The NHL does not permit 0 (or 00) on a sweater,
    so that is ESPN's placeholder for "unassigned", not a measurement -- storing
    it would render a real number 0 on the card and sort ahead of #1. Absent is
    not zero (see CLAUDE.md), so "0" becomes None.

    Only kona_player_info carries the field at all; the mRoster player object
    has no jersey key, which is why this is read on the market pass.
    """
    value = (player.get("jersey") or "").strip()
    if not value or value.lstrip("0") == "":
        return None
    return value


def transform_market(session, payload, *, league_id: int, as_of,
                     needs_review: list, no_counterpart: list,
                     season: int = SEASON) -> int:
    """Ownership %, ADP and ESPN's projection -> espn_market rows."""
    data = raw.load_json(payload)
    written = 0

    for entry in data.get("players", []):
        player = entry.get("player") or {}
        ownership = player.get("ownership") or {}

        position = position_for(player.get("defaultPositionId"))
        row = SourceRow(
            source="espn",
            source_id=player.get("id"),
            full_name=player.get("fullName", ""),
            team_tricode=tricode_for(player.get("proTeamId")),
            position=position,
            is_goalie=position == "G",
        )
        result = resolve(session, row)
        if result.player_id is None:
            record_unmapped(needs_review, no_counterpart, result, row)
            continue

        # The sweater number lives on the hub, not the market row: it is a fact
        # about the player, not about this league's market, and kona is the only
        # payload that carries it. Same shape as the eligible_slots hub write in
        # transform_rosters().
        jersey = _jersey(player)
        if jersey is not None:
            hub = session.get(Player, result.player_id)
            hub.jersey = jersey

        ranks = (player.get("draftRanksByRankType") or {}).get("STANDARD") or {}

        # flush: two ESPN records can resolve to ONE player (a duplicate
        # record folded by a `same` verdict -- Legault, 2026-10-02). Without it
        # the second one's existence check misses the first's row
        # (autoflush=False) and the commit dies on the UNIQUE constraint, which
        # took the whole espn source down on 2026-10-04.
        upsert(session, EspnMarket, {
            "league_id": league_id, "player_id": result.player_id,
            "season": season, "as_of_date": as_of}, {
            "percent_owned": ownership.get("percentOwned"),
            "percent_started": ownership.get("percentStarted"),
            "percent_change": ownership.get("percentChange"),
            "adp": ownership.get("averageDraftPosition"),
            "adp_percent_change": ownership.get("averageDraftPositionPercentChange"),
            "auction_value_average": ownership.get("auctionValueAverage"),
            "average_draft_position_pick": ranks.get("rank"),
            "espn_projected_points": _projected_points(player, season),
            "espn_projected_games": _projected_games(player, season),
        }, flush=True)
        written += 1

    return written


# ESPN's own words for "not on a fantasy roster". Both mean claimable, so both
# become is_free_agent=True; only ONTEAM is owned. Seen in live payloads:
# FREEAGENT and ONTEAM (the offseason has nobody on waivers). WAIVERS is listed
# because the espn_rosters.espn_team_id comment already treats waiver players as
# unrostered -- it is not a guess about a status we have never seen, it is the
# in-season half of the same state.
_UNROSTERED_STATUSES = frozenset({"FREEAGENT", "WAIVERS"})


def transform_free_agents(session, payload, *, league_id: int, season: int,
                          as_of, needs_review: list, no_counterpart: list) -> int:
    """The unrostered pool -> espn_rosters with is_free_agent=True.

    mRoster only ever lists players who are ON a roster, so without this the
    waiver/streaming scanner has no pool to scan: the column exists but nothing
    can produce the state it describes. The kona view is the one that carries
    every player with a `status`, which is why this runs off that payload
    rather than the roster one.

    Rostered players are left entirely to transform_rosters(), which runs first
    and writes a richer row (lineup slot, acquisition type, fantasy team). If a
    row already exists for this key we leave it alone, because mRoster is the
    authoritative roster view: a player dropped between the two fetches would
    otherwise have their roster row overwritten by a thinner free-agent one.
    That guard used to double as the only thing standing between a same-day
    re-capture and a corrupted roster; it no longer carries that weight, since
    transform_rosters() now releases the players its own payload stopped
    listing (_release_dropped).
    """
    data = raw.load_json(payload)
    written = 0
    unknown_statuses: set[str] = set()

    for entry in data.get("players", []):
        status = entry.get("status")
        if status == "ONTEAM":
            continue
        if status not in _UNROSTERED_STATUSES:
            # Do not silently drop a status ESPN has newly invented, and do not
            # guess that it means claimable either.
            unknown_statuses.add(str(status))
            continue

        player = entry.get("player") or {}
        position = position_for(player.get("defaultPositionId"))
        row = SourceRow(
            source="espn", source_id=player.get("id"),
            full_name=player.get("fullName", ""),
            team_tricode=tricode_for(player.get("proTeamId")),
            position=position, is_goalie=position == "G",
        )
        result = resolve(session, row)
        if result.player_id is None:
            record_unmapped(needs_review, no_counterpart, result, row)
            continue

        existing = session.scalars(
            select(EspnRoster).filter_by(
                league_id=league_id, player_id=result.player_id,
                season=season, as_of_date=as_of)
        ).first()
        if existing is not None:
            continue  # transform_rosters already claimed this key

        record = EspnRoster(
            league_id=league_id, player_id=result.player_id,
            season=season, as_of_date=as_of)
        # NULL espn_team_id is what the column comment defines as unrostered.
        record.espn_team_id = None
        record.fantasy_team_name = None
        record.is_free_agent = True
        record.injury_status = player.get("injuryStatus")

        # Same hub write transform_rosters does, for the same reason: the
        # streaming scanner needs the pool's slot eligibility, not just the
        # rostered players'. Raw ESPN lineupSlotId codes, undecoded.
        eligible = player.get("eligibleSlots") or []
        if eligible:
            hub = session.get(Player, result.player_id)
            hub.eligible_slots = ",".join(str(s) for s in eligible)

        session.add(record)
        session.flush()   # see the flush note in transform_espn_stats
        written += 1

    if unknown_statuses:
        print(f"[espn] league {league_id}: unrecognized roster status(es) "
              f"{sorted(unknown_statuses)} — those players were not captured "
              f"as free agents", file=sys.stderr)

    return written


# ESPN's statSplitTypeId -> our NhlStat.split / GoalieStat.split value.
# Decoded from the live payload, not assumed. Across the 641 players with >=40
# GP in the dynasty capture, the windows nest strictly -- split 1 <= 2 <= 3 <=
# total for BOTH games played and goals, 641/641 -- which is what proves they
# are progressively wider windows rather than unrelated slices. Their MAXIMUM
# games pin the widths: 4, 9 and 16, exactly what 7, 15 and 30 days of an NHL
# schedule allow (a team plays at most about 4, 9 and 17 games in those spans).
ESPN_SPLITS: dict[int, str] = {0: "total", 1: "last7", 2: "last15", 3: "last30"}
# ESPN's season projection (statSourceId 1), stored beside the actuals.
PROJECTED = "projected"


def _actuals_by_split(player: dict, season: int) -> dict[str, dict]:
    """Every ACTUALS block for this season, keyed by our split name.

    statSourceId 0 is actuals, not the statSourceId 1 projection. Splits ESPN
    does not send are simply absent -- early in a season a player can have a
    season total and no last-30 yet, and that is a missing row rather than a
    row of zeros.
    """
    out: dict[str, dict] = {}
    for stat in player.get("stats") or []:
        if stat.get("statSourceId") != 0 or stat.get("seasonId") != season:
            continue
        split = ESPN_SPLITS.get(stat.get("statSplitTypeId"))
        if split is None:
            continue          # an unknown split is skipped, never guessed into
        values = stat.get("stats") or {}
        if values:
            out[split] = values
    return out


def _season_actuals(player: dict, season: int) -> dict | None:
    """The season-total actuals block, or None. Thin wrapper kept because
    `total` is the one split every caller outside this module cares about."""
    return _actuals_by_split(player, season).get("total")


# Stats ESPN sends ONLY when non-zero, so inside a season line a missing key
# means 0, not "unknown". Established on the 2027 kona payload: of 942 skaters
# with a 2025-26 season line, statId 28 (hat tricks) was present on 77 and never
# with the value 0, while G, A, SHP and SOG were present on all 942, zeros
# included -- and ESPN's own appliedTotal treats the missing key as 0. Every
# other stat keeps "absent is not zero".
ZERO_WHEN_ABSENT = {("28", "skater")}


def _write_stats(record, defs, actuals: dict, *, zero_when_absent: bool = True) -> None:
    """Copy every StatDef we have a value for onto the record, coerced to the
    model column's own type. ESPN sends everything as a float (48.0), but only
    the goalie rate stats (save_pct, gaa) are Float columns — reading the type
    off the model means this cannot drift out of sync with the schema.

    ZERO_WHEN_ABSENT was established on ACTUALS; a projection is off
    (`zero_when_absent=False`): ESPN never projects hat tricks, and a missing
    projection is not a projected zero."""
    columns = type(record).__table__.columns
    for d in defs:
        value = actuals.get(d.stat_id)
        if (value is None and zero_when_absent
                and (d.stat_id, d.player_type) in ZERO_WHEN_ABSENT):
            value = 0
        if value is None:
            continue
        py_type = columns[d.column].type.python_type
        setattr(record, d.column,
                int(round(value)) if py_type is int else py_type(value))


def transform_espn_stats(session, payload, *, season: int, as_of,
                         needs_review: list, no_counterpart: list) -> int:
    """ESPN actuals -> nhl_stats and goalie_stats (source='espn'), from the one
    kona payload, one row per split ESPN reports -- plus ESPN's season
    projection as split 'projected'.

    The splits are the point of doing this here rather than off the NHL API:
    last7/last15/last30 are the buy-low/sell-high input the spec's Blocker 2
    exists to preserve, they are already in a payload we fetch for ownership
    anyway, and they cannot be reconstructed later -- a season total tells you
    nothing about who was hot three weeks ago.

    ESPN is the only source for two things we score or project on. Hat tricks
    (statId 28) have no NHL season-summary field at all, and that is what lets
    §7.3 reproduce ESPN's own fantasy points for elite scorers. Goalie games
    started (statId 0) the NHL does report, but capturing ESPN's own figure
    keeps the §7.6 projected-starts model on the same numbers the league scores
    from. Both positions map every stored StatDef straight from the dictionary,
    so no stat is special-cased here.
    """
    data = raw.load_json(payload)
    written = 0

    for entry in data.get("players", []):
        player = entry.get("player") or {}
        position = position_for(player.get("defaultPositionId"))
        is_goalie = position == "G"
        by_split = _actuals_by_split(player, season)
        # ESPN's projection for the season too, as its own split: it is a full
        # stat line in the same statIds, so a player with no games yet (a
        # rookie) is scored by exactly the same conversion as everyone else.
        # Reconciled 2026-09-28: our points from these lines equal ESPN's own
        # projected appliedTotal for 379/379 players in both leagues.
        block = _projection(player, season)
        if block and block.get("stats"):
            by_split[PROJECTED] = block["stats"]
        if not by_split:
            continue

        row = SourceRow(
            source="espn", source_id=player.get("id"),
            full_name=player.get("fullName", ""),
            team_tricode=tricode_for(player.get("proTeamId")),
            position=position, is_goalie=is_goalie,
        )
        result = resolve(session, row)
        if result.player_id is None:
            record_unmapped(needs_review, no_counterpart, result, row)
            continue

        model = GoalieStat if is_goalie else NhlStat
        defs = _ESPN_GOALIE_STATS if is_goalie else _ESPN_SKATER_STATS
        for split, values in by_split.items():
            keys = dict(player_id=result.player_id, season=season, split=split,
                        source="espn", as_of_date=as_of)
            record = upsert(session, model, keys)
            _write_stats(record, defs, values,
                         zero_when_absent=(split != PROJECTED))
            # Flush so the NEXT existence check can see this row -- after
            # _write_stats, which fills the row from the stat dictionary rather
            # than from a values dict the helper could flush for us. Unlike
            # every other espn transform, these keys carry no league_id --
            # ESPN's season stats are the same numbers in both leagues -- while
            # scripts.ingest._run_espn loops both leagues before committing.
            # The session is autoflush=False, so without this the second
            # league's lookup misses the pending row and the commit dies on the
            # UNIQUE constraint. (Masked on a fresh DB, where the mapper's own
            # flush on minting a new Player happens to flush these too.)
            session.flush()
            written += 1

    return written


# ---------------------------------------------------------------- game lines

# Per-game stat lines are stored in nhl_stats / goalie_stats as split "game",
# with as_of_date = THE GAME'S DATE (not the capture date): a finished game's
# line never changes, so re-capturing it upserts the same row.
GAME_SPLIT = "game"
GAME_LOOKBACK = 10            # the team's last N game days, per player
GAME_BATCH = 100              # player ids per request (they go in a header)


def game_lines_filter(espn_ids: list[int], season: int) -> dict:
    """kona_playercard filter for each player's last GAME_LOOKBACK scoring
    periods. Established 2026-10-02 against the real response (fixture
    tests/fixtures/espn_game_lines.json): one block per period with
    statSplitTypeId 5 and the period in scoringPeriodId, carrying every stat
    the league scores -- hits and blocks included, which the NHL game log
    lacks. The periods follow his TEAM's games; a game he sat out comes back
    as a block with no stats."""
    return {"players": {
        "filterIds": {"value": espn_ids},
        "filterStatsForTopScoringPeriodIds": {
            "value": GAME_LOOKBACK, "additionalValue": [f"00{season}", f"10{season}"]},
    }}


def period_date(opener, period: int):
    """Scoring period -> calendar date: period 1 is opening night, one per day.
    Verified both seasons: 2026-27 period 3 = 2026-10-01 and 2025-26 (opened
    Oct 7) period 192 = 2026-04-16, each McDavid's game in the NHL log."""
    from datetime import timedelta
    return opener + timedelta(days=period - 1)


def transform_game_lines(session, payload, *, season: int, opener,
                         needs_review: list, no_counterpart: list) -> int:
    """kona_playercard -> one stats row per game PLAYED. A block with no stats
    is a game he did not play: no row, so absent stays absent -- the page
    tells "did not play" from the team's schedule, not from a zero line."""
    data = raw.load_json(payload)
    written = 0
    for entry in data.get("players", []):
        player = entry.get("player") or {}
        blocks = [b for b in player.get("stats") or []
                  if b.get("statSourceId") == 0 and b.get("statSplitTypeId") == 5
                  and b.get("seasonId") == season and b.get("stats")]
        if not blocks:
            continue
        position = position_for(player.get("defaultPositionId"))
        is_goalie = position == "G"
        row = SourceRow(source="espn", source_id=player.get("id"),
                        full_name=player.get("fullName", ""),
                        team_tricode=tricode_for(player.get("proTeamId")),
                        position=position, is_goalie=is_goalie)
        result = resolve(session, row)
        if result.player_id is None:
            record_unmapped(needs_review, no_counterpart, result, row)
            continue
        model = GoalieStat if is_goalie else NhlStat
        defs = _ESPN_GOALIE_STATS if is_goalie else _ESPN_SKATER_STATS
        for block in blocks:
            keys = dict(player_id=result.player_id, season=season, split=GAME_SPLIT,
                        source="espn", as_of_date=period_date(opener, block["scoringPeriodId"]))
            record = session.scalars(select(model).filter_by(**keys)).first()
            if record is None:
                record = model(**keys)
                session.add(record)
            _write_stats(record, defs, block["stats"])
            session.flush()       # autoflush=False: see transform_espn_stats
            written += 1
    return written


def _game_line_ids(session) -> list[int]:
    """ESPN ids of everyone the dashboards show (any league's newest roster
    and free-agent capture), plus any extra ESPN id a manual `same` verdict
    folds onto one of them -- ESPN files a duplicate record's games under its
    own id (Legault, 2026-10-02)."""
    from sqlalchemy import func
    from store.models import ManualMapping, Player
    ids: set[int] = set()
    for (league_id,) in session.execute(select(EspnRoster.league_id).distinct()):
        latest = session.scalars(select(func.max(EspnRoster.as_of_date)).filter_by(
            league_id=league_id)).first()
        pids = set(session.scalars(select(EspnRoster.player_id).filter_by(
            league_id=league_id, as_of_date=latest)))
        ids |= set(session.scalars(select(Player.espn_id).where(
            Player.player_id.in_(pids), Player.espn_id.is_not(None))))
    ids |= set(session.scalars(select(ManualMapping.source_id).filter_by(
        source="espn", verdict="same")))
    return sorted(ids)


def ingest_game_lines(session, league, season: int, *, needs_review: list,
                      no_counterpart: list) -> int:
    """Each dashboard player's recent games, scored the way the season lines
    are. Stats are the same in every league, so one league's view suffices.
    Landed in data/raw: a finished game can be re-fetched at any time."""
    from engine.matchup import opening_night
    opener = opening_night(session, season)
    if opener is None:
        return 0
    ids = _game_line_ids(session)
    written = 0
    for i in range(0, len(ids), GAME_BATCH):
        payload = fetch_league_view(session, league, season, "kona_playercard",
                                    extra_filter=game_lines_filter(ids[i:i + GAME_BATCH], season))
        written += transform_game_lines(session, payload, season=season, opener=opener,
                                        needs_review=needs_review,
                                        no_counterpart=no_counterpart)
    return written


def ingest_market(session, league, season: int, *, needs_review: list,
                  no_counterpart: list) -> int:
    """Everything the kona payload carries, fetched once and transformed three
    ways: the market view, ESPN's own season stats, and the unrostered pool."""
    from store.identity import hockey_day

    as_of = hockey_day()
    payload = fetch_market(session, league, season)
    written = transform_market(session, payload, league_id=league.league_id,
                               as_of=as_of, needs_review=needs_review,
                               no_counterpart=no_counterpart, season=season)
    written += transform_free_agents(session, payload, league_id=league.league_id,
                                     season=season, as_of=as_of,
                                     needs_review=needs_review,
                                     no_counterpart=no_counterpart)
    # The one of the three that is NOT capture-aware. Ownership and the
    # free-agent pool are only answerable from our own captures, so they take
    # today's date; a finished season's stat line cannot change, so it takes
    # the season's (see ingestion.nhl.season_as_of). Sharing one as_of meant a
    # second `--season 2026` run wrote a whole second set of stat rows.
    written += transform_espn_stats(session, payload, season=season,
                                    as_of=season_as_of(season),
                                    needs_review=needs_review,
                                    no_counterpart=no_counterpart)
    return written


def transform_standings(session, payload, *, league_id: int, season: int,
                        as_of) -> int:
    """mTeam -> fantasy_teams. League standings as of this capture.

    `playoffSeed` IS the standings rank -- ESPN does not ship a separate rank
    field, and reading the name literally as "postseason seed" would leave the
    league page with no ordering at all. Verified live 2026-09-23: before a
    game is played every team carries a distinct seed, so it is populated from
    day one rather than only once the playoffs are set.
    """
    data = raw.load_json(payload)
    members = {m.get("id"): m.get("displayName")
               for m in (data.get("members") or [])}
    written = 0

    for team in data.get("teams", []):
        team_id = team.get("id")
        if team_id is None:
            continue
        overall = (team.get("record") or {}).get("overall") or {}
        owners = [members.get(o) for o in (team.get("owners") or [])]

        upsert(session, FantasyTeam, {
            "league_id": league_id, "espn_team_id": team_id, "season": season,
            "as_of_date": as_of}, {
            "name": team.get("name") or " ".join(
                x for x in (team.get("location"), team.get("nickname")) if x
            ) or f"Team {team_id}",
            "abbrev": team.get("abbrev"),
            "owner": next((o for o in owners if o), None),
            "wins": overall.get("wins"),
            "losses": overall.get("losses"),
            "ties": overall.get("ties"),
            "points_for": overall.get("pointsFor"),
            "points_against": overall.get("pointsAgainst"),
            "streak_type": overall.get("streakType"),
            "streak_length": overall.get("streakLength"),
            "playoff_seed": team.get("playoffSeed"),
            "waiver_rank": team.get("waiverRank"),
        }, flush=True)
        written += 1
    return written


def transform_matchups(session, payload, *, league_id: int, season: int,
                       as_of) -> int:
    """mMatchup -> fantasy_matchups, the whole season's head-to-head schedule.

    A matchup with no `away` side is a BYE, not a malformed row: an odd-sized
    league leaves one team unopposed each period. away_team_id stays NULL
    rather than being filled with a 0 that would read as a real opponent.
    """
    data = raw.load_json(payload)
    written = 0

    for game in data.get("schedule", []):
        period = game.get("matchupPeriodId")
        home = game.get("home") or {}
        away = game.get("away") or None
        home_id = home.get("teamId")
        if period is None or home_id is None:
            continue

        upsert(session, FantasyMatchup, {
            "league_id": league_id, "season": season, "matchup_period": period,
            "home_team_id": home_id, "as_of_date": as_of}, {
            "away_team_id": away.get("teamId") if away else None,
            "home_points": home.get("totalPoints"),
            "away_points": away.get("totalPoints") if away else None,
            "winner": game.get("winner"),
        }, flush=True)
        written += 1
    return written


def ingest_league_standings(session, league, season: int) -> int:
    """Standings and the matchup schedule. No mapper involvement: these are
    fantasy TEAMS, not players, so there is nothing to resolve."""
    from store.identity import hockey_day

    as_of = hockey_day()
    written = transform_standings(
        session, fetch_league_view(session, league, season, "mTeam",
                                   snapshot=True),
        league_id=league.league_id, season=season, as_of=as_of)
    written += transform_matchups(
        session, fetch_league_view(session, league, season, "mMatchup",
                                   snapshot=True),
        league_id=league.league_id, season=season, as_of=as_of)
    written += transform_draft(
        session, fetch_league_view(session, league, season, "mDraftDetail",
                                   snapshot=True),
        league_id=league.league_id, season=season)
    return written


def transform_draft(session, payload, *, league_id: int, season: int) -> int:
    """mDraftDetail -> draft_picks.

    A pick with playerId <= 0 is an UNMADE pick, not a pick of player 0: ESPN
    publishes the full pick grid before a draft starts and fills it in as the
    draft runs. Storing those would invent 240 selections of a nonexistent
    player. They are skipped, so a pre-draft league simply has no rows.
    """
    data = raw.load_json(payload)
    picks = ((data.get("draftDetail") or {}).get("picks")) or []
    if not picks:
        return 0

    # mDraftDetail has only ids, so the hub is joined on espn_id rather than
    # run through the mapper -- there is no name/team/position to resolve.
    known = {p.espn_id: p.player_id for p in session.scalars(
        select(Player).where(Player.espn_id.isnot(None)))}
    written = 0

    for pick in picks:
        overall = pick.get("overallPickNumber")
        espn_player_id = pick.get("playerId")
        if overall is None or not espn_player_id or espn_player_id <= 0:
            continue

        upsert(session, DraftPick, {
            "league_id": league_id, "season": season,
            "overall_pick": overall}, {
            "round_id": pick.get("roundId"),
            "round_pick": pick.get("roundPickNumber"),
            "espn_team_id": pick.get("teamId"),
            "espn_player_id": espn_player_id,
            "player_id": known.get(espn_player_id),
            "keeper": bool(pick.get("keeper")),
            # autoDraftTypeId 0 means a human made the pick; anything else is
            # the robot picking for an absent owner.
            "auto_drafted": bool(pick.get("autoDraftTypeId")),
            "lineup_slot_id": pick.get("lineupSlotId"),
        }, flush=True)
        written += 1
    return written
