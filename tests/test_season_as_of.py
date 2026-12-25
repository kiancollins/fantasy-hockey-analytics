"""A finished season's totals are immutable, so they are not capture-aware.

Found on 2026-11-11: re-running `ingest --sources nhl --season 2026` wrote a
second full set of rows under a new as_of_date, leaving 906 dead rows beneath
the live 940. The totals had not changed -- the season ended in April.
"""

from datetime import date

import pytest

from ingestion.nhl import season_as_of
from league_settings import LAST_COMPLETE_SEASON, SEASON
from store.identity import hockey_day, pinned_day


def test_a_finished_season_is_stamped_with_the_season():
    """Not with the day we happened to fetch it."""
    assert season_as_of(2022) == date(2022, 4, 30)
    assert season_as_of(2026) == date(2026, 4, 30)
    assert season_as_of(LAST_COMPLETE_SEASON) == date(LAST_COMPLETE_SEASON, 4, 30)


def test_a_finished_season_does_not_move_with_the_clock():
    """The property that makes a re-run idempotent rather than additive: the
    same backfill on two different days must produce the same key."""
    with pinned_day(date(2026, 11, 11)):
        first = season_as_of(2025)
    with pinned_day(date(2027, 3, 2)):
        second = season_as_of(2025)
    assert first == second == date(2025, 4, 30)


def test_the_season_being_played_keeps_the_clock():
    """Its totals change every night, and "what did his line look like last
    Tuesday" is exactly what the capture history is for."""
    pinned = date(2026, 11, 11)
    with pinned_day(pinned):
        assert season_as_of(SEASON) == pinned
        assert season_as_of(SEASON) == hockey_day()


def test_the_boundary_is_the_last_complete_season():
    """One either side, so a mistaken >= or > is caught."""
    assert season_as_of(LAST_COMPLETE_SEASON) != hockey_day()
    assert season_as_of(LAST_COMPLETE_SEASON + 1) == hockey_day()


@pytest.mark.parametrize("season", [2022, 2023, 2024, 2025, 2026])
def test_every_backfilled_season_gets_its_own_distinct_date(season):
    """Two seasons must never collide on one key -- that would make the stat
    tables' (player, season, split, source, as_of_date) uniqueness do nothing
    to separate them."""
    assert season_as_of(season).year == season
