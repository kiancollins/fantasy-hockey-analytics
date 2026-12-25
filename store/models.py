"""SQLAlchemy ORM models — the hub-and-spoke schema.

`players` is the hub: it mints our own internal `player_id` and carries the
source-ID crosswalk (espn_id, nhl_id). Every other table is a spoke that
references `players.player_id`, so once a player is mapped, all sources join
cleanly on our key.

Stat tables are SPLIT-AWARE and CAPTURE-AWARE: one row per
(player, season, split, source, as_of_date). The capture date is part of the key
so history is preserved — "last 7 as of Dec 3" is the buy-low/sell-high input and
must never be overwritten (spec Blocker 2).

Review corrections folded in (spec §5.2.1):
  - natural_key on players for rebuild-safe identity (Correction 10).
  - league_id on fantasy-context tables (Blocker 1) — NOT on league-agnostic NHL
    spokes (nhl_stats / goalie_stats / advanced_stats / line_deployments).
  - as_of_date on every stat table + covering indexes for max(as_of_date) reads.
  - US/Eastern hockey-day dates and tz-aware datetimes (Correction 11 / Bug 7).
FK enforcement itself is turned on in db.py (Blocker 8).
"""

from datetime import date, datetime

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from store.identity import hockey_day, utcnow


class Base(DeclarativeBase):
    pass


# ---------------------------------------------------------------------------
# Reference dimension: NHL teams (normalizes name <-> tricode across sources)
# ---------------------------------------------------------------------------
class Team(Base):
    __tablename__ = "teams"

    tricode: Mapped[str] = mapped_column(String(3), primary_key=True)  # 'EDM'
    full_name: Mapped[str] = mapped_column(String(64))                 # 'Edmonton Oilers'
    # Exact string ESPN's API returns (may differ from full_name, e.g. ESPN still
    # says 'Utah Hockey Club' while the club is now the 'Utah Mammoth').
    espn_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    nhl_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    players: Mapped[list["Player"]] = relationship(back_populates="team")


# ---------------------------------------------------------------------------
# THE HUB: one canonical player, with the source-ID crosswalk on board
# ---------------------------------------------------------------------------
class Player(Base):
    __tablename__ = "players"

    player_id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)  # internal join key
    # Stable identity for anything that must survive a DB rebuild (Correction 10).
    # Assigned once via identity.player_natural_key(); treated as immutable.
    natural_key: Mapped[str] = mapped_column(String(96), unique=True, index=True)

    full_name: Mapped[str] = mapped_column(String(96), index=True)
    # normalize_name(full_name) — the fuzzy-safe cross-source match key.
    normalized_name: Mapped[str] = mapped_column(String(96), index=True)

    team_tricode: Mapped[str | None] = mapped_column(
        ForeignKey("teams.tricode"), nullable=True
    )
    primary_position: Mapped[str | None] = mapped_column(String(16), nullable=True)
    eligible_slots: Mapped[str | None] = mapped_column(String(96), nullable=True)  # csv
    is_goalie: Mapped[bool] = mapped_column(Boolean, default=False)
    # Sweater number, kept as the STRING ESPN sends rather than an int: "00" and
    # "08" are distinct from "0" and "8" on a sweater, and nothing arithmetic is
    # ever done with it. Only kona_player_info carries it (mRoster does not).
    # NULL means no number, which is not the same as ESPN's "0" -- see
    # _jersey() in ingestion/espn.py.
    jersey: Mapped[str | None] = mapped_column(String(3), nullable=True)

    # --- Source-ID crosswalk (nullable until each source is mapped in) ---
    espn_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    nhl_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)

    injury_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    team: Mapped["Team | None"] = relationship(back_populates="players")


