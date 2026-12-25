# Phase 1 — completion notes and follow-ups

**Date:** 2026-09-03
**Status:** Phase 1 implemented; reconciliation gate passing. Four items below should
land **before Phase 2 starts**, per the final whole-branch review.

Phase 1 shipped as 13 tasks. Final state: **158 tests passing offline**, `pytest -m live`
passing 5/5 against real ESPN and NHL data — the §9 reconciliation gate the spec makes
Phase 2 conditional on.

---

## 1. Follow-ups before Phase 2

### 1.1 Hat tricks (statId 28) have no column and no ingestion

Both leagues score hat tricks at **2.0 points** — confirmed in the ingested
`league_settings.scoring_json`. `store/stat_dictionary.canonical_column("28", "skater")`
returns `"hat_tricks"`, but there is **no such column on `NhlStat`**, and no task
ingests it.

Consequence: §7.3's scoring conversion cannot reproduce ESPN's fantasy points for
elite scorers, and the reconciliation gate (goals/assists/shots/GP; wins/SO/saves/GP)
structurally cannot detect the gap.

**Fix:** add `hat_tricks` to `NhlStat` with an ingestion source, or record it in the
plan's known-gaps list alongside MoneyPuck. Either way add a test asserting **every**
`StatDef.column` exists on its model — that assertion would have caught this on day one,
and guards the whole dictionary rather than this one entry.

*(`canonical_column("12", "goalie") -> "win_pct"` is likewise absent, but that one is
deliberate and documented as derivable from W/L/OTL.)*

### 1.2 `nhl_schedule.season` uses a different encoding from every other table

`nhl_schedule.season` stores the NHL's `20252026`. `nhl_stats`, `goalie_stats`,
`espn_rosters` and `league_settings` all store `2026`.

A Phase 2 join from schedule to stats on `season` returns **zero rows, silently** —
and §8's `startsit.py` is exactly that join ("who plays tonight" against projections).

**Fix:** store `2026` and derive the `season_id` where the API needs it, as
`ingestion/nhl.fetch_report` already does. Add a test pinning the encoding.

Related, worth deciding at the same time: **`espn_market` has no `season` column at
all**, unlike every other capture-aware spoke.

### 1.3 There is no replay path

