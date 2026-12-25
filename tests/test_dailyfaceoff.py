"""Spec §7.2 — PP1 vs PP2 share is where PPP value is won.

Parser runs against a SAVED fixture, never live HTML, so a site redesign
fails this test loudly instead of silently writing empty deployment rows.

Recon (2026-09-02) against a real, live-fetched
https://www.dailyfaceoff.com/teams/edmonton-oilers/line-combinations page
found NO semantic CSS classes at all -- Daily Faceoff is a Tailwind-utility
site, so `_SECTION_HINTS` in ingestion/dailyfaceoff.py matches against each
section's rendered HEADER TEXT ("Forwards", "Defensive Pairings", "1st
Powerplay Unit", "Goalies"), not container class names as the brief's
placeholder assumed. See task-11-report.md for the full recon transcript.
"""

from datetime import date
from pathlib import Path

import pytest

from ingestion import dailyfaceoff as dfo
from store import raw
from store.mapper import SourceRow
from store.models import LineDeployment, Player, Team
from store.identity import player_natural_key
from store.normalize import normalize_name

FIXTURE = Path(__file__).parent / "fixtures" / "dfo_lines_EDM.html"
AS_OF = date(2026, 9, 1)

# Exactly what recon found in the fixture (verified by hand against the
# fixture's visible text, §7.2 EDM 2026 offseason projected lines):
#   Forwards (4 lines x LW/C/RW):
#     L1: Isaac Howard - Connor McDavid - Zach Hyman
#     L2: Vasily Podkolzin - Leon Draisaitl - Matthew Savoie
#     L3: Ryan Nugent-Hopkins - Jason Dickinson - Kasperi Kapanen
#     L4: Mathieu Joseph - Josh Samanski - Trent Frederic
#   Defensive Pairings (3 pairs):
#     D1: Mattias Ekholm - Evan Bouchard
#     D2: Jake Walman - Connor Murphy
#     D3: Ryan Shea - Shakir Mukhamadullin
#   1st Powerplay Unit: Zach Hyman, Ryan Nugent-Hopkins, Leon Draisaitl,
#                        Evan Bouchard, Connor McDavid
#   2nd Powerplay Unit: Vasily Podkolzin, Matthew Savoie, Isaac Howard,
#                        Mattias Ekholm, Jake Walman
#   Goalies (order = depth-chart order on the page): Frederik Andersen,
#            Tristan Jarry
FORWARD_ROSTER = [
    "Isaac Howard", "Connor McDavid", "Zach Hyman",
    "Vasily Podkolzin", "Leon Draisaitl", "Matthew Savoie",
    "Ryan Nugent-Hopkins", "Jason Dickinson", "Kasperi Kapanen",
    "Mathieu Joseph", "Josh Samanski", "Trent Frederic",
]
DEFENSE_ROSTER = [
    "Mattias Ekholm", "Evan Bouchard",
    "Jake Walman", "Connor Murphy",
    "Ryan Shea", "Shakir Mukhamadullin",
]
GOALIE_ROSTER = ["Frederik Andersen", "Tristan Jarry"]


def _seed_edm_roster(session):
    """Seed exactly the players this fixture's rows must resolve against.

    resolve() is called with create_missing=False (a scraped name must never
    mint a new player -- see ingestion/dailyfaceoff.py), so the test DB needs
    real Player rows for the fixture's real names, not just a Team row. The
    brief's Step 3 draft skipped this and every row silently landed in
    `unmapped`, so `written` was always 0 -- a defect caught here.
    """
    session.add(Team(tricode="EDM", full_name="Edmonton Oilers"))
    session.flush()
    for name in FORWARD_ROSTER + DEFENSE_ROSTER + GOALIE_ROSTER:
        normalized = normalize_name(name)
        session.add(Player(
            full_name=name,
            normalized_name=normalized,
            team_tricode="EDM",
            is_goalie=name in GOALIE_ROSTER,
            natural_key=player_natural_key(
                normalized_name=normalized, team_tricode="EDM"),
        ))
    session.commit()


def test_parses_a_plausible_roster():
    skaters = dfo.parse_lines(FIXTURE.read_bytes())
    assert len(skaters) >= 18, "4 forward lines + 3 D pairs is 18 skaters minimum"
    assert all(s.full_name for s in skaters)
    names = {s.full_name for s in skaters}
    assert names == set(FORWARD_ROSTER) | set(DEFENSE_ROSTER) | set(GOALIE_ROSTER)


def test_forward_lines_are_1_to_4():
    skaters = dfo.parse_lines(FIXTURE.read_bytes())
    by_name = {s.full_name: s for s in skaters}
    lines = {s.forward_line for s in skaters if s.forward_line}
    assert lines <= {1, 2, 3, 4}
    assert 1 in lines, "there must be a first line"
    # Specific values read out of the fixture, not just membership.
    assert by_name["Connor McDavid"].forward_line == 1
    assert by_name["Leon Draisaitl"].forward_line == 2
    assert by_name["Trent Frederic"].forward_line == 4


