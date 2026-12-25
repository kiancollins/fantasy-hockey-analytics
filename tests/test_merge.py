"""store.merge — the Global Constraints' merge invariant, finally implemented.

The follow-ups doc recorded it as "benign today -- the mapper reaches the same
row by name before a second is created". It is not: the live DB carries eight
men split across two rows each, and the split costs them their time on ice,
because TOI comes from the nhl-source rows and the page reads the espn-keyed
player.
"""

from datetime import date

import pytest
from sqlalchemy import select

from store.identity import player_natural_key
from store.merge import SIMILARITY, merge_players, split_candidates
from store.models import (EspnRoster, GoalieStat, LineDeployment, NhlStat,
                          Player, Team)
from store.seed_teams import NHL_TEAMS

AS_OF = date(2026, 10, 15)
DYNASTY = 1408458224


@pytest.fixture
def seeded(Session):
    """A session with only the teams table seeded."""
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    return session


def _player(session, name, *, espn_id=None, nhl_id=None, team="WPG", pos="C",
            goalie=False):
    p = Player(full_name=name, normalized_name=name.lower(), espn_id=espn_id,
               nhl_id=nhl_id, team_tricode=team, primary_position=pos,
               is_goalie=goalie,
               natural_key=player_natural_key(
                   nhl_id=nhl_id, espn_id=espn_id, normalized_name=name.lower(),
                   team_tricode=team, position=pos))
    session.add(p)
    session.flush()
    return p


@pytest.fixture
def split(Session):
    """The real shape: an espn-keyed row with roster/market and an nhl-keyed
    orphan carrying only the NHL-sourced stats (TOI among them)."""
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()

    keeper = _player(session, "Danny Zhilkin", espn_id=5122414)
    orphan = _player(session, "Danil Zhilkin", nhl_id=8483526)

    # ESPN's view of him: roster rows and espn-sourced stats, no TOI.
    session.add(EspnRoster(league_id=DYNASTY, player_id=keeper.player_id,
                           season=2027, as_of_date=AS_OF, espn_team_id=10,
                           is_free_agent=False))
    session.add(NhlStat(player_id=keeper.player_id, season=2026, split="total",
                        source="espn", as_of_date=AS_OF, games_played=6,
                        goals=2))
    # The NHL's view: the same season, but the row that carries time on ice.
    session.add(NhlStat(player_id=orphan.player_id, season=2026, split="total",
                        source="nhl", as_of_date=AS_OF, games_played=6,
                        atoi_seconds=4200))
    session.add(LineDeployment(player_id=orphan.player_id, as_of_date=AS_OF,
                               team_tricode="WPG", forward_line=3))
    session.commit()
    return session, keeper, orphan


def test_the_orphans_rows_move_to_the_keeper(split):
    session, keeper, orphan = split
    keep_id, drop_id = keeper.player_id, orphan.player_id

    report = merge_players(session, keep=keep_id, drop=drop_id)
    session.commit()

    assert report.moved["nhl_stats"] == 1
    assert report.moved["line_deployments"] == 1

    # The whole point: the keeper now has the nhl-sourced row, so his TOI is
    # reachable from the player the page actually renders.
    nhl_row = session.scalars(select(NhlStat).filter_by(
        player_id=keep_id, source="nhl")).one()
    assert nhl_row.atoi_seconds == 4200
    # ...without losing the espn-sourced one beside it.
    assert session.scalars(select(NhlStat).filter_by(
        player_id=keep_id, source="espn")).one().goals == 2


def test_the_crosswalk_folds_onto_the_survivor(split):
    """The invariant's actual words: the surviving row carries BOTH ids, so the
    next capture from either source resolves straight to him."""
    session, keeper, orphan = split
    keep_id = keeper.player_id

    merge_players(session, keep=keep_id, drop=orphan.player_id)
    session.commit()

    survivor = session.get(Player, keep_id)
    assert survivor.espn_id == 5122414
    assert survivor.nhl_id == 8483526, "the dropped row's nhl_id must survive"


def test_the_dropped_row_is_gone(split):
    session, keeper, orphan = split
    drop_id = orphan.player_id
    merge_players(session, keep=keeper.player_id, drop=drop_id)
    session.commit()
    assert session.get(Player, drop_id) is None


