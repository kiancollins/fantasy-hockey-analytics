# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A decision-support tool for two private ESPN fantasy hockey leagues. It ingests
ESPN, the NHL API and Daily Faceoff into SQLite, converts stats to fantasy
points under each league's own scoring, and surfaces draft / waiver / trade /
start-sit decisions. The product is the **delta between our valuation and the
league's**, not raw projections.

## Commands

Always use the venv explicitly — there is no activation step in this workflow.

```bash
.venv/Scripts/python.exe -m pytest                        # offline suite (live tests auto-skip)
.venv/Scripts/python.exe -m pytest tests/test_scoring.py  # one file
.venv/Scripts/python.exe -m pytest -k tier                # one test by name
.venv/Scripts/python.exe -m pytest -m live                # the §9 reconciliation gate (hits real APIs)

.venv/Scripts/python.exe -m scripts.init_db               # create tables + seed teams/manual mappings
.venv/Scripts/python.exe -m scripts.ingest --all          # daily capture: espn, nhl, dailyfaceoff, edge (in that order)
.venv/Scripts/python.exe -m scripts.ingest --sources espn --season 2026   # subset / backfill
.venv/Scripts/python.exe -m scripts.ingest --all --replay  # re-derive from landed payloads, no fetching
.venv/Scripts/python.exe -m scripts.merge_players          # report players split across two rows

.venv/Scripts/python.exe -m scripts.dashboard            # every league -> build/dashboard-<key>.json (your team found from SWID)
.venv/Scripts/python.exe -m scripts.faces                # after dashboard: ESPN headshots -> build/faces.json
.venv/Scripts/python.exe -m scripts.draft_board --season 2027 --compact --out build/board.json
```

Deps: `pip install -r requirements.txt`. Windows needs `tzdata` for `zoneinfo`.
`.env` holds personal `ESPN_S2` / `SWID` cookies (gitignored, expire every few
weeks). `scripts.dashboard` finds *your* team in each league by matching `SWID`
against the team owners in the landed `mTeam` payload, so no per-league team id
is configured (`--team` overrides it for a single `--league`).

There is no linter or formatter configured.

## Schema changes: prefer adding in place over rebuilding

`init_db` is `create_all` only — no migrations. It creates *new tables* on an
existing DB safely. A new *column* on an existing table does not appear, and the
tempting fix — delete the DB and rebuild — throws away every earlier day's
capture rows (ownership, standings, lines), which cannot be re-fetched and have
no `--replay` path back in yet. So on a DB with history: `ALTER TABLE … ADD
COLUMN`, then re-run the relevant transform over the payloads already landed
(`store.raw.latest(…, params={"season": …})` + the `transform_*` function) to
fill it. Say so in the commit message so the other copy of the DB gets the same.

A from-scratch rebuild is for an empty or disposable DB, and it takes **two**
ingests:

```bash
rm fantasy_hockey.db
.venv/Scripts/python.exe -m scripts.init_db
.venv/Scripts/python.exe -m scripts.ingest --all                          # live season
.venv/Scripts/python.exe -m scripts.ingest --sources espn,nhl --season 2026   # the season with stats
```

`SEASON` is the season being *played*; before opening night it contains no
games at all, so `--all` alone leaves `nhl_stats` empty and every dashboard
average blank. `scripts.dashboard` warns on stderr when stats or line
deployments are missing — heed that warning rather than assuming an empty page
is a deliberate empty state.

## Two season constants, deliberately separate

`league_settings.py` defines both, and conflating them is a trap:

- `SEASON` — the season being played. Which ESPN league-year to capture
  rosters, ownership, ADP and settings from.
- `LAST_COMPLETE_SEASON` — the most recent season with a real stat record.
  Advances when a season *finishes*, not when `SEASON` does.

Anything needing real numbers pins `LAST_COMPLETE_SEASON`: the reconciliation
gate above all. Pointed at an unplayed season the gate compares empty to empty
and passes while proving nothing, which is why `tests/test_reconciliation.py`
asserts the pinned players have real production before trusting any agreement.

## Architecture

**ELT, hub-and-spoke.** `ingestion/` fetches → `store.raw.land()` writes bytes
to disk and indexes them → transforms read the landed payload and upsert into
spokes. `ingest --replay` re-runs every transform over the newest landed
payloads and fetches nothing: the switch is `store.raw.land_or_replay()`, one
indirection at the single boundary each source crosses, so a source replays
through exactly the code path it ingests through. A replay pins the clock to
the capture's own day (`store.identity.pinned_day`) — every spoke stamps
`as_of_date = hockey_day()`, so replaying Tuesday's payload on Thursday would
otherwise write a Thursday row holding Tuesday's ownership, inventing a capture
in the tables that exist to record what was true on a day. A replay is
idempotent: on 2026-10-15 it re-derived 12,957 rows and the only table whose
count moved was `ingest_runs`.

