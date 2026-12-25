"""Spec Blocker 9 — cross-source identity, priority-ordered.

(1) numeric id, (2) name+team+position, (3) alias table, (4) fuzzy -> REVIEW.
"""

import pytest

from store.identity import player_natural_key
from store.mapper import MapResult, SourceRow, describe_unmapped, resolve
from store.models import Player, Team
from store.normalize import name_variants, normalize_name


@pytest.fixture
def seeded(Session):
    s = Session()
    for tri, full in (("TOR", "Toronto Maple Leafs"), ("SJS", "San Jose Sharks"),
                      ("CAR", "Carolina Hurricanes"), ("NYR", "New York Rangers")):
        s.add(Team(tricode=tri, full_name=full))
    s.commit()
    return s


def _add(session, name, *, nhl_id=None, espn_id=None, team=None,
         pos="Forward", goalie=False):
    p = Player(
        full_name=name,
        normalized_name=normalize_name(name),
        nhl_id=nhl_id,
        espn_id=espn_id,
        team_tricode=team,
        primary_position=pos,
        is_goalie=goalie,
        natural_key=player_natural_key(
            nhl_id=nhl_id, espn_id=espn_id,
            normalized_name=normalize_name(name), team_tricode=team, position=pos),
    )
    session.add(p)
    session.commit()
    return p


