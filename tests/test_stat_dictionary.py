"""Spec §5.3 + Correction 12 — we own the stat mapping, keyed by position."""

import json
from pathlib import Path

from ingestion import espn
from store import raw
from store.stat_dictionary import (
    SCORING_STAT_IDS,
    STAT_DICTIONARY,
    canonical_column,
    lookup,
)

FIX_SETTINGS = Path(__file__).parent / "fixtures" / "espn_settings_dynasty.json"
DYNASTY = 1408458224


def test_every_stored_statdef_has_a_real_column_on_its_model():
    """Guard the WHOLE dictionary: any stored StatDef whose column is absent
    from its model is a silent scoring hole (this is exactly how hat_tricks —
    statId 28, worth 2.0 pts — went un-ingested with no error). Derived stats
    (stored=False, e.g. win_pct) are intentionally column-less and skipped."""
    from store.models import GoalieStat, NhlStat

    skater_cols = set(NhlStat.__table__.columns.keys())
    goalie_cols = set(GoalieStat.__table__.columns.keys())

    missing = []
    for (stat_id, player_type), d in STAT_DICTIONARY.items():
        if not d.stored:
            continue
        cols = skater_cols if player_type == "skater" else goalie_cols
        if d.column not in cols:
            missing.append(f"{stat_id}/{player_type} -> {d.column!r}")

    assert not missing, (
        "stat_dictionary maps these to columns that do not exist on the model: "
        + ", ".join(missing)
    )


def test_scoring_stats_all_present_for_the_right_position():
    """The 13 scoring stats from spec §2.1 must all resolve."""
    skater = {"13": "goals", "14": "assists", "38": "ppp", "39": "shp",
              "28": "hat_tricks", "29": "shots_on_goal", "31": "hits",
              "32": "blocks"}
    goalie = {"1": "wins", "4": "goals_against", "6": "saves",
              "7": "shutouts", "9": "ot_losses"}
    for sid, col in skater.items():
        assert canonical_column(sid, "skater") == col, sid
    for sid, col in goalie.items():
        assert canonical_column(sid, "goalie") == col, sid


def test_stat_30_is_games_played_for_BOTH_positions():
    """Corrected 2026-08-18: Blackwood 39 GP / 36 GS disambiguates what
    Hellebuyck could not — 30 is GP regardless of position."""
    assert canonical_column("30", "skater") == "games_played"
    assert canonical_column("30", "goalie") == "games_played"


def test_goalie_games_started_is_stat_0_not_a_named_GS_key():
    """Corrected 2026-09-18. The earlier entry mapped a NAMED "GS" key, which
    does not occur anywhere in the kona payload. statId 0 is games started,
    reconciled 66/66 against the NHL API's gamesStarted, and it is distinct
    from statId 30 (games played) for every goalie who was ever relieved."""
    assert canonical_column("0", "goalie") == "games_started"
    assert canonical_column("GS", "goalie") is None
    assert canonical_column("0", "skater") is None
    assert canonical_column("30", "goalie") == "games_played"


def test_goalie_rate_stats_map_to_the_float_columns():
    """Decoded 2026-09-18 by arithmetic identity across the live payload; these
    are the four that would be silently flattened if written as ints."""
    assert canonical_column("11", "goalie") == "save_pct"
    assert canonical_column("10", "goalie") == "gaa"
    assert canonical_column("8", "goalie") == "toi_seconds"
    assert canonical_column("3", "goalie") == "shots_against"


def test_duplicate_30_and_34_collapse_to_one_column():
    assert canonical_column("34", "skater") == canonical_column("30", "skater")


def test_position_awareness_actually_separates_the_two_sets():
    """A goalie-only id must not resolve against a skater row."""
    assert canonical_column("1", "skater") is None
    assert canonical_column("6", "skater") is None
    assert canonical_column("31", "goalie") is None


def test_every_entry_declares_provenance():
    allowed = {"screenshot_confirmed", "data_inferred", "unknown"}
    for key, sd in STAT_DICTIONARY.items():
        assert sd.provenance in allowed, key


def test_resolved_ids_are_marked_data_inferred():
    for sid, ptype in (("30", "skater"), ("16", "skater"), ("25", "skater")):
        assert lookup(sid, ptype).provenance == "data_inferred"


def test_unknown_id_returns_none_rather_than_guessing():
    assert lookup("99999", "skater") is None
    assert canonical_column("99999", "goalie") is None


def test_scoring_ids_match_the_league_scoring_vector(Session, tmp_path, monkeypatch):
    """Was a tautology: compared SCORING_STAT_IDS against a hand-copied
    duplicate of its own definition (the exact same literal set, typed
    twice), so it would pass no matter what the league actually scores and
    its name promised the opposite of what it checked.

    Now compares against the REAL ingested scoring vector: the nonzero-
    valued keys of `league_settings.scoring_json`, built by running the
    committed dynasty settings fixture through the actual
    `transform_league_settings` ingestion path -- not a second hardcoded
    literal. A real scoring change (ESPN starts/stops awarding points for
    some stat id) changes which keys come back nonzero and fails this;
    nothing the league does can ever fail the old version."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    session = Session()
    payload = raw.land(session, source="espn", endpoint="mSettings",
                       params={"league_id": DYNASTY},
                       body=FIX_SETTINGS.read_bytes())
    session.commit()
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()

    scored_ids = {k for k, v in json.loads(row.scoring_json).items() if v != 0}
    assert scored_ids == SCORING_STAT_IDS


def test_lookup_is_keyed_on_the_pair_not_the_id_alone():
    assert ("30", "skater") in STAT_DICTIONARY
    assert ("30", "goalie") in STAT_DICTIONARY
    assert STAT_DICTIONARY[("30", "skater")] is not STAT_DICTIONARY[("30", "goalie")]
