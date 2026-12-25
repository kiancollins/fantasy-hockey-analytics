"""Daily Faceoff line combinations -- SNAPSHOT-CRITICAL (§4.2).

Line deployment and confirmed starting goalies cannot be retrieved
retroactively. If we did not capture it, it is gone -- so payloads land under
data/snapshots/ and are committed to git.

This is a scrape. The parser runs against saved payloads, so a site redesign
surfaces as a failing test on a fixture rather than as silently empty rows.

RECON NOTE (2026-09-02): a live fetch of
https://www.dailyfaceoff.com/teams/edmonton-oilers/line-combinations found a
Tailwind-utility-class site with NO semantic CSS classes anywhere ('forward',
'pp', 'line' etc. do not appear as class substrings at all). The only stable,
content-bearing signal in the DOM is each section's rendered HEADER TEXT
("Forwards", "Defensive Pairings", "1st Powerplay Unit", "Goalies") together
with a player-name span identifiable by carrying BOTH the 'font-bold' and
'uppercase' utility classes (verified against the fixture: exactly 42 such
spans, matching 12 forwards + 6 defense + 5 PP1 + 5 PP2 + 4 PK1 + 4 PK2 +
2 goalies + 4 injuries). So `_SECTION_HINTS` here matches against header
TEXT, not container CSS classes -- see task-11-report.md for the full recon
transcript this was derived from.
"""

import re
import unicodedata
from dataclasses import dataclass

from bs4 import BeautifulSoup
from ingestion.http import fetch_bytes
from ingestion.runner import record_unmapped
from store import raw
from store.identity import hockey_day
from store.mapper import SourceRow, resolve
from store.models import LineDeployment
from store.upsert import upsert
from store.seed_teams import NHL_TEAMS

LINES_URL = "https://www.dailyfaceoff.com/teams/{slug}/line-combinations"

# (substring, kind) pairs matched case-insensitively against a SECTION
# HEADER's rendered text (e.g. "Forwards", "1st Powerplay Unit"). Deliberately
# excludes "penalty kill" and "injuries" headers -- neither maps to a
# ParsedSkater field, so their name spans are read but never assigned.
_SECTION_HINTS = [
    ("forwards", "forward"),
    ("defensive pairings", "defense"),
    ("powerplay unit", "pp"),
    ("goalies", "goalie"),
]

_ORDINAL_RE = re.compile(r"(\d+)(?:st|nd|rd|th)", re.IGNORECASE)

# --- Guard tiers -----------------------------------------------------------
#
# Checking "pp" as ONE bucket -- requiring only that _some_ player carry a
# pp_unit value -- is too coarse: "1st Powerplay Unit" and "2nd Powerplay
# Unit" are two INDEPENDENTLY RENAMABLE headers feeding the same bucket, so
# renaming just one (confirmed by patching ">1st Powerplay Unit<" to
# ">1st PP Group<" in the fixture) left the "pp" bucket non-empty via the
# untouched PP2 header -- all 5 PP1 assignments went silently None with no
# exception, on the exact field this module exists for.
#
# The fix is to require each independently-renamable unit individually
# rather than the kind as a whole: pp_unit == 1 and pp_unit == 2 must EACH
# be seen among parsed players. Forward lines and D pairs don't have this
# problem -- "Forwards" and "Defensive Pairings" are each a SINGLE header;
# the 4 lines / 3 pairs under them are distinguished by row position within
# one section, not by separately-named headers that could be edited
# independently of each other. So kind-level "at least one player" is
# already the correct granularity for those two.
#
# That still leaves a real design choice: how many of these should raise at
# all, given a legitimately early-season/preseason page could plausibly have
# some sections not yet populated? Decided by tier, not uniformly:
#
#   HARD required (raise if entirely missing) -- forward, defense, pp-unit-1,
#   pp-unit-2. Reasoning: forward lines and D pairs ARE what a
#   "line-combinations" page is; a real page cannot omit them. PP1 vs PP2 is
#   explicitly "the whole point of this source" (module docstring, spec
#   §7.2), and even in the LEAST-committed state Daily Faceoff exposes --
#   the captured fixture is a "2026 Offseason (Projected)" page, months
#   before puck-drop -- both PP1 and PP2 are already fully populated. If
#   they're set that early, they will be set whenever this scraper actually
#   runs (Task 12's daily, in-season capture). And if a genuinely-blank
#   preseason page IS ever the input: raising loudly is still the right
#   call, not a false alarm to suppress -- a lost PP1 snapshot can never be
#   recovered later (spec §4.2), so a loud failure a human can look at and
#   dismiss for the day is strictly better than software silently deciding
#   "not ready yet" and writing an incomplete row nobody notices.
#
#   SOFT (tracked normally, never raises on its own if entirely absent) --
#   goalie. Unlike roster composition (forwards/defense) or team strategy
#   (PP units), which goalie starts on a given night is a genuinely
#   game-day-only call that is often left unconfirmed until shortly before
#   puck-drop -- Daily Faceoff itself exposes a SEPARATE "Starting Goalies"
#   feature elsewhere on the site (see the nav text captured in the
#   fixture: "Player News | Starting Goalies | Line Combos | Tools"),
#   implying the goalie block on THIS page is best-effort, not the
#   guaranteed content forward lines and PP units are. A day where it comes
#   back empty should not fail the whole run by itself.
_HARD_REQUIRED_KINDS = {"forward", "defense"}
_REQUIRED_PP_UNITS = {1, 2}

