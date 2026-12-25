"""Offline coverage for the reconciliation gate's own comparison logic.

tests/test_reconciliation.py is marked `live` (it hits real ESPN/NHL APIs),
so nothing in the default `pytest -q` run ever executes it or proves its
core assertion actually fires. This file imports the pure comparison
function it uses and drives it with synthetic data — no network, no `live`
marker — so the gate's most important behaviour (fail loud, never skip
quietly) has real offline coverage.

Fix round 1, Finding 1: `assert_stat_matches` used to `pytest.skip()` when
ESPN had no value for a statId, which is exactly what a renumbered/removed
stat id looks like — converting the one event this gate exists to catch
into a silent pass. These tests prove the hardened version fails instead.
"""

import pytest

from tests.test_reconciliation import assert_stat_matches


def test_matching_values_pass_silently():
    player = {"stats": [{"statSourceId": 0, "statSplitTypeId": 0,
                         "scoringPeriodId": 0, "stats": {"13": 48.0}}]}
    nhl_row = {"goals": 48}
    assert_stat_matches(player, nhl_row, stat_id="13", nhl_field="goals",
                        label="Synthetic Player")  # must not raise


def test_mismatched_values_fail():
    player = {"stats": [{"statSourceId": 0, "statSplitTypeId": 0,
                         "scoringPeriodId": 0, "stats": {"13": 47.0}}]}
    nhl_row = {"goals": 48}
    with pytest.raises(AssertionError, match="ESPN 47.0 != NHL 48"):
        assert_stat_matches(player, nhl_row, stat_id="13", nhl_field="goals",
                            label="Synthetic Player")


def test_missing_espn_value_fails_hard_instead_of_skipping():
    """The regression test for Finding 1. Simulates ESPN having renumbered
    away statId 13 entirely (e.g. only unrelated stat ids remain in the
    payload) without touching the live API."""
    player = {"stats": [{"statSourceId": 0, "stats": {"999": 1.0}}]}
    nhl_row = {"goals": 48}

    with pytest.raises(pytest.fail.Exception, match="ESPN returned NO value"):
        assert_stat_matches(player, nhl_row, stat_id="13", nhl_field="goals",
                            label="Synthetic Player")


def test_missing_espn_value_does_not_skip():
    """Belt-and-suspenders: prove the failure is a hard fail, specifically
    NOT a skip. A test suite that skips here would still show green."""
    player = {"stats": []}
    nhl_row = {"wins": 24}

    with pytest.raises(pytest.fail.Exception):
        assert_stat_matches(player, nhl_row, stat_id="1", nhl_field="wins",
                            label="Synthetic Goalie")
    # If this had been pytest.skip(), the exception type would be
    # pytest.skip.Exception (a Skipped, not a Failed) — confirm it isn't.
    try:
        assert_stat_matches(player, nhl_row, stat_id="1", nhl_field="wins",
                            label="Synthetic Goalie")
    except BaseException as exc:  # noqa: BLE001 — inspecting the type IS the point
        assert not isinstance(exc, pytest.skip.Exception)
        assert isinstance(exc, pytest.fail.Exception)
