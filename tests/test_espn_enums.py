"""Task 13 Step 3 — the decoded ESPN enumerations must never guess.

Every value must be a real tricode, unknown ids must yield None (not raise,
not fabricate), and at least the ids this task's recon actually verified
(task-13-report.md has the full transcript) are pinned here by name so a
future edit that silently reshuffles the table gets caught.
"""

from store.espn_enums import POSITIONS, PRO_TEAM_TRICODES, position_for, tricode_for
from store.seed_teams import NHL_TEAMS

VALID_TRICODES = {tricode for tricode, _ in NHL_TEAMS}


def test_every_pro_team_tricode_exists_in_nhl_teams():
    """A tricode PRO_TEAM_TRICODES emits but seed_teams doesn't know about
    would fail the team_tricode foreign key on write — this must never
    happen, not even for the legacy ARI entry."""
    for pro_team_id, tricode in PRO_TEAM_TRICODES.items():
        assert tricode in VALID_TRICODES, (
            f"proTeamId {pro_team_id} decodes to {tricode!r}, which is not "
            "in store.seed_teams.NHL_TEAMS"
        )


def test_pro_team_tricodes_has_one_entry_per_nhl_teams_row():
    """33 entries: one per row of NHL_TEAMS (32 active clubs + the legacy
    ARI entry seed_teams keeps for pre-relocation backfill). ESPN's own
    proTeams list has a 34th row — id 0, the 'FA' free-agent sentinel — but
    that is deliberately EXCLUDED here: it is not a tricode, so it must
    never be a value in this table at all."""
    assert len(PRO_TEAM_TRICODES) == 33
    assert len(PRO_TEAM_TRICODES) == len(NHL_TEAMS)


def test_positions_has_exactly_the_five_ids_espn_uses():
    """Live recon (1713 players) found defaultPositionId only ever takes
    values 1-5, with no gaps and nothing outside that range."""
    assert set(POSITIONS) == {1, 2, 3, 4, 5}


def test_tricode_for_unknown_id_is_none_not_a_guess():
    assert tricode_for(999999) is None
    assert tricode_for(0) is None, "ESPN's FA sentinel is not a real team"


def test_tricode_for_none_is_none():
    assert tricode_for(None) is None


def test_position_for_unknown_id_is_none_not_a_guess():
    assert position_for(0) is None
    assert position_for(999) is None


def test_position_for_none_is_none():
    assert position_for(None) is None


# --- Specific pairs verified during Step 1 recon (task-13-report.md) -------

def test_edmonton_id_verified_via_mcdavid():
    """Connor McDavid, ESPN id 3895074, proTeamId=6 in both the roster
    fixture and a live kona_player_info pull."""
    assert tricode_for(6) == "EDM"


def test_vancouver_id_verified_against_nhl_sourced_player_row():
    """Elias Pettersson: already in the players table with team_tricode=VAN
    (written independently by ingestion.nhl), and ESPN's live payload gives
    him proTeamId=22 — cross-source agreement, not a guess."""
    assert tricode_for(22) == "VAN"


def test_pittsburgh_id_verified_against_nhl_sourced_player_row():
    """Ryan Graves: players.team_tricode=PIT (from ingestion.nhl), ESPN live
    payload proTeamId=16 for the same normalized name."""
    assert tricode_for(16) == "PIT"


def test_vegas_id_verified_via_eichel():
    """Jack Eichel, live kona_player_info proTeamId=37."""
    assert tricode_for(37) == "VGK"


def test_position_ids_verified_via_named_players():
    """Auston Matthews (C), Alex Ovechkin (LW), Nikita Kucherov (RW), Cale
    Makar (D), Andrei Vasilevskiy (G) — five real players covering all five
    ids, cross-checked live."""
    assert position_for(1) == "C"
    assert position_for(2) == "LW"
    assert position_for(3) == "RW"
    assert position_for(4) == "D"
    assert position_for(5) == "G"