def test_defense_pairs_are_1_to_3():
    skaters = dfo.parse_lines(FIXTURE.read_bytes())
    by_name = {s.full_name: s for s in skaters}
    pairs = {s.defense_pair for s in skaters if s.defense_pair}
    assert pairs <= {1, 2, 3}
    assert by_name["Mattias Ekholm"].defense_pair == 1
    assert by_name["Shakir Mukhamadullin"].defense_pair == 3


def test_power_play_units_are_captured():
    """The whole point of this source (§7.2)."""
    skaters = dfo.parse_lines(FIXTURE.read_bytes())
    by_name = {s.full_name: s for s in skaters}
    pp = [s for s in skaters if s.pp_unit]
    assert len(pp) >= 5, "at least one full PP unit"
    assert {s.pp_unit for s in pp} <= {1, 2}
    # Specific PP1/PP2 membership read out of the fixture.
    assert by_name["Connor McDavid"].pp_unit == 1
    assert by_name["Vasily Podkolzin"].pp_unit == 2
    assert by_name["Jason Dickinson"].pp_unit is None, "PK-only, not on either PP unit"


def test_a_redesign_fails_loudly_rather_than_returning_empty():
    with pytest.raises(dfo.LayoutChangedError):
        dfo.parse_lines(b"<html><body><p>nothing here</p></body></html>")


def test_a_partial_redesign_fails_loudly_too():
    """A single renamed section header is the realistic failure mode, not a
    total wipe -- and a partial parse that LOOKS plausible is worse than an
    empty one, because nothing downstream would flag the missing data as
    snapshot-critical PP/line/goalie assignments quietly go missing.

    Renaming just the "Forwards" header still leaves 15 of 20 skaters
    parseable (defense + goalies + the forwards who also happen to sit on a
    PP unit), with every forward_line silently None -- proven by hand before
    this test existed: dfo.parse_lines on the patched bytes returned 15
    skaters, all with forward_line is None, and raised nothing.
    """
    html = FIXTURE.read_bytes()
    assert html.count(b">Forwards<") == 1, "fixture must contain the header once"
    patched = html.replace(b">Forwards<", b">Forward Lines<")

    with pytest.raises(dfo.LayoutChangedError, match="forward"):
        dfo.parse_lines(patched)


def test_a_pp1_only_redesign_fails_loudly_too():
    """Fix round 2: the round-1 guard checked 'pp' as ONE bucket, so a
    renamed "1st Powerplay Unit" header was masked by the untouched "2nd
    Powerplay Unit" header still populating that bucket -- proven by hand
    before this test existed: patching only the PP1 header left all 20
    skaters parseable, PP2 fully intact, and every PP1 member's pp_unit
    silently None, with no exception raised.

    PP1 vs PP2 is "the whole point of this source" (module docstring,
    spec §7.2) -- losing PP1 silently while PP2 looks fine is the single
    worst failure mode this parser could have, so each PP unit is now
    checked individually, not as a shared bucket.
    """
    html = FIXTURE.read_bytes()
    assert html.count(b">1st Powerplay Unit<") == 1, \
        "fixture must contain the PP1 header once"
    patched = html.replace(b">1st Powerplay Unit<", b">1st PP Group<")

    with pytest.raises(dfo.LayoutChangedError, match="pp unit 1"):
        dfo.parse_lines(patched)


def test_a_missing_goalie_section_does_not_raise():
    """Deliberate tier choice (fix round 2): goalie is SOFT-required. Unlike
    forward lines / D pairs (roster composition) or PP units (team
    strategy), a confirmed starting goalie is a game-day-only call Daily
    Faceoff itself splits into a separate "Starting Goalies" feature (see
    the nav text captured in the fixture) -- so a page where this page's
    goalie block comes back empty is plausible and must not fail the whole
    run by itself. This is the counterpart to the two tests above: the
    guard must be strict about forward/defense/pp1/pp2 without crying wolf
    on every legitimately sparse goalie section.
    """
    html = FIXTURE.read_bytes()
    # The literal text "Goalies" appears TWICE in the fixture: once as the
    # actual section header span (id="goalies"), once inside an unrelated
    # <h4> in the page's SEO prose ("...A weak spot..."). Target only the
    # real header so this test doesn't silently patch the wrong element.
    needle = b'class="text-3xl text-white" id="goalies">Goalies<'
    assert html.count(needle) == 1, "fixture must contain the goalie header once"
    patched = html.replace(needle, needle.replace(b">Goalies<", b">Netminders<"))

    skaters = dfo.parse_lines(patched)  # must not raise
    assert len(skaters) == 18, "the 2 goalies are the only players lost"
    assert all(s.is_starting_goalie is None for s in skaters)