- `store/models.py` — `players` is the hub, minting our internal `player_id`
  and carrying the source crosswalk (`espn_id`, `nhl_id`). Every spoke joins on
  it. Stat tables are keyed `(player, season, split, source, as_of_date)`.
- `store/raw.py` — `data/snapshots/` is **committed to git in the private
  capture repo** (this public repo is code only — the payloads carry league
  members' names and account ids); `data/raw/` is gitignored. The split is by recoverability: ownership %, ADP, line
  deployments and standings cannot be re-fetched retroactively, bulk season
  files can.
- `store/mapper.py` — ESPN and the NHL share no numeric id, so linking is
  name + team + position, plus `store/aliases.py` and the `manual_mappings`
  dequeue. Priority 0 is a human verdict. `_learn_team` follows a player to a
  new club on every match: `team_tricode` used to be written once by `_create`
  and never again, so a traded player kept his old team forever — 30 of them in
  one league on 2026-10-27, Hellebuyck still on WPG a week after ESPN moved him
  to NJD. The page reads a player's games as `schedule[nhl_team]`, so a stale
  club puts another team's fixtures in his schedule panel and counts the wrong
  nights in the matchup. It only ever SETS from a row that states a club: an
  unsigned player's market row carries proTeamId 0 → None, and "ESPN did not
  say" must not erase what we know.
  **ESPN can also change a player's id.** It replaced Alexander Nikishin's
  between the 10/20 and 10/25 captures (5188393 → 4915850, old id gone from
  every later payload). `_candidates_by_name` drops a candidate whose same-source
  id is set and different — on the stated grounds that source ids are unique by
  construction — so a superseded id narrows to zero and fails the run. That
  refusal is correct, not a bug: two ids on one name is as consistent with two
  people as with one. A `same` verdict settles it. Note the player then keeps
  the DEAD id in `espn_id`, because `same` deliberately does not
  `_learn_source_id`, so anything keyed on `espn_id` (`scripts.faces`) 404s for
  him.
- `store/stat_dictionary.py` — the single source of truth for
  statId → column. Every entry is tagged with how it was established.
- `engine/` — Phase 2. `scoring.py` converts stats to fantasy points under a
  league's own vector. `roster.py` builds the player *card* every surface
  shares (`_context` + `_card`): team page, free-agent market, matchup — so a
  player reads identically everywhere. `matchup.py` builds the week night by
  night (lineup fill from the league's slot counts, bench losses, injury
  returns, free-agent pickups); `games.py` a player's recent games for the
  schedule panel; `league.py` and `draft.py` the rest.
- Per-game stat lines come from ESPN, not the NHL: `ingestion/espn.py`
  `ingest_game_lines` (kona_playercard, `statSplitTypeId 5`) is the only source
  with every scored stat per game -- the NHL game log lacks hits/blocks, the
  boxscore lacks PPP/SHP. Stored in `nhl_stats`/`goalie_stats` as split
  `"game"`. Reconciled 608/608 against ESPN's own per-game points.
- `ingestion/espn_injuries.py` — ESPN's public NHL injury report (type,
  expected return, note), snapshot per day. A different host from the fantasy
  API: it 403s the Chrome User-Agent `ingestion/http.py` sends, so it overrides
  the header for that request only.
- `ingestion/nhl_edge.py` — NHL Edge tracking, keyed by `nhl_id` (no name
  matching), into `edge_stats` (long format: one row per metric, with the
  NHL's own percentile and league average). Two endpoints per position
  (`ENDPOINTS`): skaters `detail` + `zone-time` (zone starts), goalies `detail`
  + `5v5-detail`. The finished season is fetched once per endpoint (so adding
  an endpoint backfills it); the one being played daily. The card shows a
  subset (`engine/edge.py` `SKATER`/`GOALIE`); everything parsed is stored. Landed in `data/raw`,
  not snapshots. A player with no Edge data is a 404 → no rows. Runs last in
  `ingest --all` because it asks about whoever is in the newest ESPN capture.
  `engine/edge.py` decides how to rank: rate and top-out metrics keep the NHL's
  percentile, but Edge's season TOTALS (bursts, distance, shots) are shown per
  game and ranked by our own percentile — the NHL's rank of a total rewards
  games played, not skill.
- `scripts/dashboard.py` writes `build/dashboard-<league>.json`, one per league.
  Every card carries BOTH seasons' stat fields under `by_season` (keys
  `LAST_COMPLETE_SEASON` and `SEASON`; the field list is `SEASON_FIELDS`) for
  the page's season toggle; projections (`proj_game`, the matchup) always use
  `LAST_COMPLETE_SEASON`. The games floor for cutoffs/ranks scales with a
  young season (`edge.floor_for`: half the most games played, max 20).
  The page opens on last season until this one's leaders reach 20 GP.
  `scripts/draft_board.py` writes the draft board. Both feed published Artifact
  pages whose HTML source also lives in `build/` — **gitignored**, so
  `build/dashboard.html` is the only local copy of the page.
  `scripts/faces.py` bundles ESPN headshots into `build/faces.json` for
  the page: the artifact sandbox blocks ESPN's image host, so faces ship as
  data URIs beside the data. Originals cache in `data/raw/headshots/`, and a
  404 (no headshot: rookies, prospects) is remembered for a week. `.claude/launch.json`
  (untracked) serves `build/` on :8765 for the browser preview.

