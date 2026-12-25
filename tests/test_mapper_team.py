"""A player follows his club, and ESPN is allowed to change a player's id.

Two defects found together on 2026-10-27, both from the same cause: the hub was
written once at creation and then trusted forever.

`team_tricode` never updated, so thirty players in one league were on the wrong
club -- and the page reads a player's games as schedule[nhl_team], so each of
them had another team's fixtures in his schedule panel.

The id case is the mapper being RIGHT: ESPN replaced Alexander Nikishin's id
between captures, _candidates_by_name correctly refused to guess, and a human
verdict settles it.
"""

from datetime import date

import pytest

from store.identity import player_natural_key
from store.manual_mappings import MANUAL_VERDICTS
from store.mapper import SourceRow, resolve
from store.models import ManualMapping, Player, Team
from store.seed_teams import NHL_TEAMS


@pytest.fixture
def seeded(Session):
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    return session


def _add(session, name, *, espn_id=None, nhl_id=None, team="WPG", pos="G",
         goalie=True):
    p = Player(full_name=name, normalized_name=name.lower(), espn_id=espn_id,
               nhl_id=nhl_id, team_tricode=team, primary_position=pos,
               is_goalie=goalie,
               natural_key=player_natural_key(
                   nhl_id=nhl_id, espn_id=espn_id, normalized_name=name.lower(),
                   team_tricode=team, position=pos))
    session.add(p)
    session.flush()
    return p


def test_a_traded_player_moves_to_his_new_club(seeded):
    """The live case: ESPN moved Hellebuyck from WPG to NJD between the
    2026-10-20 and 2026-10-25 captures and our hub kept saying WPG."""
    session = seeded
    hub = _add(session, "Connor Hellebuyck", espn_id=3020225, team="WPG")
    session.commit()

    result = resolve(session, SourceRow(
        source="espn", source_id=3020225, full_name="Connor Hellebuyck",
        team_tricode="NJD", position="G", is_goalie=True))
    session.commit()

    assert result.player_id == hub.player_id, "still the same man"
    assert session.get(Player, hub.player_id).team_tricode == "NJD"


def test_a_row_with_no_club_does_not_erase_the_one_we_have(seeded):
    """An unsigned player's market row carries proTeamId 0, which decodes to
    None. "ESPN did not say" is not "he has no club" -- erasing it would send
    his schedule panel to no team at all."""
    session = seeded
    hub = _add(session, "Connor Hellebuyck", espn_id=3020225, team="NJD")
    session.commit()

    resolve(session, SourceRow(
        source="espn", source_id=3020225, full_name="Connor Hellebuyck",
        team_tricode=None, position="G", is_goalie=True))
    session.commit()
    assert session.get(Player, hub.player_id).team_tricode == "NJD"


def test_the_nhl_side_can_move_him_too(seeded):
    """Not an ESPN-only path: the nhl source resolves by nhl_id and must be
    able to correct the club as well."""
    session = seeded
    hub = _add(session, "Connor Hellebuyck", nhl_id=8476945, team="WPG")
    session.commit()

    resolve(session, SourceRow(
        source="nhl", source_id=8476945, full_name="Connor Hellebuyck",
        team_tricode="NJD", position="G", is_goalie=True))
    session.commit()
    assert session.get(Player, hub.player_id).team_tricode == "NJD"


def test_a_different_man_on_that_club_is_untouched(seeded):
    """A regression that wrote the club onto every candidate, rather than the
    matched player, would still pass the tests above."""
    session = seeded
    moved = _add(session, "Connor Hellebuyck", espn_id=3020225, team="WPG")
    other = _add(session, "Eric Comrie", espn_id=3024863, team="WPG")
    session.commit()

    resolve(session, SourceRow(
        source="espn", source_id=3020225, full_name="Connor Hellebuyck",
        team_tricode="NJD", position="G", is_goalie=True))
    session.commit()
    assert session.get(Player, moved.player_id).team_tricode == "NJD"
    assert session.get(Player, other.player_id).team_tricode == "WPG"


# ---------------------------------------------------------------------------
# ESPN superseding an id
# ---------------------------------------------------------------------------

def test_a_superseded_espn_id_is_refused_not_guessed(seeded):
    """_candidates_by_name drops a candidate whose espn_id is set and
    different, on the stated grounds that "ids from one source are unique by
    construction, so this is never a false exclusion". ESPN broke that premise
    on 2026-10-25 by reissuing Nikishin under a new id.

    The refusal is correct behaviour, not the bug: two ESPN ids on one name is
    exactly as consistent with two people as with one, and the mapper must not
    pick. This pins the refusal so the verdict below is never silently made
    unnecessary by a mapper change that starts guessing.
    """
    session = seeded
    _add(session, "Alexander Nikishin", espn_id=5188393, team="CAR", pos="D",
         goalie=False)
    session.commit()

    result = resolve(session, SourceRow(
        source="espn", source_id=4915850, full_name="Alexander Nikishin",
        team_tricode="CAR", position="D", is_goalie=False),
        create_missing=False)
    assert result.player_id is None
    assert result.needs_review is True


def test_the_verdict_settles_the_superseded_id(seeded):
    """And with the human verdict recorded, the same row resolves to the man we
    already hold -- which is what takes `ingest --all` from red back to green.
    """
    session = seeded
    hub = _add(session, "Alexander Nikishin", espn_id=5188393, team="CAR",
               pos="D", goalie=False)
    session.add(ManualMapping(source="espn", source_id=4915850, verdict="same",
                              target_natural_key=hub.natural_key,
                              note="ESPN superseded his id on 2026-10-25."))
    session.commit()

    result = resolve(session, SourceRow(
        source="espn", source_id=4915850, full_name="Alexander Nikishin",
        team_tricode="CAR", position="D", is_goalie=False))
    assert result.player_id == hub.player_id
    assert result.method == "manual"


def test_the_recorded_verdict_points_at_the_row_we_actually_hold(seeded):
    """The verdict file names a natural_key by hand, and a typo there raises
    only at ingest time. Check the shipped entry is well formed."""
    v = [x for x in MANUAL_VERDICTS
         if x.source == "espn" and x.source_id == 4915850]
    assert len(v) == 1, "the Nikishin verdict should be recorded exactly once"
    assert v[0].verdict == "same"
    assert v[0].target_natural_key == "espn:5188393"
