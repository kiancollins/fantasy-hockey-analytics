"""Decoded ESPN enumerations: proTeamId and defaultPositionId (Task 13).

`proTeamId` and `defaultPositionId` are ESPN's OWN numbering, unrelated to
`store.models.Team.nhl_team_id`. Without a decode, `ingestion.espn` was
passing `team_tricode=None, position=None` into every `SourceRow`, which is
exactly why the mapper could not disambiguate same-name players on
team+position (design spec §5.2.1) — e.g. ESPN's `kona_player_info` market
view carries two distinct real players named "Sebastian Aho".

POSITION VOCABULARY: `store.mapper._narrow`
disambiguates same-name candidates with a literal string comparison on
`Player.primary_position`, so the strings this module emits for
`defaultPositionId` must be the SAME strings `ingestion.nhl` writes for the
NHL API's `positionCode` ('C'/'L'/'R'/'D') and for goalies — otherwise a
winger or goalie created by one source could never be position-matched
against a same-named candidate from the other. `ingestion.nhl` translates
its bare letters through `ingestion.nhl._position_for_code` (and writes
`ingestion.nhl.GOALIE_POSITION` for goalies) into exactly the vocabulary
below; `tests/test_mapper.py::test_nhl_and_espn_position_vocabularies_agree`
pins the two encoders against each other so this cannot silently drift
apart again.

How each table was established (Task 13 Step 1 recon, 2026-09-02):

PRO_TEAM_TRICODES
------------------
1. LIVE FETCH — the league-scoped endpoint used everywhere else in this
   codebase (`ingestion.espn.ESPN_BASE`) does NOT carry `proTeams` at all
   under `view=proTeamSchedules` (`settings.proTeams` and top-level
   `proTeams` both absent — confirmed by printing every top-level and
   `settings` key of the live response). The UNSCOPED, season-only endpoint
   does:
       GET https://lm-api-reads.fantasy.espn.com/apis/v3/games/fhl
           /seasons/{season}?view=proTeamSchedules
   returned `settings.proTeams`: a 33-entry list of
   `{id, abbrev, location, name}`, fetched live 2026-09-02. Full list (id,
   abbrev, location, name):
     0 FA/FA/FA (free-agent sentinel — NOT a real team)
     1 Bos/Boston/Bruins       2 Buf/Buffalo/Sabres     3 Cgy/Calgary/Flames
     4 Chi/Chicago/Blackhawks  5 Det/Detroit/Red Wings  6 Edm/Edmonton/Oilers
     7 Car/Carolina/Hurricanes 8 LA/Los Angeles/Kings   9 Dal/Dallas/Stars
     10 Mon/Montreal/Canadiens 11 NJ/New Jersey/Devils  12 NYI/New York/Islanders
     13 NYR/New York/Rangers   14 Ott/Ottawa/Senators   15 Phi/Philadelphia/Flyers
     16 Pit/Pittsburgh/Penguins 17 Col/Colorado/Avalanche 18 SJ/San Jose/Sharks
     19 StL/St. Louis/Blues    20 TB/Tampa Bay/Lightning 21 Tor/Toronto/Maple Leafs
     22 Van/Vancouver/Canucks  23 Wsh/Washington/Capitals
     25 Ana/Anaheim/Ducks      26 Fla/Florida/Panthers   27 Nsh/Nashville/Predators
     28 Wpg/Winnipeg/Jets      29 CBJ/Columbus/Blue Jackets 30 Min/Minnesota/Wild
     37 VGK/Vegas/Golden Knights
     124292 Sea/Seattle/Kraken
     129764 UTA/Utah/Mammoth
   (id 24 and ids 31-36 are absent from the live response — see the id-24
   note below.)
2. CORROBORATED — `espn_api.hockey.constant.PRO_TEAM_MAP` (the `espn_api`
   package is a project dependency, installed in `.venv`; it is deliberately
   NOT used elsewhere in this codebase for live reads — see
   `ingestion/espn.py`'s module docstring — but its hardcoded constant table
   is a legitimate independent reference for what these ids mean) contains a
   hand-maintained `{id: full_name}` table that matches the live response
   id-for-id, including the exact same gap (no ids 31-36) and the exact same
   id 24 -> 'Arizona Coyotes'. id 24 is NOT in the live 2026-09-02 response
   at all (the Coyotes relocated to Utah in 2024, so ESPN's live proTeams
   list simply has no current entry for the relocated franchise), so 24 is
   sourced from this corroborating table only, not independently
   live-verified — included anyway because `store.seed_teams.NHL_TEAMS`
   itself keeps 'ARI' "for pre-relocation historical backfill", and this
   table should agree with that precedent rather than silently drop the one
   id most likely to appear in an older payload.
3. VALIDATED against real data already in this project's `players` table
   (created independently by `ingestion.nhl`, which DOES carry
   `team_tricode`) and against live `kona_player_info` lookups by name:
     id  6 -> EDM  Connor McDavid   (espn id 3895074; fixture + live)
     id 22 -> VAN  Elias Pettersson (players.team_tricode=VAN, nhl_id=8480012)
     id 16 -> PIT  Ryan Graves      (players.team_tricode=PIT, nhl_id=8477435)
     id 10 -> MTL  Adam Engstrom    (players.team_tricode=MTL, nhl_id=8483686)
     id 21 -> TOR  Auston Matthews  (live kona_player_info)
     id 23 -> WSH  Alex Ovechkin    (live kona_player_info)
     id 20 -> TBL  Nikita Kucherov, Andrei Vasilevskiy, Victor Hedman (live)
     id 37 -> VGK  Jack Eichel      (live kona_player_info)
   `id 0` ("FA") is deliberately excluded from PRO_TEAM_TRICODES — it is a
   sentinel for "no team", not a tricode, and every value in this table must
   be a real row in `store.seed_teams.NHL_TEAMS` (enforced by
   `tests/test_espn_enums.py`).

POSITIONS
---------
1. EMPIRICAL — every player in a live `kona_player_info` pull (limit=3000,
   1713 players) carries a `defaultPositionId` in {1, 2, 3, 4, 5} with no
   other value present (counts: 1->429, 2->288, 3->277, 4->537, 5->182).
2. IDENTIFIED by cross-checking players with well-known real positions in
   that same live pull:
     id 1 -> C  (Auston Matthews, Nathan MacKinnon, Sidney Crosby,
                 Connor McDavid, Jack Eichel — all centers)
     id 2 -> LW (Alex Ovechkin, Kirill Kaprizov — left wings)
     id 3 -> RW (Nikita Kucherov — right wing)
     id 4 -> D  (Cale Makar, Victor Hedman — defensemen)
     id 5 -> G  (Andrei Vasilevskiy, Igor Shesterkin — goaltenders)
3. CORROBORATED — `espn_api.hockey.player.Player.__init__` decodes
   `defaultPositionId` via:
       POSITION_MAP.get(defaultPositionId - 1 if defaultPositionId <= 3
                         else defaultPositionId)
   with `POSITION_MAP = {0: 'Center', 1: 'Left Wing', 2: 'Right Wing',
   3: 'Forward', 4: 'Defense', 5: 'Goalie', ...}` (that same dict is ALSO
   used for ESPN's separate `lineupSlotId`/`eligibleSlots` enumeration,
   which is why it has extra entries like 'Util'/'Bench'/'IR' that never
   appear as a `defaultPositionId`). Applying that transform reproduces
   exactly the empirical findings above: 1-1=0->'Center', 2-1=1->'Left
   Wing', 3-1=2->'Right Wing', 4 (no offset, since 4>3) ->'Defense',
   5 (no offset) ->'Goalie'.

`ingestion.nhl` IS such a consumer (see POSITION VOCABULARY above) — this
is corrected from an earlier claim that nothing else cared about the exact
string. The short conventional fantasy-hockey abbreviations below ('C',
'LW', 'RW', 'D', 'G') were kept as the shared vocabulary because they are
the more legible, already-conventional set, and only `ingestion.nhl`'s two
wing codes and one goalie literal needed translating to match them, versus
reworking this already cross-verified (Step 1 recon) table. Nothing here is
a guess about which *id* means which *position* — that part is
triple-sourced above.
"""