### Capture-aware means snapshot-per-day

`espn_rosters`, `espn_market`, `fantasy_teams`, `fantasy_matchups`,
`line_deployments` and the stat tables all carry `as_of_date` in their key.
This is the point, not an implementation detail: ESPN serves only *today's*
standings and ownership, so "where was this team last week" is answerable only
from our own captures. Overwriting in place destroys the thing the project
exists to preserve. `draft_picks` is the exception — a completed draft is
immutable — and so are split `"game"` stat rows, whose `as_of_date` is the
GAME's date (a finished game never changes, so a re-capture upserts the same
row; a game in progress at capture time is overwritten by the next day's).

**A COMPLETED season's totals are immutable too** (`ingestion.nhl.season_as_of`):
they carry `date(season, 4, 30)`, not the day we fetched them. Stamping them
with the clock meant a second `ingest --sources nhl --season 2026` wrote a
whole second set of rows — 2026 ended up holding both 2026-09-23 and
2026-11-11, 906 dead rows under the live 940 — and invented a capture history
for a season that ended in April. The season BEING PLAYED keeps the clock,
because "what did his line look like last Tuesday" is exactly what the capture
history is for. `ingest_market` shares one `as_of` across three transforms and
only `transform_espn_stats` takes the season date; ownership and the
free-agent pool are genuinely capture-aware.

Snapshot-per-day also means **a second capture on the same day must reconcile,
not just upsert**. `transform_rosters` writes only the players ESPN *sends*, so
before `_release_dropped` a player dropped between two same-day captures kept
the roster row the first one wrote — he stayed on the fantasy team all day
(2026-10-06: Ekman-Larsson dropped for Spurgeon in redraft, both payloads
correct on disk, the dashboard showing both). The reconcile is scoped to the
fantasy teams the payload actually contains, because ESPN omits teams that have
not drafted and an omitted team must keep its roster. It flips the row to
unrostered rather than deleting it: the capture is the product. Any future
transform that upserts a *set* ESPN can shrink needs the same treatment —
upsert alone cannot express a removal.

### The run either passes loudly or fails loudly

`ingestion/runner.py` splits unmapped players two ways:

- `needs_review` — genuinely ambiguous. **Fails the run.** Resolve by adding a
  verdict to `store/manual_mappings.py` after checking the raw payload.
- `no_counterpart` — no candidate exists at all. Recorded and printed, does not
  fail: only Daily Faceoff can produce it, and it is unachievably zero until
  other sources catch up. A permanently-red check trains people to ignore red.

### Session semantics

`store.db.SessionLocal` is `autoflush=False`, and `tests/conftest.py` mirrors
that exactly. A transform that adds a row and relies on a later existence check
to find it must `session.flush()` — this bit `transform_espn_stats`, whose keys
carry no `league_id` while `_run_espn` loops both leagues before committing,
and `transform_market` on 2026-10-04: a `same` verdict folds two ESPN records
onto one player, so ANY transform keyed by player can see him twice in one
payload. The test that catches a missing flush is two passes over one payload
before committing.

The DB is one SQLite file and `ingest` holds a write lock for minutes: a
`scripts.dashboard` run or ad-hoc query during an ingest fails with
`database is locked`. Wait for the ingest rather than retrying.

## Conventions that have bitten this project

**Capture a real payload before writing a parser.** Never trust a field name
from a doc, from memory, or from an earlier recon note. Several "documented"
ESPN keys (`GS`, `SA`, `GP` as named keys) do not exist in the payloads we
actually fetch; goalie games started is statId `0`, established by reconciling
66/66 against the NHL API.

