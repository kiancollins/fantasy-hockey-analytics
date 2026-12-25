"""Both leagues must be addressable, and team counts must NOT be hardcoded."""

import pytest

from league_settings import (LAST_COMPLETE_SEASON, LEAGUES, SEASON, LeagueRef,
                             league_by_id)

DYNASTY = 1408458224
REDRAFT = 781698385


def test_both_leagues_present():
    ids = {lg.league_id for lg in LEAGUES.values()}
    assert ids == {DYNASTY, REDRAFT}


def test_keys_are_stable_slugs():
    assert set(LEAGUES) == {"dynasty", "redraft"}
    assert LEAGUES["dynasty"].league_id == DYNASTY
    assert LEAGUES["redraft"].league_id == REDRAFT


def test_only_dynasty_is_a_keeper_league():
    assert LEAGUES["dynasty"].is_keeper is True
    assert LEAGUES["redraft"].is_keeper is False


def test_lookup_by_id():
    assert league_by_id(REDRAFT).key == "redraft"
    with pytest.raises(KeyError):
        league_by_id(999)


def test_team_count_is_not_hardcoded():
    """Dynasty goes 9 -> 10 in 2027 (spec §7.4). Counts come from the
    ingested league_settings row, never from this module."""
    assert not hasattr(LEAGUES["dynasty"], "team_count")


def test_season_is_a_plausible_ending_year():
    assert 2020 <= SEASON <= 2100


def test_the_complete_season_never_runs_ahead_of_the_played_one():
    """LAST_COMPLETE_SEASON is what anything needing real stats pins -- the §9
    reconciliation gate above all. It can equal SEASON (the season finished)
    or trail it by one (the season is under way, or has not started). Ahead of
    SEASON it would point at a season that does not exist yet, and the gate
    would reconcile empty against empty and report green."""
    assert LAST_COMPLETE_SEASON in (SEASON, SEASON - 1)


def test_leagueref_is_frozen():
    with pytest.raises(Exception):
        LEAGUES["dynasty"].league_id = 1