def test_transform_writes_deployment_rows(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        _seed_edm_roster(s)
        payload = raw.land(s, source="dailyfaceoff", endpoint="lines/EDM",
                           params={}, body=FIXTURE.read_bytes(), snapshot=True)
        s.commit()
        needs_review, no_counterpart = [], []
        written = dfo.transform_lines(s, payload, tricode="EDM", as_of=AS_OF,
                                      needs_review=needs_review,
                                      no_counterpart=no_counterpart)
        s.commit()
        assert needs_review == [], "every fixture name is seeded; nothing should need review"
        assert no_counterpart == [], "every fixture name is seeded; nothing should be unmapped"
        assert written == 20, "12 forwards + 6 defense + 2 goalies, deduped by name"
        rows = s.query(LineDeployment).all()
        assert len(rows) == 20
        assert all(r.as_of_date == AS_OF for r in rows)
        assert all(r.team_tricode == "EDM" for r in rows)

        mcdavid = s.query(Player).filter_by(full_name="Connor McDavid").one()
        mcdavid_row = s.query(LineDeployment).filter_by(player_id=mcdavid.player_id).one()
        assert mcdavid_row.forward_line == 1
        assert mcdavid_row.pp_unit == 1

        andersen = s.query(Player).filter_by(full_name="Frederik Andersen").one()
        andersen_row = s.query(LineDeployment).filter_by(player_id=andersen.player_id).one()
        assert andersen_row.is_starting_goalie is True

        jarry = s.query(Player).filter_by(full_name="Tristan Jarry").one()
        jarry_row = s.query(LineDeployment).filter_by(player_id=jarry.player_id).one()
        assert jarry_row.is_starting_goalie is False


def test_transform_is_idempotent(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        _seed_edm_roster(s)
        payload = raw.land(s, source="dailyfaceoff", endpoint="lines/EDM",
                           params={}, body=FIXTURE.read_bytes(), snapshot=True)
        s.commit()
        a = dfo.transform_lines(s, payload, tricode="EDM", as_of=AS_OF,
                                needs_review=[], no_counterpart=[])
        s.commit()
        b = dfo.transform_lines(s, payload, tricode="EDM", as_of=AS_OF,
                                needs_review=[], no_counterpart=[])
        s.commit()
        assert a == b
        assert s.query(LineDeployment).count() == a


def test_slug_for_tricode_matches_the_live_url_we_actually_fetched():
    """Not guessed: this is the exact slug that returned 200 during recon
    (see task-11-report.md Step 1) for
    https://www.dailyfaceoff.com/teams/edmonton-oilers/line-combinations."""
    assert dfo._slug_for_tricode("EDM") == "edmonton-oilers"


def test_ingest_lines_records_a_failed_team_and_still_processes_the_rest(
        Session, tmp_path, monkeypatch):
    """One bad team (wrong slug, dead franchise, HTTP error, a redesigned
    page) must not abort the whole multi-team batch, and must not vanish
    silently either -- Task 12's daily-capture CLI is built directly on top
    of ingest_lines, so a single flaky team can't be allowed to zero out
    every OTHER team's snapshot for the day.

    "BAD" is deliberately fetched FIRST: if a broken implementation aborted
    on the first failure instead of catching-and-continuing, EDM would never
    be processed and `written` would come back 0.
    """
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        _seed_edm_roster(s)

        def flaky_fetch(session, tricode):
            if tricode == "BAD":
                raise RuntimeError("simulated fetch failure")
            return raw.land(session, source="dailyfaceoff",
                            endpoint=f"lines/{tricode}", params={},
                            body=FIXTURE.read_bytes(), snapshot=True)

        monkeypatch.setattr(dfo, "fetch_team_lines", flaky_fetch)

        needs_review, no_counterpart = [], []
        written = dfo.ingest_lines(s, ["BAD", "EDM"], needs_review=needs_review,
                                   no_counterpart=no_counterpart)
        s.commit()

        assert written == 20, "EDM must still be processed after BAD fails"
        assert s.query(LineDeployment).count() == 20
        assert any("BAD" in entry and "simulated fetch failure" in entry
                  for entry in needs_review), (
            "a per-team scrape failure is an operational failure a human "
            "must act on -- it must land in needs_review (and so fail the "
            "run), not be swallowed or filed as a mere 'no counterpart yet'"
        )
        assert no_counterpart == []


def test_active_tricodes_excludes_the_relocated_franchise():
    """Fix round 2: ARI (Arizona Coyotes) is kept in store.seed_teams
    .NHL_TEAMS on purpose, for pre-relocation historical backfill -- but the
    franchise relocated to Utah in 2024, so Daily Faceoff has no current
    line-combinations page for it (verified live during fix round 1:
    arizona-coyotes -> 404, permanently, not a transient error).

    If a caller iterated NHL_TEAMS / _TEAM_SLUGS directly (as Task 12's
    daily-capture CLI naturally would, absent this), ARI's 404 would land in
    `unmapped` on every single invocation forever, permanently failing
    ingestion.runner.ingest_run()'s nonzero-unmapped gate for a reason
    nobody can act on. ACTIVE_TRICODES is the fix: real teams only.
    """
    assert "ARI" not in dfo.ACTIVE_TRICODES
    assert "EDM" in dfo.ACTIVE_TRICODES
    assert len(dfo.ACTIVE_TRICODES) == len(dfo._TEAM_SLUGS) - 1
    assert len(dfo.ACTIVE_TRICODES) == 32, "32 active NHL franchises today"