**Verify a test can fail.** Break the implementation on purpose and watch it go
red before trusting it. The Phase 1 retro found six tests that could not fail,
and the pattern has recurred since — a "rostered players aren't written here"
test passed with the branch deleted, and a tiering test encoded a premise that
was false for this league. Mutation-checking is the norm here, and commit
messages record which mutations were run. A mutation that stops the test file
from importing is an `ERROR`, not a survivor — check for both `FAILED` and
`ERROR` before calling one "caught" or "survived". Back up, mutate, test,
restore one mutation at a time in the foreground: a mutation run that is
killed mid-way leaves the mutated source on disk (it happened) — check
`git diff` afterwards.

**Absent is not zero.** A player with no games averages `None`, not `0.0`. A
split ESPN does not send is a missing row, not a row of zeros. A rank with no
prior capture is `None`, not "unchanged". Zeros that mean "no data" sort and
render as if they were measurements.

The mirror case is `players.jersey`: ESPN sends `"0"` for a player with no
sweater number (twelve unsigned juniors in the 2026-10-06 kona capture; the NHL
permits neither 0 nor 00), so `_jersey()` reads that placeholder as `None`.
Stored as given, it would print a real #0 and sort ahead of #1. Only
`kona_player_info` carries the field — the mRoster player object has no
`jersey` key at all — which is why the hub write rides on the market pass.

The one deliberate exception is in `ingestion/espn.py`'s `ZERO_WHEN_ABSENT`:
ESPN sends hat tricks (statId 28) only when non-zero, so inside a season line
a missing 28 is 0. Established on the payload (77 of 942 skaters carried it,
never as 0; every other stat is sent at zero). Add to it only with the same
kind of evidence.

**Scope "latest payload" to a season.** A `--season 2026` backfill lands the
same endpoint *after* today's capture, so an unscoped `raw.latest()` silently
returns last season's — the dashboard once reported matchup week 20 instead of
week 1 this way. Pass `params={"season": SEASON}`. The same trap exists inside
payloads: ESPN keeps last season's projection block beside this season's.

**Some things are derived, not read — know which.** Matchup week dates come
from a rule inferred from 2025-26's per-day matchup points (week 1 = opening
night to the first Sunday, then Monday–Sunday); a week stretched over a
schedule break is not handled yet. ESPN's scoring period N is opening night
+ (N-1) days (`espn.period_date`, verified both seasons against the NHL game
log). Regular-season NHL games are the `02` in the game id (`SSSSTTNNNN`);
`nhl_schedule` also holds preseason games.

**There is no bench in fantasy hockey, so replacement level is cut from how
many players are ROSTERED, not from lineup slots.** Lineups are set per NIGHT
and NHL teams play on different nights, so the player outside tonight's lineup
starts tomorrow. Measured on redraft's 2026-27 season, the owner lost a player
to a full lineup on 10 of 43 game days — 20 player-games out of several
hundred, so ~95% of a roster's games count. `engine/roster.py` `_start_tiers`
used to cut at `slots x teams` (120 forwards), which painted a third of every
roster in the league "below replacement" while their points were counting all
along; it now cuts at `_rostered_counts` (185 forwards). `cutoffs` publishes
BOTH — `starters` is still the nightly seat count and still true, `rostered` is
the bar. Recalibrating moved 109 of 306 rostered players, every one upward.

A tempting wrong fix: define replacement as the best freely available player.
Measured, it fails — the best free agent is an outlier, not an option. On
2026-11-11 the top available goalie was Shesterkin at 2.52, on IR until the
following September, which would have put most rostered goalies in the league
below replacement.

**Derive league shape from the league.** Playoff team count, lineup slot counts,
team count and scoring all come from ingested settings, never from a constant
or a rule of thumb. `settings.size` is authoritative for team count —
`len(rosters)` undercounts, because ESPN omits teams that have not drafted.

## How the dashboard stays fresh

Nothing in the page fetches data: `build/dashboard-*.json` change only when
`scripts.dashboard` reruns after an `ingest`. On the owner's machine a
scheduled Claude task does ingest → snapshot commit → dashboard → faces →
publish each morning, with its exact commands allowlisted in the gitignored
`.claude/settings.local.json`. A run stuck on a permission prompt blocks every
later run (9/29–10/3 were lost that way), so a stale page means: check the
task's runs first. The page's "Updated …" badge is `captured_at` (the newest
ESPN capture, not the build time) and turns amber past 24 hours.

## Docs

- Spec: `docs/superpowers/specs/2026-08-10-fantasy-hockey-analytics-design.md`
- Recon findings: `docs/superpowers/specs/2026-08-18-phase1-recon-findings.md`
- Open follow-ups: `docs/superpowers/specs/2026-09-03-phase1-followups.md`

`HANDOFF.md` is the owner's personal working file — read it for context, never
commit it.