# --- Priority 1: numeric id wins ------------------------------------------
def test_nhl_id_match_beats_everything(seeded):
    p = _add(seeded, "Mitchell Marner", nhl_id=8478483, team="TOR")
    row = SourceRow(source="nhl", source_id=8478483, full_name="Totally Wrong Name",
                    team_tricode="SJS", position="Defense", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == p.player_id
    assert result.method == "nhl_id"


def test_espn_id_match(seeded):
    p = _add(seeded, "Connor McDavid", espn_id=4233563, team="TOR")
    row = SourceRow(source="espn", source_id=4233563, full_name="Connor McDavid",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    assert resolve(seeded, row).method == "espn_id"


# --- Priority 2: name + team + position -----------------------------------
def test_name_team_position_match(seeded):
    p = _add(seeded, "William Nylander", nhl_id=8477939, team="TOR")
    row = SourceRow(source="espn", source_id=999, full_name="William Nylander",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == p.player_id
    assert result.method == "name_team_pos"


def test_accented_name_still_matches(seeded):
    """Tim Stützle / Tim Stutzle already worked; keep it working."""
    p = _add(seeded, "Tim Stützle", nhl_id=8482116, team="TOR")
    row = SourceRow(source="espn", source_id=1, full_name="Tim Stutzle",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    assert resolve(seeded, row).player_id == p.player_id


# --- Priority 3: the alias table (the actual Blocker 9 misses) -------------
@pytest.mark.parametrize("espn_name,nhl_name,team,nhl_id", [
    ("Mitch Marner", "Mitchell Marner", "TOR", 8478483),
    ("Alex Wennberg", "Alexander Wennberg", "SJS", 8477505),
    ("Zach Aston-Reese", "Zachary Aston-Reese", "TOR", 8479944),
])
def test_short_form_given_names_now_match(seeded, espn_name, nhl_name, team, nhl_id):
    # Explicit ids: str.hash is PYTHONHASHSEED-randomized, so deriving them
    # from the name would make this test non-deterministic across runs.
    p = _add(seeded, nhl_name, nhl_id=nhl_id, team=team)
    row = SourceRow(source="espn", source_id=None, full_name=espn_name,
                    team_tricode=team, position="Forward", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == p.player_id, f"{espn_name} should map to {nhl_name}"
    assert result.method in ("alias", "name_team_pos")


def test_name_variants_generates_the_expansion():
    variants = name_variants("Mitch Marner")
    assert "mitch marner" in variants
    assert "mitchell marner" in variants


# --- Task 13 fix round 1, Finding 2: two of the three NHL residuals from
# Step 7's live capture were fixable, diagnosed but left unfixed ------------

def test_given_name_short_form_created_first_then_long_form_arrives(seeded):
    """Real case from Task 13 Step 7's live capture: ESPN creates the player
    under its own short given name ('Jamie Oleksiak'), and the NHL stats
    report later arrives under the same person's full legal given name
    ('Jamieson Oleksiak'). GIVEN_NAME_EXPANSIONS' generic first-token rule
    already looks both directions (store/normalize.py's name_variants also
    tries short->long for the incoming name AND long->short against an
    existing short-form candidate) -- this only needed the 'jamie'->
    'jamieson' entry itself, which was missing."""
    p = _add(seeded, "Jamie Oleksiak", nhl_id=8476467, team="TOR", pos="Defense")
    row = SourceRow(source="nhl", source_id=None, full_name="Jamieson Oleksiak",
                    team_tricode="TOR", position="Defense", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == p.player_id, "Jamieson Oleksiak should map to Jamie Oleksiak"
    assert result.method in ("alias", "name_team_pos")


def test_normalize_name_folds_hyphens_to_spaces():
    """A hyphenated and a spaced form of the same name must normalize
    identically -- store.normalize.normalize_name did not fold hyphens,
    so 'Charles-Alexis Legault' (ESPN) and 'Charles Alexis Legault' (NHL)
    never reached the same normalized string."""
    assert normalize_name("Charles-Alexis Legault") == "charles alexis legault"
    assert normalize_name("Charles Alexis Legault") == "charles alexis legault"


def test_hyphenated_surname_matches_the_unhyphenated_form(seeded):
    """Real case from Task 13 Step 7's live capture: ESPN writes
    'Charles-Alexis Legault' (hyphenated), the NHL stats report writes
    'Charles Alexis Legault' (space) for the same real person. Folding
    hyphens in normalize_name collapses both to the same string directly --
    no one-off alias entry needed, and this generalizes to every other
    hyphenated name in the league, not just this one player."""
    p = _add(seeded, "Charles-Alexis Legault", nhl_id=8484428, team="CAR", pos="Defense")
    row = SourceRow(source="nhl", source_id=None, full_name="Charles Alexis Legault",
                    team_tricode="CAR", position="Defense", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == p.player_id, (
        "Charles Alexis Legault should map to Charles-Alexis Legault"
    )
    assert result.method == "name_team_pos", (
        "hyphen-folding should make this an EXACT normalized match, not "
        "merely an alias-table hit"
    )


# --- The duplicate-name case ----------------------------------------------
def test_two_sebastian_ahos_resolve_on_team(seeded):
    forward = _add(seeded, "Sebastian Aho", nhl_id=8478427, team="CAR", pos="Forward")
    defense = _add(seeded, "Sebastian Aho", nhl_id=8480222, team="NYR", pos="Defense")
    row = SourceRow(source="espn", source_id=None, full_name="Sebastian Aho",
                    team_tricode="NYR", position="Defense", is_goalie=False)
    assert resolve(seeded, row).player_id == defense.player_id


def test_ambiguous_duplicate_without_team_goes_to_review(seeded):
    """An unmapped free agent with neither team nor position is NOT guessed."""
    _add(seeded, "Sebastian Aho", nhl_id=8478427, team="CAR", pos="Forward")
    _add(seeded, "Sebastian Aho", nhl_id=8480222, team="NYR", pos="Defense")
    row = SourceRow(source="espn", source_id=None, full_name="Sebastian Aho",
                    team_tricode=None, position=None, is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id is None
    assert result.needs_review is True


def test_sequential_namesakes_without_team_do_not_merge(seeded):
    """Reproduces a live failure (2026-09-02 full capture): ESPN's market
    view carries no team/position at all, and TWO real players named
    "Sebastian Aho" each have their own ESPN id. Resolving them one at a
    time — as ingestion actually does — used to merge the second onto the
    first: after the first creates a Player, `_candidates_by_name` finds
    exactly ONE row for the second (len(candidates) == 1), so `_narrow`
    never got a chance to look at team/position, and the second row's
    DIFFERENT espn_id silently vanished into the first player's identity.
    The fix excludes a name-candidate whose own confirmed source id already
    differs from the incoming row's — ids from one source are unique by
    construction, so that mismatch is definitive proof it's a namesake, not
    a rematch.
    """
    row_a = SourceRow(source="espn", source_id=1111, full_name="Sebastian Aho",
                      team_tricode=None, position=None, is_goalie=False)
    result_a = resolve(seeded, row_a, create_missing=True)
    assert result_a.method == "created"

    row_b = SourceRow(source="espn", source_id=2222, full_name="Sebastian Aho",
                      team_tricode=None, position=None, is_goalie=False)
    result_b = resolve(seeded, row_b, create_missing=True)

    # The critical assertion: player B must NEVER resolve to player A's row.
    # Auto-creating a second player would also be wrong (masks a real
    # ambiguity as two unrelated new signings), so this must come back as
    # "needs review", not silently confident either way.
    assert result_b.player_id != result_a.player_id
    assert result_b.needs_review is True


def test_stated_team_matching_nobody_does_not_fall_back_to_position_only(seeded):
    """Fix round 1: a team that matches ZERO name-candidates is a
    contradiction, not "team unknown" — it must not let position-only
    filtering pick a confident winner from the un-narrowed pool."""
    forward = _add(seeded, "Sebastian Aho", nhl_id=8478427, team="CAR", pos="Forward")
    defense = _add(seeded, "Sebastian Aho", nhl_id=8480222, team="NYR", pos="Defense")
    row = SourceRow(source="espn", source_id=None, full_name="Sebastian Aho",
                    team_tricode="BOS", position="Defense", is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id is None, (
        "stated team BOS matches neither Aho; position alone must not "
        "silently resolve this to the NYR/Defense Aho"
    )
    assert result.needs_review is True
    assert result.method == "ambiguous"


# --- Priority 4: fuzzy is SURFACED, never auto-accepted --------------------
def test_fuzzy_near_match_is_flagged_not_accepted(seeded):
    _add(seeded, "Jonathan Marchessault", nhl_id=8476539, team="TOR")
    row = SourceRow(source="espn", source_id=None, full_name="Jonathon Marchesault",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id is None, "fuzzy matches must never auto-accept"
    assert result.needs_review is True
    assert result.method == "fuzzy_review"


# --- Creation path ---------------------------------------------------------
def test_unknown_player_is_created_with_a_natural_key(seeded):
    row = SourceRow(source="nhl", source_id=8484321, full_name="Rookie Newguy",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    result = resolve(seeded, row, create_missing=True)
    assert result.method == "created"
    created = seeded.get(Player, result.player_id)
    assert created.natural_key == "nhl:8484321"
    assert created.normalized_name == "rookie newguy"


def test_create_missing_false_reports_unmapped(seeded):
    row = SourceRow(source="nhl", source_id=None, full_name="Nobody Atall",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id is None
    assert result.method == "unmapped"
    # 'unmapped' means no candidate exists at all -- there is no human review
    # action that resolves it (unlike 'ambiguous'/'fuzzy_review', which DO set
    # needs_review=True). ingestion.runner.record_unmapped and every
    # ingestion call site already route 'unmapped' to no_counterpart, not
    # needs_review, on result.method directly -- this pins MapResult's own
    # needs_review flag to agree with that, so `if result.needs_review` (the
    # obvious way to consume this field) can never give the OPPOSITE
    # classification from what the runner actually does with it.
    assert result.needs_review is False


def test_describe_unmapped_is_human_readable(seeded):
    row = SourceRow(source="espn", source_id=42, full_name="Mystery Man",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    text = describe_unmapped(row)
    assert "Mystery Man" in text and "TOR" in text and "espn" in text


def test_natural_key_is_never_recomputed_on_rematch(seeded):
    """Correction 10: learning an nhl_id must not mutate natural_key."""
    p = _add(seeded, "Sam Player", espn_id=555, team="TOR")
    before = p.natural_key
    row = SourceRow(source="espn", source_id=555, full_name="Sam Player",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    resolve(seeded, row)
    seeded.refresh(p)
    assert p.natural_key == before == "espn:555"


# --- Task 13 fix round 1, Finding 1 -----------------------------------------
# store.mapper._narrow's position branch does a literal string comparison on
# Player.primary_position. That branch is worthless if the two sources that
# populate it disagree on what string means "left wing" -- this pins the two
# real production encoders to the SAME vocabulary, not just to each other's
# past behavior (a self-referential test would pass even if both drifted
# together).
def test_nhl_and_espn_position_vocabularies_agree():
    from ingestion.nhl import GOALIE_POSITION, _position_for_code
    from store.espn_enums import position_for

    assert _position_for_code("C") == position_for(1) == "C"
    assert _position_for_code("L") == position_for(2) == "LW"
    assert _position_for_code("R") == position_for(3) == "RW"
    assert _position_for_code("D") == position_for(4) == "D"
    # NHL's goalie report never carries a positionCode at all (ingestion.nhl
    # writes a fixed literal for goalie rows instead) -- compare that literal
    # directly against ESPN's decoded goalie position.
    assert GOALIE_POSITION == position_for(5) == "G"