def test_a_keeper_with_its_own_id_keeps_it(Session):
    """Only an EMPTY crosswalk slot is filled. A merge must never overwrite an
    id the survivor already had -- that would repoint a real crosswalk at
    another man's source row."""
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    keeper = _player(session, "Keeper", espn_id=111, nhl_id=222)
    orphan = _player(session, "Keeper Variant", nhl_id=333)
    session.commit()

    merge_players(session, keep=keeper.player_id, drop=orphan.player_id)
    session.commit()
    assert session.get(Player, keeper.player_id).nhl_id == 222


def test_a_colliding_row_is_dropped_not_duplicated(Session):
    """Both rows can hold the same measurement -- same season, split, source and
    date. Repointing both would break the uniqueness key, so the keeper's wins
    and the orphan's is deleted."""
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    keeper = _player(session, "Keeper", espn_id=111)
    orphan = _player(session, "Keeper Variant", nhl_id=222)
    keys = dict(season=2026, split="total", source="nhl", as_of_date=AS_OF)
    session.add(NhlStat(player_id=keeper.player_id, goals=9, **keys))
    session.add(NhlStat(player_id=orphan.player_id, goals=1, **keys))
    session.commit()

    report = merge_players(session, keep=keeper.player_id, drop=orphan.player_id)
    session.commit()

    rows = session.scalars(select(NhlStat).filter_by(
        player_id=keeper.player_id)).all()
    assert len(rows) == 1, "the uniqueness key must still hold after a merge"
    assert rows[0].goals == 9, "the keeper's own row wins"
    assert report.collided["nhl_stats"] == 1


def test_merging_a_player_into_himself_is_refused(split):
    session, keeper, _ = split
    with pytest.raises(ValueError):
        merge_players(session, keep=keeper.player_id, drop=keeper.player_id)


def test_candidates_pair_a_shortened_name_across_the_sources(Session):
    """The three pairs a 0.80 threshold silently cut: a shortened first name
    costs more ratio than a respelled one, so Freddy/Frederick (0.788),
    Tommy/Thomas (0.783) and Sammy/Samuel (0.783) all sat just under it while
    being the same men."""
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    keep = _player(session, "Frederick Gaudreau", espn_id=3149649, team="SEA")
    drop = _player(session, "Freddy Gaudreau", nhl_id=8477919, team="SEA")
    # Both sides carry 2025-26, which is what makes them one man rather than
    # two similar names (the shared-season test added 2026-11-11).
    session.add(NhlStat(player_id=keep.player_id, season=2026, split="total",
                        source="espn", as_of_date=AS_OF, games_played=68))
    session.add(NhlStat(player_id=drop.player_id, season=2026, split="total",
                        source="nhl", as_of_date=AS_OF, games_played=68))
    session.commit()

    pairs = split_candidates(session)
    assert len(pairs) == 1
    assert pairs[0].keep.full_name == "Frederick Gaudreau"
    assert pairs[0].drop.full_name == "Freddy Gaudreau"
    assert SIMILARITY <= pairs[0].similarity < 0.80, (
        "this pair is exactly the one a 0.80 cut would lose")


def test_two_different_men_are_not_proposed(Session):
    """A.J. Greer against Anthony Greco, the live DB's closest non-pair: a
    shared club, a shared position and most of a surname is not a person."""
    session = Session()
    for tricode, full_name in NHL_TEAMS:
        session.add(Team(tricode=tricode, full_name=full_name))
    session.commit()
    _player(session, "Anthony Greco", espn_id=3024882, team="FLA", pos="LW")
    _player(session, "Anthony-John (AJ) Greer", nhl_id=8478421, team="FLA",
            pos="LW")
    session.commit()
    assert split_candidates(session) == []


# ---------------------------------------------------------------------------
# Tightening the detector, 2026-11-11.
#
# Name similarity alone was calibrated against the NINE nhl-only players the DB
# held on 2026-10-15. The five-season backfill added several hundred retirees
# and the same 0.70 threshold returned 51 pairs, nearly all nonsense. A cut
# tuned on a small pool silently becomes wrong when the pool grows.
# ---------------------------------------------------------------------------

def _stats(session, player, season, source, goalie=False):
    model = GoalieStat if goalie else NhlStat
    session.add(model(player_id=player.player_id, season=season, split="total",
                      source=source, as_of_date=AS_OF, games_played=40))


