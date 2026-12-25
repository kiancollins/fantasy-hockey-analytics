"""Name/team normalization helpers.

The whole cross-source matching strategy hinges on turning messy source strings
into a single canonical form. e.g. ESPN's "Montréal Canadiens" and a scraped
"Montreal Canadiens" must collapse to the same key.
"""

import unicodedata


def normalize_name(name: str) -> str:
    """Lowercase, strip accents/punctuation-spacing for fuzzy-safe matching.

    "Montréal Canadiens" -> "montreal canadiens"
    "  Connor  McDavid " -> "connor mcdavid"
    "Charles-Alexis Legault" -> "charles alexis legault"

    Hyphens fold to spaces (Task 13 fix round 1, Finding 2): ESPN and the NHL
    API disagree on whether a hyphenated given/surname keeps its hyphen or
    gets rendered with a space -- confirmed live 2026-09-02, ESPN's
    "Charles-Alexis Legault" vs the NHL stats report's "Charles Alexis
    Legault" for the same real person. Folding generalizes to every
    hyphenated name in the league rather than requiring a one-off
    store.aliases.NAME_ALIASES entry per player. This DOES mean a
    hyphenated compound name and its space-joined reading collapse to the
    same key (e.g. a genuinely double-barrelled surname), which is the
    same trade-off name_variants() already makes for short-form given
    names -- an occasional false-positive candidate is acceptable because
    store.mapper._narrow still requires team+position (or an outright id
    match) before ever auto-accepting, and a true collision falls through
    to 'ambiguous'/'fuzzy_review' for manual review rather than silently
    merging.
    """
    if not name:
        return ""
    # Decompose accented chars, drop the combining marks (é -> e).
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(c for c in decomposed if not unicodedata.combining(c))
    # Hyphens act as word separators here, same as whitespace.
    stripped = stripped.replace("-", " ")
    # Collapse whitespace and casefold.
    return " ".join(stripped.casefold().split())


def name_variants(name: str) -> list[str]:
    """Every normalized form this name might appear as across sources.

    Sources disagree on short-form given names — ESPN says "Mitch Marner" while
    the NHL API says "Mitchell Marner" (spec Blocker 9). This expands the first
    token both directions so either source's string reaches the same key.

    Returns the normalized original first, then expansions, de-duplicated.
    """
    from store.aliases import GIVEN_NAME_EXPANSIONS, NAME_ALIASES

    base = normalize_name(name)
    if not base:
        return []

    out = [base]

    aliased = NAME_ALIASES.get(base)
    if aliased and aliased not in out:
        out.append(aliased)

    parts = base.split()
    if len(parts) >= 2:
        given, rest = parts[0], " ".join(parts[1:])
        expanded = GIVEN_NAME_EXPANSIONS.get(given)
        if expanded:
            candidate = f"{expanded} {rest}"
            if candidate not in out:
                out.append(candidate)
        for short, long in GIVEN_NAME_EXPANSIONS.items():
            if given == long:
                candidate = f"{short} {rest}"
                if candidate not in out:
                    out.append(candidate)

    return out