# Field each hard-required kind lands in on a ParsedSkater record dict.
_KIND_FIELD = {"forward": "forward_line", "defense": "defense_pair"}


class LayoutChangedError(RuntimeError):
    """Raised when the page no longer matches the structure we parse.

    Loud by design: an empty parse looks exactly like a team with no lines.
    """


@dataclass(frozen=True)
class ParsedSkater:
    full_name: str
    forward_line: int | None = None
    defense_pair: int | None = None
    pp_unit: int | None = None
    is_starting_goalie: bool | None = None


def _classify_section(header_text: str) -> tuple[str | None, int | None]:
    """Return (kind, pp_unit_ordinal). ordinal is only meaningful for 'pp'."""
    lowered = header_text.strip().lower()
    for hint, kind in _SECTION_HINTS:
        if hint in lowered:
            if kind == "pp":
                match = _ORDINAL_RE.search(lowered)
                return kind, (int(match.group(1)) if match else None)
            return kind, None
    return None, None


def _is_header_span(tag) -> bool:
    classes = set(tag.get("class") or [])
    return tag.name == "span" and {"text-3xl", "text-white"} <= classes


def _is_name_span(tag) -> bool:
    classes = set(tag.get("class") or [])
    return tag.name == "span" and {"font-bold", "uppercase"} <= classes


def parse_lines(html: bytes) -> list[ParsedSkater]:
    """Extract per-player deployment from one team's line-combinations page."""
    soup = BeautifulSoup(html, "html.parser")

    found: dict[str, dict] = {}
    for header_span in soup.find_all(_is_header_span):
        kind, pp_unit = _classify_section(header_span.get_text(strip=True))
        if kind is None:
            continue

        header_div = header_span.find_parent("div")
        section = header_div.find_parent("div") if header_div is not None else None
        if section is None:
            continue

        row_index = 0
        goalie_index = 0
        # Direct children only: each section's own header + row divs, never a
        # sibling section's rows (every section gets its own container div).
        for row in section.find_all("div", recursive=False):
            if row is header_div:
                continue
            name_spans = [s for s in row.find_all(_is_name_span)]
            if not name_spans:
                continue
            row_index += 1
            for span in name_spans:
                name = span.get_text(strip=True)
                if not name:
                    continue
                record = found.setdefault(name, {"full_name": name})
                if kind == "forward":
                    record.setdefault("forward_line", row_index)
                elif kind == "defense":
                    record.setdefault("defense_pair", row_index)
                elif kind == "pp":
                    record.setdefault("pp_unit", pp_unit)
                elif kind == "goalie":
                    record.setdefault("is_starting_goalie", goalie_index == 0)
                    goalie_index += 1

    missing = [
        kind for kind in sorted(_HARD_REQUIRED_KINDS)
        if not any(r.get(_KIND_FIELD[kind]) is not None for r in found.values())
    ]
    pp_units_seen = {r["pp_unit"] for r in found.values() if r.get("pp_unit") is not None}
    missing.extend(
        f"pp unit {unit}" for unit in sorted(_REQUIRED_PP_UNITS - pp_units_seen)
    )

    if not found or missing:
        if not found:
            detail = "no players were found at all"
        else:
            detail = f"no players carried a value for: {', '.join(missing)}"
        raise LayoutChangedError(
            f"Daily Faceoff parse is incomplete -- {detail}. The page layout "
            "has probably changed (e.g. a section header was renamed). "
            "Re-run the Task 11 Step 2 recon and update _SECTION_HINTS."
        )

    return [ParsedSkater(**record) for record in found.values()]


def _slugify(name: str) -> str:
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "-", stripped.lower()).strip("-")


# Derived from the same full_name Daily Faceoff itself renders in its page
# title ("Edmonton Oilers Line Combinations" -> "edmonton-oilers"). Fix
# round 1 (2026-09-02) HEAD-verified all 33 of these against live URLs: 32 of
# 33 return 200 (NHL_TEAMS is the league's 32 active clubs plus ARI, kept only
# for backfill -- see ACTIVE_TRICODES below), INCLUDING utah-mammoth (unlike
# ESPN, which still lags on the rebrand and returns "Utah Hockey Club" --
# store/seed_teams.py's own ESPN_NAME_OVERRIDES note -- Daily Faceoff had
# already updated its slug). The one non-200 is arizona-coyotes -> 404, which
# is NOT a slug bug: the Coyotes relocated to Utah in 2024 and
# store/seed_teams.py keeps ARI only "for pre-relocation backfill", so Daily
# Faceoff correctly has no current line-combinations page for a team that no
# longer plays games. Full per-team results are in task-11-report.md. A
# wrong/dead slug for any tricode is handled by ingest_lines() below, which
# isolates one team's failure rather than aborting the whole batch.
_TEAM_SLUGS = {tricode: _slugify(full_name) for tricode, full_name in NHL_TEAMS}