PRO_TEAM_TRICODES: dict[int, str] = {
    1: "BOS",
    2: "BUF",
    3: "CGY",
    4: "CHI",
    5: "DET",
    6: "EDM",
    7: "CAR",
    8: "LAK",
    9: "DAL",
    10: "MTL",
    11: "NJD",
    12: "NYI",
    13: "NYR",
    14: "OTT",
    15: "PHI",
    16: "PIT",
    17: "COL",
    18: "SJS",
    19: "STL",
    20: "TBL",
    21: "TOR",
    22: "VAN",
    23: "WSH",
    24: "ARI",  # legacy — relocated 2024; see module docstring, not live-verified
    25: "ANA",
    26: "FLA",
    27: "NSH",
    28: "WPG",
    29: "CBJ",
    30: "MIN",
    37: "VGK",
    124292: "SEA",
    129764: "UTA",
}

POSITIONS: dict[int, str] = {
    1: "C",
    2: "LW",
    3: "RW",
    4: "D",
    5: "G",
}


def tricode_for(pro_team_id: int | None) -> str | None:
    """Decode ESPN's proTeamId -> our tricode, or None if unknown.

    Never fabricates a tricode: an id outside PRO_TEAM_TRICODES (including
    ESPN's own `0` "FA" sentinel) returns None, exactly like a genuinely
    unrecognized id would.
    """
    if pro_team_id is None:
        return None
    return PRO_TEAM_TRICODES.get(pro_team_id)