§4.1's central claim is that transforms are replayable — "discovering a mapping error
months later costs a re-run, not a lost season." In practice `store.raw.latest()` has
**zero production consumers** (only `land()`'s own dedup check and two tests), and
nothing in `scripts/` can re-run transforms from landed payloads.

The plan listed "Transforms replay from landed payloads without refetching" as an exit
criterion but never assigned it to a task. It is asserted, not implemented.

**Fix:** `python -m scripts.ingest --replay` — resolve the newest landed payload per
endpoint, re-run transforms only. Small, and it converts a checkbox claim into a
verified one.

Related: `scripts/init_db.py` does `create_all` only, with no migrations. A database
built before Task 13 raises `OperationalError` on the new `needs_review_count` column,
and nothing documents "delete the DB and rebuild." Either note it in the README or add
a schema-version check.

### 1.4 The manual-review queue cannot be dequeued

`python -m scripts.ingest --all` currently exits non-zero. Five player names remain
unresolvable, each verified against the raw landed payloads:

| Name | Why it cannot be resolved automatically |
|---|---|
| Andrew Agozzino | Two ESPN ids (`5393`, `2486992`), **identical** team (UTA) and position (LW) |
| Sebastian Aho | `proTeamId=0` — ESPN's free-agent sentinel, so there is no team to disambiguate on |
| Ryan Johansen | Same — `proTeamId=0` |
| Elias N. Pettersson | VAN, D — genuinely a different person from Vancouver's Elias Pettersson |
| Elias Pettersson (NHL side) | Distinct `nhl_id`, same team and position |

These are correctly irreducible **by the mapper**. But "irreducible by the mapper" is
the definition of *needs a human* — and §5.2.1 asks for both "a nonzero count is a loud
failure" and "a manual-review queue". Only the first half was built. A queue you cannot
dequeue from is a report, and the run stays red forever.

**Fix (recommended shape):** a `manual_mappings` table keyed on `(source, source_id)`,
consulted as **Priority 0** in `store.mapper.resolve()` — before `_by_source_id` —
returning `MapResult(player_id, "manual")`. Three verdicts cover all five cases:

- `-> player_id` — "same person" (both Agozzino ids; each free agent to their real player)
- `-> DISTINCT` — "mint a second `Player` deliberately" (the second Elias Pettersson)
- `-> IGNORE` — "this ESPN id is stale, skip it"

Once a human records a verdict the run goes green, and the next genuinely-ambiguous
name still turns it red — which is the property actually wanted.

**Explicitly not an allowlist of known-irreducible names.** That silences the symptom
and would silence the next real ambiguity along with it.

### 1.5 A stated invariant with no implementation

The plan's Global Constraints say "when the mapper learns a player's `nhl_id`, it
MERGES the espn-keyed row into the nhl-keyed row." **No merge function exists**, and
none was assigned to a task. Benign today — the mapper reaches the same row by name
before a second is created — but it is an invariant with no implementation and no test.

---

## 2. Smaller items, safe to ship, worth doing

- **The fetch→land→transform→upsert shape has drifted.** `ingestion/nhl.py` has a real
  `_upsert()` helper; five other sites hand-roll the same six-line
  `existing or Model(**keys)` pattern. Lift `_upsert` into `store/`.
- **Double-parse:** `nhl.fetch_schedule_week` and `espn.fetch_league_view` call
  `fetch_json` and discard the parsed half, forcing a re-parse in the transform. Only
  `dailyfaceoff` uses `fetch_bytes`. The shape has now been copied four times.
- **Permanently-empty columns:** `espn_rosters.acquisition_type` and
  `players.eligible_slots` are never written although both are present in the same
  landed payload — Phase 2's lineup and streaming surfaces will want them.
  `espn_rosters.is_free_agent` is hardcoded `False` and free agents are never inserted,
  so the column comment describes a state the code cannot produce.
- **Index gaps:** `espn_rosters` has no `(league_id, as_of_date)` index although
  `espn_market` does, and "latest roster snapshot for a league" is the query Phase 2
  runs most. `line_deployments` has no index on `as_of_date` or `team_tricode`, so
  "who is on PP1 tonight for EDM" is a full scan.
- **`nhl_schedule` tricodes have no FK** to `teams.tricode`, unlike `players` and
  `line_deployments`. If that is deliberate — NHL Global Series games emit non-NHL
  abbrevs — the comment should say so.
- **`pyproject.toml`'s `addopts = "-q -m 'not live'"`** means any developer passing
  their own `-m` silently loses the live exclusion.

---

## 3. Snapshot volume — decide before the season

`data/snapshots/` is deliberately committed because ownership %, line combinations and
starting goalies cannot be re-fetched retroactively (§4.2). Current cost is about
**1.9 MB/day** (1.1 MB Daily Faceoff, 884 KB ESPN) — roughly **360 MB over a 190-day
season**, and gzipped blobs get no delta compression from git.

The dominant cost is 32 full HTML pages/day at ~230 KB each, of which the line data is
a tiny fraction. Two options that lose nothing irrecoverable:

1. Commit a normalized JSON extract of the parsed records as the durable snapshot, and
   keep verbatim HTML only for a rolling recent window.
2. The §4.2 estimate was ~25 KB/day gzipped. Reality is ~75× that. Worth revisiting the
   estimate's assumptions rather than the storage decision.

Not blocking. Decide before the season, not in March.

---

## 4. What the execution taught us about the plan

Eight defects in the implementation plan surfaced during execution. They fall into two
kinds, and the second is the dangerous one.

**Wrong assumptions about source data** — a stat-dictionary entry that contradicted its
own test; a per-game `gameDate` field that does not exist; `keeperCountFuture` under the
wrong parent; `mSettings` having no `teams` key; the NHL API returning multiple rows per
traded player; season totals silently including playoffs. **Every one was caught by a
recon step that captured a real payload before the parser was written.** That structure
paid for itself repeatedly and should be standard for any new source.

**Tests that could not fail** — six of them: a vacuous `unmapped == []` where every
player resolved anyway; a tautological team-count test that recomputed the
implementation's own expression; a missing assertion on the one field its task existed
for; a draft test that could never have passed; a disambiguation test whose fixture let
*team* do the narrowing so position was never exercised; and a scoring-vector test that
compared a constant against a hand-copy of itself.

These look like coverage and survive casual review. Every instance was caught by a
reviewer going to the actual data — parsing the fixture, patching it and re-parsing,
tracing the narrowing order — rather than by reading the test. **The lesson for Phase 2:
when a plan specifies tests, those tests need the same "verify against reality"
treatment as the parsers.**

Two bugs were also found by reviewers reproducing them rather than arguing them: the
Daily Faceoff completeness guard that only fired on a totally empty parse (proved by
renaming one section header in a fixture copy), and the `ingest_run` failure path that
masks the real exception when a flush poisons the session (proved by raising a real
`IntegrityError`).