def test_a_shared_season_is_what_makes_a_pair(seeded):
    """The test that carries the weight: a split is one man's production filed
    under two ids, so the two rows necessarily overlap in time."""
    session = seeded
    keep = _player(session, "Tommy Novak", espn_id=3942061, team="PIT", pos="C",
                   goalie=False)
    drop = _player(session, "Thomas Novak", nhl_id=8478438, team="PIT", pos="C",
                   goalie=False)
    _stats(session, keep, 2026, "espn")
    _stats(session, drop, 2026, "nhl")
    session.commit()

    pairs = split_candidates(session)
    assert len(pairs) == 1
    assert pairs[0].keep.player_id == keep.player_id
    assert pairs[0].drop.player_id == drop.player_id


def test_similar_names_with_no_shared_season_are_not_a_pair(seeded):
    """Jakub Dvorak against Jakub Voracek -- the shape that flooded the loose
    rule. Close names, same position, and two different men who never have a
    season line in common."""
    session = seeded
    keep = _player(session, "Jakub Dvorak", espn_id=5100001, team="EDM",
                   pos="D", goalie=False)
    drop = _player(session, "Jakub Voracek", nhl_id=8474161, team="EDM",
                   pos="D", goalie=False)
    _stats(session, keep, 2027, "espn")     # different seasons entirely
    _stats(session, drop, 2022, "nhl")
    session.commit()
    assert split_candidates(session) == []


def test_a_goalie_is_never_paired_with_a_skater(seeded):
    """Carey Terrance against Carey Price, from the live false positives."""
    session = seeded
    keep = _player(session, "Carey Terrance", espn_id=5100002, team="ANA",
                   pos="C", goalie=False)
    drop = _player(session, "Carey Price", nhl_id=8471679, team="ANA", pos="G",
                   goalie=True)
    _stats(session, keep, 2026, "espn")
    _stats(session, drop, 2026, "nhl", goalie=True)
    session.commit()
    assert split_candidates(session) == []


def test_a_goalie_and_a_skater_sharing_a_position_are_not_a_pair(seeded):
    """The goalie test earns its place only when position cannot do the job:
    two rows with no position recorded, one of them a goalie. Without the
    is_goalie check these would pair on name alone."""
    session = seeded
    keep = _player(session, "Matt Murray", espn_id=3067862, team="SEA",
                   pos=None, goalie=False)
    drop = _player(session, "Matthew Murray", nhl_id=8476899, team="SEA",
                   pos=None, goalie=True)
    _stats(session, keep, 2026, "espn")
    _stats(session, drop, 2026, "nhl", goalie=True)
    session.commit()
    assert split_candidates(session) == []


def test_the_two_sources_may_disagree_about_which_wing_he_plays(seeded):
    """Bolduc is LW on ESPN and RW on the NHL side. Exact position matching
    silently refused a real pair; the group is what is never in doubt."""
    session = seeded
    keep = _player(session, "Zack Bolduc", espn_id=4874734, team="MTL", pos="LW")
    drop = _player(session, "Zachary Bolduc", nhl_id=8482737, team="MTL", pos="RW")
    _stats(session, keep, 2026, "espn")
    _stats(session, drop, 2026, "nhl")
    session.commit()

    pairs = split_candidates(session)
    assert len(pairs) == 1
    assert pairs[0].drop.player_id == drop.player_id


def test_a_different_position_is_not_a_pair(seeded):
    session = seeded
    keep = _player(session, "Michael Hage", espn_id=5100003, team="MTL",
                   pos="C", goalie=False)      # forward
    drop = _player(session, "Michael Stone", nhl_id=8474009, team="MTL",
                   pos="D", goalie=False)      # defence -- a different GROUP
    _stats(session, keep, 2026, "espn")
    _stats(session, drop, 2026, "nhl")
    session.commit()
    assert split_candidates(session) == []


def test_an_nhl_row_with_no_stats_is_left_alone(seeded):
    """A prospect the NHL lists but who has never played cannot be shown to be
    anyone, however close his name reads."""
    session = seeded
    keep = _player(session, "Danny Zhilkin", espn_id=5122414, team="WPG",
                   pos="C", goalie=False)
    drop = _player(session, "Danil Zhilkin", nhl_id=8483526, team="WPG",
                   pos="C", goalie=False)
    _stats(session, keep, 2026, "espn")     # only the espn side has stats
    session.commit()
    assert split_candidates(session) == []
