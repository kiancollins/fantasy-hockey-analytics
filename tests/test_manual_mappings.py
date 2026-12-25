"""The manual-review dequeue path (spec §5.2.1, Blocker 9's second half).

A verdict on a specific (source, source_id) settles ONE case the auto-mapper is
right to refuse, so the run can go green — while any NEW ambiguity still fails
loudly, because verdicts are keyed on an id, never on a name.

Consulted as Priority 0 in store.mapper.resolve().
"""

import pytest

from ingestion.runner import record_unmapped
from store.identity import player_natural_key
from store.mapper import SourceRow, resolve
from store.models import ManualMapping, Player, Team
from store.normalize import name_variants, normalize_name


@pytest.fixture
def seeded(Session):
    s = Session()
    for tri, full in (("CAR", "Carolina Hurricanes"), ("VAN", "Vancouver Canucks")):
        s.add(Team(tricode=tri, full_name=full))
    s.commit()
    return s


def _add(session, name, *, nhl_id=None, espn_id=None, team=None, pos="Forward"):
    p = Player(
        full_name=name, normalized_name=normalize_name(name),
        nhl_id=nhl_id, espn_id=espn_id, team_tricode=team, primary_position=pos,
        natural_key=player_natural_key(nhl_id=nhl_id, espn_id=espn_id,
                                       normalized_name=normalize_name(name),
                                       team_tricode=team, position=pos),
    )
    session.add(p)
    session.commit()
    return p


def _verdict(session, source, source_id, verdict, target=None):
    session.add(ManualMapping(source=source, source_id=source_id,
                              verdict=verdict, target_natural_key=target))
    session.commit()


# --- ignore: a stale/duplicate id, skipped, never a failure ----------------
def test_ignore_verdict_returns_ignored_not_review(seeded):
    _verdict(seeded, "espn", 2486992, "ignore")
    row = SourceRow(source="espn", source_id=2486992, full_name="Andrew Agozzino",
                    team_tricode="VAN", position="LW", is_goalie=False)
    result = resolve(seeded, row, create_missing=True)
    assert result.player_id is None
    assert result.method == "ignored"
    assert result.needs_review is False


def test_record_unmapped_drops_ignored(seeded):
    """An 'ignored' result must land in NEITHER bucket — not needs_review
    (would keep the run red) and not no_counterpart (would clutter the log)."""
    from store.mapper import MapResult
    needs_review, no_counterpart = [], []
    row = SourceRow(source="espn", source_id=1, full_name="X", team_tricode=None,
                    position=None, is_goalie=False)
    record_unmapped(needs_review, no_counterpart, MapResult(None, "ignored"), row)
    assert needs_review == [] and no_counterpart == []


# --- distinct: mint a deliberately separate player despite a namesake ------
def test_distinct_verdict_mints_separate_player(seeded):
    forward = _add(seeded, "Sebastian Aho", espn_id=3904173, team="CAR", pos="C")
    _verdict(seeded, "espn", 4272688, "distinct")
    # market row: same name, NO team/position to narrow on — normally ambiguous
    row = SourceRow(source="espn", source_id=4272688, full_name="Sebastian Aho",
                    team_tricode=None, position=None, is_goalie=False)
    result = resolve(seeded, row, create_missing=True)
    assert result.method == "manual_distinct"
    assert result.player_id != forward.player_id
    minted = seeded.get(Player, result.player_id)
    assert minted.espn_id == 4272688


def test_distinct_verdict_is_idempotent_second_row_reuses(seeded):
    """The same id in the other league must reuse the minted row, not
    re-create it (which would violate the espn_id unique constraint)."""
    _add(seeded, "Sebastian Aho", espn_id=3904173, team="CAR", pos="C")
    _verdict(seeded, "espn", 4272688, "distinct")
    row = SourceRow(source="espn", source_id=4272688, full_name="Sebastian Aho",
                    team_tricode=None, position=None, is_goalie=False)
    first = resolve(seeded, row, create_missing=True)
    second = resolve(seeded, row, create_missing=True)
    assert second.player_id == first.player_id
    assert second.method == "espn_id"  # found by crosswalk the second time


