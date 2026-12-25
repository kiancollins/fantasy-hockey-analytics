"""Human verdicts for players the mapper is RIGHT to refuse (spec §5.2.1).

This is the dequeue half of Blocker 9's manual-review queue. The runner fails a
run loudly when a player is genuinely ambiguous; a verdict here is how a human
settles one specific case so the run can go green — while the NEXT genuinely
different ambiguity still fails loudly, because verdicts are keyed on a specific
(source, source_id), never on a name.

ADD TO THIS FILE when `ingest` reports a player in needs_review AND you have
gone to the raw payload and confirmed which of the three cases it is:

  ("espn", 5434, "distinct")           -> a real, different person; mint their row
  ("espn", 2486992, "ignore")          -> a stale/duplicate id; skip it
  ("espn", 111, "same", "nhl:8480222") -> this id IS that already-known player

`same` targets a player by natural_key (stable across a DB rebuild — never a
player_id). Seeded into the `manual_mappings` table by scripts.init_db; consulted
as Priority 0 in store.mapper.resolve().

Every entry below was verified against the landed 2026-09-03 kona_player_info /
mRoster payloads before being written — see the note on each.
"""

from dataclasses import dataclass

from sqlalchemy import select

from store.db import SessionLocal
from store.models import ManualMapping


@dataclass(frozen=True)
class Verdict:
    source: str
    source_id: int
    verdict: str                       # 'same' | 'distinct' | 'ignore'
    note: str
    target_natural_key: str | None = None  # required iff verdict == 'same'


MANUAL_VERDICTS: list[Verdict] = [
    # Elias Pettersson the DEFENSEMAN (VAN prospect), distinct from VAN's star
    # forward Elias Pettersson (espn 4233566, C). ESPN disambiguates by name
    # ("Elias N. Pettersson") and position; the pair is genuinely two people.
    Verdict("espn", 5238086, "distinct",
            "Elias Pettersson (D, VAN) — different person from the forward (espn 4233566)."),
    # Sebastian Aho the DEFENSEMAN (free agent, proTeamId=0), distinct from the
    # forward Sebastian Aho (espn 3904173). No team on the market row to
    # disambiguate on, so the auto-mapper cannot tell them apart.
    Verdict("espn", 4272688, "distinct",
            "Sebastian Aho (D, UFA) — different person from the forward (espn 3904173)."),
    # The one real Ryan Johansen — currently unsigned (proTeamId=0), so no NHL
    # roster row creates him and the market row has no team to narrow on.
    Verdict("espn", 5434, "distinct",
            "Ryan Johansen (C, UFA) — one real player; mint him rather than guess."),
    # Andrew Agozzino appears under TWO espn ids with identical team/position;
    # 5393 is the canonical record and resolves on its own. 2486992 is the
    # duplicate — skip it so it stops colliding with 5393.
    Verdict("espn", 2486992, "ignore",
            "Duplicate ESPN record for Andrew Agozzino; 5393 is canonical."),
    # The NHL feed calls the VAN defenseman plain "Elias Pettersson" (no middle
    # initial), so his stats row (nhl 8483678) cannot be linked to his ESPN
    # record (espn 5238086, "Elias N. Pettersson") by name, and there is no
    # shared numeric id between ESPN and the NHL API. Genuinely irreducible by
    # the mapper — link his NHL id to the player ESPN already created.
    # Two real goalies named Matt Murray. NHL 8476899 is the one who played 5
    # games for SEA in 2025-26; ESPN 3067862 is on SEA in that same season's
    # payload with the matching 5 GP / 4 GS / 94 SV. The other ESPN Matt Murray
    # (4419662, NSH) has no games in any season and is a different, younger
    # player, correctly minted as his own row.
    #
    # This only became ambiguous when SEASON rolled to 2027: 3067862 is a UFA
    # there (proTeamId 0), so the mapper lost the SEA team match it had been
    # narrowing on. The evidence is in the 2026 payload, not the current one.
    Verdict("nhl", 8476899, "same",
            "Matt Murray the SEA goalie (5 GP 2025-26) — links to his ESPN "
            "record (espn 3067862). NSH's Matt Murray (espn 4419662) is a "
            "different, younger player who has never played.",
            target_natural_key="espn:3067862"),

    Verdict("nhl", 8483678, "same",
            "Elias Pettersson (D) NHL side — links to his ESPN record (espn 5238086).",
            target_natural_key="espn:5238086"),

    # ESPN opened a SECOND record for Charles-Alexis Legault on 2026-10-02:
    # 5136605 "Charles Alexis Legault" (no hyphen) beside 5188462
    # "Charles-Alexis Legault" -- both CAR, D, #62, active. Not an "ignore":
    # ESPN is filing his 2026-27 games under the NEW id (1 GP on 10/02) while
    # 2025-26 (12 GP) stays on the old one, so skipping it would drop his
    # current season. Both are free agents (0.02% / 0.06% owned); where the two
    # entries land on the same row, the later one in the payload wins.
    Verdict("espn", 5136605, "same",
            "Duplicate ESPN record for Charles-Alexis Legault (CAR D #62); "
            "carries his 2026-27 games. Canonical row is espn 5188462.",
            target_natural_key="espn:5188462"),

    # ESPN REPLACED Alexander Nikishin's id between the 2026-10-20 and
    # 2026-10-25 captures: 5188393 is in every payload up to 10/20 and gone
    # from every one after, with 4915850 appearing in its place -- same name,
    # same CAR, same D, same #21. Confirmed against the NHL side (nhl 8482100,
    # born 2001-10-02, #21) and ESPN's own injury note for the new id, which
    # credits him with the 11 G / 33 P / 81 GP for Carolina in 2025-26 that the
    # NHL API reports for 8482100. One man.
    #
    # Unlike Legault above, this is a SUPERSEDED id, not a duplicate: the old
    # record no longer exists, so there is nothing left to collide with. The
    # mapper is right to refuse it on its own -- _candidates_by_name drops any
    # candidate whose espn_id is set and different, on the stated grounds that
    # "ids from one source are unique by construction, so this is never a false
    # exclusion". ESPN just broke that premise. Narrowing to zero, the fuzzy
    # pass finds him and asks for a human, which is exactly the designed
    # behaviour.
    #
    # Consequence worth knowing: players.espn_id for him stays 5188393, the
    # dead id, because `same` deliberately does not _learn_source_id. Anything
    # keyed on espn_id (scripts.faces headshots) will 404 for him until that is
    # reconciled -- see the note in CLAUDE.md.
    Verdict("espn", 4915850, "same",
            "Alexander Nikishin (CAR D #21) — ESPN superseded his id on "
            "2026-10-25; 5188393 is the record we already hold.",
            target_natural_key="espn:5188393"),
]


def seed_manual_mappings() -> int:
    """Upsert every recorded verdict. Idempotent. Returns the count."""
    with SessionLocal() as session:
        for v in MANUAL_VERDICTS:
            row = session.scalars(
                select(ManualMapping).where(
                    ManualMapping.source == v.source,
                    ManualMapping.source_id == v.source_id,
                )
            ).first()
            if row:
                row.verdict = v.verdict
                row.target_natural_key = v.target_natural_key
                row.note = v.note
            else:
                session.add(ManualMapping(
                    source=v.source, source_id=v.source_id, verdict=v.verdict,
                    target_natural_key=v.target_natural_key, note=v.note,
                ))
        session.commit()
    return len(MANUAL_VERDICTS)


if __name__ == "__main__":
    print(f"Seeded {seed_manual_mappings()} manual mappings.")