# ---------------------------------------------------------------------------
# Fantasy dimension: the league teams (standings, ownership). league_id-scoped
# because the dynasty and redraft leagues collide otherwise (Blocker 1).
# ---------------------------------------------------------------------------
class FantasyTeam(Base):
    """League standings, SNAPSHOT PER DAY.

    Capture-aware for the same reason espn_rosters is: ESPN serves only the
    CURRENT standings and exposes no history at all. "Where was this team
    ranked last week" is therefore not a question ESPN can answer -- it is a
    question our own snapshots answer, and only for weeks we actually captured.
    """
    __tablename__ = "fantasy_teams"
    __table_args__ = (
        UniqueConstraint("league_id", "espn_team_id", "season", "as_of_date"),
        Index("ix_fantasy_teams_league_asof", "league_id", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    league_id: Mapped[int] = mapped_column(Integer, index=True)
    espn_team_id: Mapped[int] = mapped_column(Integer)  # ESPN's team id within the league
    season: Mapped[int] = mapped_column(Integer)
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    name: Mapped[str] = mapped_column(String(64))
    abbrev: Mapped[str | None] = mapped_column(String(8), nullable=True)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True)
    wins: Mapped[int | None] = mapped_column(Integer, nullable=True)
    losses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ties: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # ESPN's own ordering. playoffSeed IS the standings rank, not a separate
    # postseason field -- it is what the league page's Rank column shows.
    playoff_seed: Mapped[int | None] = mapped_column(Integer, nullable=True)
    points_for: Mapped[float | None] = mapped_column(Float, nullable=True)
    points_against: Mapped[float | None] = mapped_column(Float, nullable=True)
    streak_type: Mapped[str | None] = mapped_column(String(8), nullable=True)
    streak_length: Mapped[int | None] = mapped_column(Integer, nullable=True)
    waiver_rank: Mapped[int | None] = mapped_column(Integer, nullable=True)


class FantasyMatchup(Base):
    """One head-to-head, snapshot per day.

    Scores move while a week is in progress, so this is captured rather than
    written once: the same matchup period re-read tomorrow has different
    numbers, and a finished week's final score is only knowable from the
    capture taken after it ended.
    """
    __tablename__ = "fantasy_matchups"
    __table_args__ = (
        UniqueConstraint("league_id", "season", "matchup_period",
                         "home_team_id", "as_of_date"),
        Index("ix_fantasy_matchups_league_asof", "league_id", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    league_id: Mapped[int] = mapped_column(Integer, index=True)
    season: Mapped[int] = mapped_column(Integer)
    matchup_period: Mapped[int] = mapped_column(Integer, index=True)
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    home_team_id: Mapped[int] = mapped_column(Integer)
    # NULL for a bye: an odd-sized league leaves one team without an opponent,
    # and inventing a 0 opponent id would make it look like a real matchup.
    away_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    home_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    away_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    winner: Mapped[str | None] = mapped_column(String(12), nullable=True)


class DraftPick(Base):
    """One pick from a league's draft.

    NOT snapshot-per-day, unlike the standings: a draft happens once and a
    completed pick never changes. Re-running while a draft is in progress
    fills picks in as they are made, and the keys are stable afterwards.

    In a keeper league the early rounds are keepers rather than selections --
    `keeper` distinguishes them, and showing a keeper as a first-round "pick"
    would badly misrepresent what the team actually spent.
    """
    __tablename__ = "draft_picks"
    __table_args__ = (
        UniqueConstraint("league_id", "season", "overall_pick"),
        Index("ix_draft_picks_league_team", "league_id", "season", "espn_team_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    league_id: Mapped[int] = mapped_column(Integer, index=True)
    season: Mapped[int] = mapped_column(Integer)
    overall_pick: Mapped[int] = mapped_column(Integer)
    round_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    round_pick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    espn_team_id: Mapped[int] = mapped_column(Integer)

    # ESPN's own player id, kept verbatim: mDraftDetail carries no name, team
    # or position, so there is nothing for the mapper to resolve from. player_id
    # is filled by matching players.espn_id, and stays NULL when we have never
    # seen that player in a roster or market payload.
    espn_player_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    player_id: Mapped[int | None] = mapped_column(
        ForeignKey("players.player_id"), nullable=True, index=True)

    keeper: Mapped[bool] = mapped_column(Boolean, default=False)
    auto_drafted: Mapped[bool] = mapped_column(Boolean, default=False)
    lineup_slot_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ---------------------------------------------------------------------------
# SPOKE: ESPN fantasy allocation & waiver status (a snapshot per league per date)
# ---------------------------------------------------------------------------
class EspnRoster(Base):
    __tablename__ = "espn_rosters"
    __table_args__ = (
        UniqueConstraint("league_id", "player_id", "season", "as_of_date"),
        # "the latest roster snapshot for a league" is the query Phase 2 runs
        # most (waiver scanner); without this it is a full scan.
        Index("ix_espn_rosters_league_asof", "league_id", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    league_id: Mapped[int] = mapped_column(Integer, index=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    season: Mapped[int] = mapped_column(Integer)

    # NULL espn_team_id == unrostered (free agent / waiver) -> streaming scanner.
    espn_team_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fantasy_team_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    is_free_agent: Mapped[bool] = mapped_column(Boolean, default=False, index=True)

    lineup_slot: Mapped[str | None] = mapped_column(String(16), nullable=True)  # Starter/Bench/IR
    acquisition_type: Mapped[str | None] = mapped_column(String(24), nullable=True)
    injury_status: Mapped[str | None] = mapped_column(String(24), nullable=True)
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)


# ---------------------------------------------------------------------------
# SPOKE: skater box score + TOI, split- and capture-aware (ESPN now; NHL later)
# ---------------------------------------------------------------------------
class NhlStat(Base):
    __tablename__ = "nhl_stats"
    __table_args__ = (
        UniqueConstraint("player_id", "season", "split", "source", "as_of_date"),
        Index("ix_nhl_stats_player_asof", "player_id", "as_of_date"),
        Index("ix_nhl_stats_player_split_asof", "player_id", "split", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    season: Mapped[int] = mapped_column(Integer)
    split: Mapped[str] = mapped_column(String(16))    # total/last7/last15/last30/projected
    source: Mapped[str] = mapped_column(String(16), default="espn")
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    games_played: Mapped[int | None] = mapped_column(Integer, nullable=True)
    goals: Mapped[int | None] = mapped_column(Integer, nullable=True)
    assists: Mapped[int | None] = mapped_column(Integer, nullable=True)
    points: Mapped[int | None] = mapped_column(Integer, nullable=True)
    plus_minus: Mapped[int | None] = mapped_column(Integer, nullable=True)
    pim: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shots_on_goal: Mapped[int | None] = mapped_column(Integer, nullable=True)

    ppg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ppa: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ppp: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sha: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shp: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gwg: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Hat tricks (ESPN statId 28) score 2.0 pts each — only ESPN reports them
    # (the NHL season summary has no such field), so this is populated from the
    # kona payload by ingestion.espn.transform_espn_stats.
    hat_tricks: Mapped[int | None] = mapped_column(Integer, nullable=True)

    hits: Mapped[int | None] = mapped_column(Integer, nullable=True)
    blocks: Mapped[int | None] = mapped_column(Integer, nullable=True)
    faceoffs_won: Mapped[int | None] = mapped_column(Integer, nullable=True)
    faceoffs_lost: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shifts: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # TOI stored in SECONDS (base unit); format to mm:ss only in the UI.
    toi_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    atoi_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
# SPOKE: goalie stats (separate table — different stat shape than skaters)
# Columns confirmed once we inspect a goalie's ESPN dump.
# ---------------------------------------------------------------------------
class GoalieStat(Base):
    __tablename__ = "goalie_stats"
    __table_args__ = (
        UniqueConstraint("player_id", "season", "split", "source", "as_of_date"),
        Index("ix_goalie_stats_player_asof", "player_id", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    season: Mapped[int] = mapped_column(Integer)
    split: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(16), default="espn")
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    games_played: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # GS != GP for goalies (relief appearances). Core input to the §7.6
    # projected-starts model, so captured as its own column.
    games_started: Mapped[int | None] = mapped_column(Integer, nullable=True)
    wins: Mapped[int | None] = mapped_column(Integer, nullable=True)
    losses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ot_losses: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shutouts: Mapped[int | None] = mapped_column(Integer, nullable=True)
    saves: Mapped[int | None] = mapped_column(Integer, nullable=True)
    shots_against: Mapped[int | None] = mapped_column(Integer, nullable=True)
    goals_against: Mapped[int | None] = mapped_column(Integer, nullable=True)
    save_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    gaa: Mapped[float | None] = mapped_column(Float, nullable=True)
    toi_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ---------------------------------------------------------------------------
# SPOKE: advanced/expected-goals stats (MoneyPuck / Natural Stat Trick)
# Season-level per game-situation (all / 5on5 / 5on4). Powers buy-low/sell-high.
# ---------------------------------------------------------------------------
class AdvancedStat(Base):
    __tablename__ = "advanced_stats"
    __table_args__ = (
        UniqueConstraint("player_id", "season", "source", "situation", "as_of_date"),
        Index("ix_advanced_stats_player_asof", "player_id", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    season: Mapped[int] = mapped_column(Integer)
    source: Mapped[str] = mapped_column(String(16), default="moneypuck")
    situation: Mapped[str] = mapped_column(String(8), default="all")  # all/5on5/5on4
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    games_played: Mapped[int | None] = mapped_column(Integer, nullable=True)
    i_xg: Mapped[float | None] = mapped_column(Float, nullable=True)       # individual xG
    i_corsi_for: Mapped[float | None] = mapped_column(Float, nullable=True)
    cf_pct: Mapped[float | None] = mapped_column(Float, nullable=True)     # on-ice Corsi %
    hdcf: Mapped[float | None] = mapped_column(Float, nullable=True)       # high-danger chances
    shooting_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    ixg_per60: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
# SPOKE: NHL Edge (puck/player tracking) — one row per metric, snapshot per day.
# Long format because the two positions carry different metrics and Edge may
# add more; each row keeps exactly what the NHL said: the value, and the NHL's
# own league percentile (0-1) and league average for it. A season the player
# has no Edge data for is NO rows (the API 404s), never zeros.
# ---------------------------------------------------------------------------
class EdgeStat(Base):
    __tablename__ = "edge_stats"
    __table_args__ = (
        UniqueConstraint("player_id", "season", "metric", "as_of_date"),
        Index("ix_edge_stats_season_asof", "season", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    season: Mapped[int] = mapped_column(Integer)          # END year, like every table
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)
    metric: Mapped[str] = mapped_column(String(32))       # see ingestion.nhl_edge
    value: Mapped[float | None] = mapped_column(Float, nullable=True)
    percentile: Mapped[float | None] = mapped_column(Float, nullable=True)
    league_avg: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
# SPOKE: line deployment (Daily Faceoff) — a snapshot per date
# ---------------------------------------------------------------------------
class LineDeployment(Base):
    __tablename__ = "line_deployments"
    __table_args__ = (
        UniqueConstraint("player_id", "as_of_date"),
        # "who is on PP1 tonight for EDM" is a team+date lookup; the date-only
        # index serves "everyone deployed on date D".
        Index("ix_line_deployments_team_asof", "team_tricode", "as_of_date"),
        Index("ix_line_deployments_asof", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    team_tricode: Mapped[str | None] = mapped_column(
        ForeignKey("teams.tricode"), nullable=True
    )
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    forward_line: Mapped[int | None] = mapped_column(Integer, nullable=True)   # 1-4
    defense_pair: Mapped[int | None] = mapped_column(Integer, nullable=True)   # 1-3
    pp_unit: Mapped[int | None] = mapped_column(Integer, nullable=True)        # 1,2 or NULL
    is_starting_goalie: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    source: Mapped[str] = mapped_column(String(16), default="dailyfaceoff")
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------------------
# SPOKE: the injury report (ESPN's public NHL injuries feed) — a snapshot per
# date. ESPN serves only TODAY's report, so "when did he get hurt" and "how
# many times has his return date slipped" are answerable only from our own
# captures. A player absent from a day's report was not on it that day: no row,
# never a row of Nones.
# ---------------------------------------------------------------------------
class Injury(Base):
    __tablename__ = "injuries"
    __table_args__ = (
        UniqueConstraint("player_id", "as_of_date"),
        Index("ix_injuries_asof", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    status: Mapped[str | None] = mapped_column(String(32), nullable=True)          # "Out", "Day-To-Day"
    fantasy_status: Mapped[str | None] = mapped_column(String(16), nullable=True)  # "OUT", "DTD"
    injury_type: Mapped[str | None] = mapped_column(String(64), nullable=True)     # "Lower Body", "Knee"
    detail: Mapped[str | None] = mapped_column(String(64), nullable=True)
    side: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # ESPN's expected return. An estimate from beat reporting, trusted as given:
    # the matchup page counts a player from this date on.
    return_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    short_comment: Mapped[str | None] = mapped_column(String, nullable=True)
    # When ESPN last updated the entry -- how stale the note is.
    reported_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    espn_injury_id: Mapped[str | None] = mapped_column(String(32), nullable=True)

    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ---------------------------------------------------------------------------
# SPOKE: what the LEAGUE thinks a player is worth (spec Gap 3).
# Ownership %, ADP and ESPN's own projection are the market side of §7.5's
# delta. Snapshot-only: none of this can be re-fetched retroactively, so a
# missed capture is a permanent hole.
# ---------------------------------------------------------------------------
class EspnMarket(Base):
    __tablename__ = "espn_market"
    __table_args__ = (
        UniqueConstraint("league_id", "player_id", "season", "as_of_date"),
        Index("ix_espn_market_league_asof", "league_id", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    league_id: Mapped[int] = mapped_column(Integer, index=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    # Present for parity with every other capture-aware spoke, and stored as the
    # END year (2026) like they are — dynasty and redraft can capture different
    # seasons on the same date during an offseason overlap.
    season: Mapped[int] = mapped_column(Integer)
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    percent_owned: Mapped[float | None] = mapped_column(Float, nullable=True)
    percent_started: Mapped[float | None] = mapped_column(Float, nullable=True)
    percent_change: Mapped[float | None] = mapped_column(Float, nullable=True)

    adp: Mapped[float | None] = mapped_column(Float, nullable=True)
    adp_percent_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    # draftRanksByRankType.STANDARD.rank — ESPN's own published draft slot.
    average_draft_position_pick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    auction_value_average: Mapped[float | None] = mapped_column(Float, nullable=True)

    # ESPN's own projected fantasy points (statSourceId=1) under OUR scoring.
    espn_projected_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    # ...and the games that projection assumes (statId 30), so it can be put
    # per game: the fallback average for a player with no real season to use.
    espn_projected_games: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
# Reference: the NHL schedule (spec Gap 4). "Who plays tonight" for start/sit,
# and games-remaining for the volume multiplier.
# game_date is the NHL's own day-container date (gameWeek[i].date in the
# schedule payload — there is no per-game date field), NOT derived from
# start_time_utc, which rolls over for late West-coast starts (Correction 11).
# ---------------------------------------------------------------------------
class NhlSchedule(Base):
    __tablename__ = "nhl_schedule"
    __table_args__ = (
        Index("ix_nhl_schedule_date", "game_date"),
        Index("ix_nhl_schedule_home", "game_date", "home_tricode"),
        Index("ix_nhl_schedule_away", "game_date", "away_tricode"),
    )

    game_id: Mapped[int] = mapped_column(Integer, primary_key=True)  # NHL's own id
    game_date: Mapped[date] = mapped_column(Date)
    # Deliberately NOT an FK to teams.tricode (unlike players / line_deployments,
    # which only ever carry real NHL players). This was written as a hypothesis
    # about Global Series games; it is now established against the live API.
    # /v1/schedule/2026-02-09 and /2026-02-16 -- the Milan Olympic break, inside
    # LAST_COMPLETE_SEASON -- return gameType 09 games between TWELVE national
    # sides: CAN, CZE, DEN, FIN, FRA, GER, ITA, LAT, SUI, SVK, SWE, USA. None of
    # them is in teams, so an FK would fail the whole nhl source every day the
    # 3-week schedule window overlaps a break, losing that day's capture of
    # everything else with it. Preseason (gameType 01) is clean by comparison:
    # /v1/schedule/2025-09-22 emitted no unknown abbrev.
    home_tricode: Mapped[str] = mapped_column(String(3))
    away_tricode: Mapped[str] = mapped_column(String(3))
    start_time_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    state: Mapped[str | None] = mapped_column(String(8), nullable=True)  # FUT/LIVE/OFF
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ---------------------------------------------------------------------------
# Reference: league settings, persisted per (league, season) (spec Gap 5).
# The scoring vector must be stored so a projection is reproducible against the
# scoring that produced it. team_count lives here — NOT in league_settings.py —
# because dynasty expands 9 -> 10 in 2027 (§7.4).
# ---------------------------------------------------------------------------
class LeagueSettings(Base):
    __tablename__ = "league_settings"
    __table_args__ = (UniqueConstraint("league_id", "season"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    league_id: Mapped[int] = mapped_column(Integer, index=True)
    season: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(96))
    team_count: Mapped[int] = mapped_column(Integer)

    roster_slots_json: Mapped[str | None] = mapped_column(String, nullable=True)
    scoring_json: Mapped[str] = mapped_column(String)  # statId -> points
    keeper_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    matchup_periods: Mapped[int | None] = mapped_column(Integer, nullable=True)
    playoff_team_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    waiver_period_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Resolved 2026-08-18: False in both leagues -> rolling priority, not FAAB.
    uses_acquisition_budget: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


# ---------------------------------------------------------------------------
# ELT: an INDEX over raw payload files (spec §4.3).
# Payload bytes live on disk, not in the database — this keeps the SQLite file
# small, keeps snapshots diffable in git, and means the DB stays a disposable
# derived artifact rather than the thing holding irreplaceable data.
# ---------------------------------------------------------------------------
class RawPayload(Base):
    __tablename__ = "raw_payloads"
    __table_args__ = (
        Index("ix_raw_source_endpoint_fetched", "source", "endpoint", "fetched_at"),
        Index("ix_raw_content_hash", "content_hash"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(24))     # espn/nhl/dailyfaceoff
    endpoint: Mapped[str] = mapped_column(String(96))
    params_json: Mapped[str] = mapped_column(String)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    file_path: Mapped[str] = mapped_column(String(255))  # repo-relative
    content_hash: Mapped[str] = mapped_column(String(64))  # sha256, skip-if-same
    byte_size: Mapped[int] = mapped_column(Integer)


# ---------------------------------------------------------------------------
# ELT: one row per ingestion attempt (spec §4.3). Gives idempotency and
# observability — a failed daily capture must be VISIBLE, not silent.
# ---------------------------------------------------------------------------
class IngestRun(Base):
    __tablename__ = "ingest_runs"
    __table_args__ = (Index("ix_ingest_runs_source_started", "source", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(24))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default="running")  # running/ok/failed
    rows_written: Mapped[int] = mapped_column(Integer, default=0)
    # Total source rows that did not resolve to a player_id — needs_review_count
    # PLUS the no-counterpart-yet rows (Task 13). Kept as the sum for
    # backward-compatible observability; it is NOT what gates run success.
    unmapped_count: Mapped[int] = mapped_column(Integer, default=0)
    # Ambiguous / fuzzy-only matches (MapResult.method in
    # 'ambiguous'/'fuzzy_review') — a human must resolve these. Nonzero is a
    # FAILURE, not a warning (spec §5.2.1 Blocker 9). The remainder of
    # unmapped_count (method == 'unmapped', no NHL counterpart exists yet)
    # is recorded but deliberately does NOT fail the run (Task 13) — a
    # blanket unmapped_count == 0 was unachievable by definition.
    needs_review_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String, nullable=True)


# ---------------------------------------------------------------------------
# Human verdicts for players the mapper is RIGHT to refuse (spec §5.2.1).
# Blocker 9 asked for both "a nonzero needs_review count is a loud failure" AND
# "a manual-review queue". The runner built the first half; this table is the
# second — the way a human dequeues an item so the run can go green.
#
# Keyed on (source, source_id), NOT on name. That distinction is the whole
# point: an allowlist of ambiguous *names* would silence the next genuinely
# different player who happens to share a name. A verdict on one specific
# (source, id) resolves exactly that record and leaves every new ambiguity
# still failing loudly. Consulted as Priority 0 in store.mapper.resolve().
#
# Seeded from store.manual_mappings.py (version-controlled, shared via git,
# the human-editable record — same pattern as store.aliases / seed_teams).
# ---------------------------------------------------------------------------
class ManualMapping(Base):
    __tablename__ = "manual_mappings"
    __table_args__ = (UniqueConstraint("source", "source_id"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(24))       # 'espn' | 'nhl'
    source_id: Mapped[int] = mapped_column(Integer)       # that source's player id

    # 'same'     -> this id IS the player named by target_natural_key
    # 'distinct' -> genuinely a different person; mint their own Player row
    # 'ignore'   -> a stale / duplicate id; skip it, do not count as a failure
    verdict: Mapped[str] = mapped_column(String(16))
    # Required only for verdict='same'. A STABLE reference (Correction 10) —
    # never a player_id, which is reassigned on rebuild.
    target_natural_key: Mapped[str | None] = mapped_column(String(96), nullable=True)

    note: Mapped[str | None] = mapped_column(String, nullable=True)  # why, for the next reader
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