# --- same: this id IS an already-known player, referenced by stable key ----
def test_same_verdict_maps_to_target_without_stamping_id(seeded):
    star = _add(seeded, "Elias Pettersson", espn_id=4233566, team="VAN", pos="C")
    assert star.natural_key == "espn:4233566"
    _verdict(seeded, "nhl", 8480012, "same", target="espn:4233566")
    row = SourceRow(source="nhl", source_id=8480012, full_name="Elias Pettersson",
                    team_tricode="VAN", position="C", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == star.player_id
    assert result.method == "manual"
    seeded.refresh(star)
    # 'same' must NOT stamp nhl_id — the id whose slot may already be taken.
    assert star.nhl_id is None


def test_same_verdict_with_missing_target_raises(seeded):
    _verdict(seeded, "nhl", 999, "same", target="espn:does-not-exist")
    row = SourceRow(source="nhl", source_id=999, full_name="Ghost", team_tricode="VAN",
                    position="C", is_goalie=False)
    with pytest.raises(ValueError, match="does not"):
        resolve(seeded, row)


# --- the non-allowlist property: an UNLISTED ambiguity still fails ----------
def test_unlisted_ambiguity_still_needs_review(seeded):
    """A verdict for ONE id must not silence a DIFFERENT ambiguous player."""
    _add(seeded, "Sebastian Aho", nhl_id=8480222, team="CAR", pos="C")
    _add(seeded, "Sebastian Aho", nhl_id=8484444, team="VAN", pos="D")
    _verdict(seeded, "espn", 4272688, "distinct")  # a verdict for a DIFFERENT id
    # This id has no verdict and no team to narrow on -> still ambiguous.
    row = SourceRow(source="espn", source_id=555, full_name="Sebastian Aho",
                    team_tricode=None, position=None, is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id is None
    assert result.needs_review is True
    assert result.method == "ambiguous"


# --- The two Elias Petterssons, resolved across all three name spellings ----
def test_dfo_alias_links_defenseman_not_forward(seeded):
    """The forward is "Elias Pettersson" (both ESPN & NHL); the defenseman is
    "Elias N. Pettersson" (ESPN) / "Elias Nils Pettersson" (Daily Faceoff) —
    a different real person. The id-less DFO row must resolve to the DEFENSEMAN
    via the alias, never the forward (that mix-up is the bug this guards)."""
    forward = _add(seeded, "Elias Pettersson", espn_id=4233566, team="VAN", pos="C")
    dman = _add(seeded, "Elias N. Pettersson", espn_id=5238086, team="VAN", pos="D")
    assert "elias n. pettersson" in name_variants("Elias Nils Pettersson")
    row = SourceRow(source="dailyfaceoff", source_id=None,
                    full_name="Elias Nils Pettersson", team_tricode="VAN",
                    position=None, is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id == dman.player_id
    assert result.player_id != forward.player_id


def test_same_verdict_links_nhl_defenseman_to_espn_record(seeded):
    """NHL calls the defenseman plain "Elias Pettersson" (collides with the
    forward, no shared id) — the 'same' verdict is how his NHL id reaches his
    ESPN-created row instead of stamping onto the forward."""
    forward = _add(seeded, "Elias Pettersson", espn_id=4233566, team="VAN", pos="C")
    dman = _add(seeded, "Elias N. Pettersson", espn_id=5238086, team="VAN", pos="D")
    _verdict(seeded, "nhl", 8483678, "same", target="espn:5238086")
    row = SourceRow(source="nhl", source_id=8483678, full_name="Elias Pettersson",
                    team_tricode="VAN", position="D", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == dman.player_id
    assert result.player_id != forward.player_id
    # the forward's crosswalk must be untouched by the defenseman's row
    seeded.refresh(forward)
    assert forward.nhl_id is None