def position_for(default_position_id: int | None) -> str | None:
    """Decode ESPN's defaultPositionId -> our position string, or None."""
    if default_position_id is None:
        return None
    return POSITIONS.get(default_position_id)


# ESPN's lineupSlotId -> what the slot means. DERIVED FROM THE DATA, not from a
# doc: across 1686 players in the 2027 kona payload, every slot's set of
# eligible defaultPositionIds pins its meaning exactly.
#
#   slot 0  only C eligible                      -> C
#   slot 1  overwhelmingly LW                    -> LW
#   slot 2  overwhelmingly RW                    -> RW
#   slot 3  C/LW/RW eligible, never D, never G   -> F   (any forward)
#   slot 4  ONLY D eligible                      -> D
#   slot 5  ONLY G eligible                      -> G
#   slot 6  every skater, but NOT G              -> UTIL
#   slot 7  everyone including G                 -> BE  (bench)
#   slot 8  everyone including G                 -> IR
#
# 6 vs 7/8 is the discriminating case: UTIL excluding goalies is what separates
# it from the bench, and it is why a goalie must never be counted against a
# util slot when computing replacement level.
LINEUP_SLOTS: dict[int, str] = {
    0: "C", 1: "LW", 2: "RW", 3: "F", 4: "D", 5: "G",
    6: "UTIL", 7: "BE", 8: "IR",
}

# Slots that hold an active player. BE/IR do not contribute to replacement
# level: a bench slot is not a lineup the league has to fill every night.
STARTING_SLOTS: frozenset[str] = frozenset({"C", "LW", "RW", "F", "D", "G", "UTIL"})


def slot_for(lineup_slot_id: int | None) -> str | None:
    """Decode ESPN's lineupSlotId -> slot name, or None if unknown."""
    if lineup_slot_id is None:
        return None
    return LINEUP_SLOTS.get(lineup_slot_id)
