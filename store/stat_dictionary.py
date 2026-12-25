"""Our own ESPN stat-id mapping — we do NOT trust espn_api's STATS_MAP.

espn_api ships 12 self-mapped placeholder ids (5, 12, 16, 25, 30, 40-45, 99 —
each maps to its own number as a string) and offers no correctness guarantee on
the rest. A silent mis-mapping corrupts every projection downstream, so we own
this table and tag every entry with how we know it.

Keyed on (stat_id, player_type) per spec Correction 12. Note that the original
justification for position-awareness was wrong — statId 30 is Games Played for
BOTH positions; Hellebuyck's GP happening to equal his GS made it look
position-dependent, and Blackwood (39 GP / 36 GS) disambiguates. The keying is
retained on weaker grounds: the goalie and skater stat sets barely overlap, so
the pair key stops a goalie entry being read against a skater row.

Provenance values:
  screenshot_confirmed — read off the ESPN UI against a known player
  data_inferred        — derived by reconciling live values (see comments)
  unknown              — present in payloads, meaning not established
"""

from dataclasses import dataclass
from typing import Literal

PlayerType = Literal["skater", "goalie"]


@dataclass(frozen=True)
class StatDef:
    stat_id: str
    player_type: PlayerType
    column: str        # the canonical NhlStat / GoalieStat column name
    label: str         # human-readable
    provenance: str
    # stored=False means the column is DERIVED, not a physical column on the
    # model (e.g. win_pct = W/(W+L+OTL)). The "every column exists" guard test
    # skips these; everything else must have a real column or the test fails.
    stored: bool = True


def _d(*defs: StatDef) -> dict[tuple[str, str], StatDef]:
    return {(d.stat_id, d.player_type): d for d in defs}


STAT_DICTIONARY: dict[tuple[str, str], StatDef] = _d(
    # --- Skater scoring stats (spec §2.1) ---------------------------------
    StatDef("13", "skater", "goals", "Goals", "screenshot_confirmed"),
    StatDef("14", "skater", "assists", "Assists", "screenshot_confirmed"),
    StatDef("38", "skater", "ppp", "Power Play Points", "screenshot_confirmed"),
    StatDef("39", "skater", "shp", "Short Handed Points", "screenshot_confirmed"),
    StatDef("28", "skater", "hat_tricks", "Hat Tricks", "screenshot_confirmed"),
    StatDef("29", "skater", "shots_on_goal", "Shots on Goal", "screenshot_confirmed"),
    StatDef("31", "skater", "hits", "Hits", "screenshot_confirmed"),
    StatDef("32", "skater", "blocks", "Blocked Shots", "screenshot_confirmed"),
    # --- Skater volume / context ------------------------------------------
    # Wilson 2025-26: 72 == his GP. Duplicate of 34; both collapse to one column.
    StatDef("30", "skater", "games_played", "Games Played", "data_inferred"),
    StatDef("34", "skater", "games_played", "Games Played (dup of 30)", "data_inferred"),
    # Wilson 62 == 30 G + 32 A.
    StatDef("16", "skater", "points", "Points (G+A)", "data_inferred"),
    # Wilson 1,669 over 72 GP ~= 23/game.
    StatDef("25", "skater", "shifts", "Shifts", "data_inferred"),
    StatDef("35", "skater", "ppg", "Power Play Goals", "unknown"),
    StatDef("36", "skater", "ppa", "Power Play Assists", "unknown"),
    # --- Goalie scoring stats (spec §2.1) ---------------------------------
    StatDef("1", "goalie", "wins", "Wins", "screenshot_confirmed"),
    StatDef("4", "goalie", "goals_against", "Goals Against", "screenshot_confirmed"),
    StatDef("6", "goalie", "saves", "Saves", "screenshot_confirmed"),
    StatDef("7", "goalie", "shutouts", "Shutouts", "screenshot_confirmed"),
    StatDef("9", "goalie", "ot_losses", "Overtime Losses", "screenshot_confirmed"),
    # --- Goalie volume / context ------------------------------------------
    # Blackwood 39 == GP (NOT GS — that is the separate named `GS` key below).
    StatDef("30", "goalie", "games_played", "Games Played", "data_inferred"),
    StatDef("34", "goalie", "games_played", "Games Played (dup of 30)", "data_inferred"),
    # Games Started. A prior recon noted this as a NAMED "GS" key; that key does
    # NOT appear anywhere in the kona_player_info payload (checked 2026-09-18
    # over the raw bytes, not just the parsed dict). The real id here is 0,
    # reconciled 66/66 against the NHL API's own gamesStarted for every goalie
    # with >=20 GP in both sources. Wedgewood is the discriminating case: 43 GS
    # against 45 GP, so this is NOT a duplicate of games_played (which 16 of 66
    # goalies coincidentally match by never being relieved). Core input to the
    # §7.6 projected-starts model, so stored rather than derived.
    StatDef("0", "goalie", "games_started", "Games Started", "data_inferred"),
    StatDef("2", "goalie", "losses", "Losses", "screenshot_confirmed"),
    # NOTE: there is deliberately no ("31", "goalie") entry. 31 is `hits` for
    # skaters (screenshot-confirmed). Kian's 2026-08-18 recon decoded goalie
    # shots-against from the NAMED key `SA`, not from statId 31, so a goalie
    # meaning for 31 is unestablished. Do not re-add it as a guess — this
    # module returns None rather than guessing.
    # --- Goalie rate / volume stats decoded 2026-09-18 --------------------
    # All four verified by arithmetic identity across the 66 goalies with >=20
    # GP in the dynasty kona payload, and cross-checked against the NHL API.
    # 11 == 6/3 held 66/66 exactly, which is what pins 3 as ESPN's OWN shots
    # against: 3 equals saves+GA for only 47 of 66 (empty-net/shootout
    # bookkeeping), but matches the NHL's shots_against 63/66 — the same rate
    # at which the screenshot-confirmed `saves` matches it. 10 == 4/(8/3600)
    # held 66/66, which pins 8 as TOI in SECONDS in the same stroke.
    StatDef("3", "goalie", "shots_against", "Shots Against", "data_inferred"),
    StatDef("8", "goalie", "toi_seconds", "Time on Ice (seconds)", "data_inferred"),
    StatDef("10", "goalie", "gaa", "Goals Against Average", "data_inferred"),
    StatDef("11", "goalie", "save_pct", "Save Percentage", "data_inferred"),
    # Win %. Blackwood .657 == 23/(23+10+2) — the denominator is DECISIONS, not
    # starts (23/36 GS would be .639). Derivable from W/L/OTL, so not stored.
    StatDef("12", "goalie", "win_pct", "Win % (of decisions)", "data_inferred",
            stored=False),
)

# The 13 stats that actually carry points in our leagues (spec §2.1). Anything
# outside this set is context for projection, not scoring.
SCORING_STAT_IDS: frozenset[str] = frozenset(
    {"13", "14", "38", "39", "28", "29", "31", "32", "1", "4", "6", "7", "9"}
)


def lookup(stat_id: str, player_type: PlayerType) -> StatDef | None:
    """Resolve one stat id for one position. Returns None rather than guessing."""
    return STAT_DICTIONARY.get((str(stat_id), player_type))


def canonical_column(stat_id: str, player_type: PlayerType) -> str | None:
    """The DB column this stat id writes to, or None if we do not know it."""
    sd = lookup(stat_id, player_type)
    return sd.column if sd else None