# ARI is retained in store.seed_teams.NHL_TEAMS deliberately, for
# pre-relocation historical backfill (see that module's own comment) -- but
# the Coyotes no longer play games, so Daily Faceoff has no current
# line-combinations page for them (verified above: arizona-coyotes -> 404,
# permanently, not a transient error). Per-team isolation in ingest_lines()
# stops one bad team from taking down the OTHERS' rows, but it does nothing
# about the RUN's pass/fail status: a per-team failure is recorded into
# `needs_review` (see ingest_lines() below), and ingestion.runner.ingest_run()
# fails the whole run on any nonzero `needs_review`, so if ARI ever ended up
# in a caller's tricode list, its 404 would land there on every single
# invocation forever -- a permanently red, non-actionable status that trains
# whoever runs this to stop looking at it, which defeats the entire point of
# a visible failure gate. So ACTIVE_TRICODES -- not _TEAM_SLUGS / NHL_TEAMS
# directly -- is what callers (Task 12's daily-capture CLI included) should
# iterate for "every team we might plausibly need to scrape today".
_LEGACY_TRICODES = {"ARI"}

ACTIVE_TRICODES = tuple(
    tricode for tricode in _TEAM_SLUGS if tricode not in _LEGACY_TRICODES
)


def _slug_for_tricode(tricode: str) -> str:
    slug = _TEAM_SLUGS.get(tricode)
    if slug is None:
        raise ValueError(f"No Daily Faceoff slug known for tricode {tricode!r}")
    return slug


def fetch_team_lines(session, tricode: str):
    """Fetch and land one team's lines page as a committed snapshot."""
    slug = _slug_for_tricode(tricode)
    return raw.land_or_replay(
        session, source="dailyfaceoff", endpoint=f"lines/{tricode}",
        params={"team": tricode}, snapshot=True,
        fetch=lambda: fetch_bytes(LINES_URL.format(slug=slug)))


def transform_lines(session, payload, *, tricode: str, as_of,
                    needs_review: list, no_counterpart: list) -> int:
    """Parsed deployment -> line_deployments rows. One snapshot per day."""
    written = 0

    for skater in parse_lines(raw.read_payload(payload)):
        row = SourceRow(source="dailyfaceoff", source_id=None,
                        full_name=skater.full_name, team_tricode=tricode,
                        position=None,
                        is_goalie=skater.is_starting_goalie is not None)
        result = resolve(session, row, create_missing=False)
        if result.player_id is None:
            record_unmapped(needs_review, no_counterpart, result, row)
            continue

        upsert(session, LineDeployment, {
            "player_id": result.player_id, "as_of_date": as_of}, {
            "team_tricode": tricode,
            "forward_line": skater.forward_line,
            "defense_pair": skater.defense_pair,
            "pp_unit": skater.pp_unit,
            "is_starting_goalie": skater.is_starting_goalie,
        })
        written += 1

    return written


def ingest_lines(session, tricodes, *, needs_review: list,
                 no_counterpart: list) -> int:
    """Fetch + transform every team in `tricodes`. Returns total rows written.

    Callers wanting "every team we might plausibly need today" should pass
    ACTIVE_TRICODES, not NHL_TEAMS/_TEAM_SLUGS directly -- see the
    ACTIVE_TRICODES comment for why (a relocated franchise's permanent 404
    would otherwise fail this run's needs_review gate every single day).

    One team's failure -- a wrong/dead slug, an HTTP error, or that team's
    own page tripping LayoutChangedError -- must not take the rest of the
    batch down with it, and it must not be silently swallowed either. Each
    failed team is recorded into `needs_review` (a human must fix the slug
    or investigate the site -- this is an operational failure, not "no NHL
    counterpart exists yet") so it stays visible: ingestion.runner
    .ingest_run() already fails the whole run on a nonzero needs_review
    count (spec Blocker 9), so a per-team scrape failure surfaces exactly
    the way a per-player mapping failure does, while every OTHER team's
    data still lands and commits instead of being lost with it.
    """
    as_of = hockey_day()
    total = 0
    for tricode in tricodes:
        try:
            payload = fetch_team_lines(session, tricode)
            total += transform_lines(session, payload, tricode=tricode, as_of=as_of,
                                     needs_review=needs_review,
                                     no_counterpart=no_counterpart)
        except Exception as exc:
            needs_review.append(
                f"{tricode}: Daily Faceoff ingest failed -- "
                f"{type(exc).__name__}: {exc}"
            )
    return total
