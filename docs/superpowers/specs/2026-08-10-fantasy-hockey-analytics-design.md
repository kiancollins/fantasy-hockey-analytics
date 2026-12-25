# Fantasy Hockey Analytics Pipeline — Design

**Date:** 2026-08-10
**Authors:** Brandon Dong, Kian Collins
**Status:** Approved for planning

---

## 1. Purpose

Build a decision-support tool for two ESPN fantasy hockey leagues that identifies
player moves **before the rest of the league makes them**.

The goal is not to project player performance accurately in the abstract. It is to
find the gap between what a player is *worth* and what the league *thinks* he is
worth. A projection that agrees with consensus has no value; the product is the
**delta** between our valuation and the market's price.

Four decision surfaces sit on top of that delta:

1. **Draft** — best player available, adjusted for positional scarcity and (dynasty) age.
2. **Waivers** — who to add, who to drop.
3. **Trades** — proposals that gain surplus value for us and are plausible for the counterparty.
4. **Start/sit** — daily lineup optimization across a 21-man roster.

---

## 2. Confirmed league facts

Both leagues were read live from the ESPN API on 2026-08-10 (`view=mSettings`).

| | Redraft | Dynasty |
|---|---|---|
| ESPN league ID | 781698385 | 1408458224 |
| Name | Steve's Fantasy Island ReDraft | Steves Fantasy Island Keeper |
| Teams | **14** | **9** |
| Lineup slots | 7 F · 4 D · 2 G · 1 UTIL | identical |
| Bench / IR | 6 BE · 1 IR (21 total) | identical |
| Lineup lock | `INDIVIDUAL_GAME` (**daily**) | identical |
| Scoring | identical (below) | identical |
| Draft type | SNAKE | SNAKE |
| Keepers | none | **8** (`keeperCountFuture`) |
| Matchup periods | 21 | 18 |
| Playoff teams | 7 | 4 |
| Waiver period | 48h | 24h |
| Acquisition type | `WAIVERS_TRADITIONAL` | `WAIVERS_TRADITIONAL` |

### 2.1 Scoring (identical in both leagues)

| Stat | ESPN statId | Points |
|---|---|---|
| Goals | 13 | 2.0 |
| Assists | 14 | 1.0 |
| Power Play Points | 38 | 0.5 |
| Short Handed Points | 39 | 0.5 |
| Hat Tricks | 28 | 2.0 |
| Shots on Goal | 29 | 0.1 |
| Hits | 31 | 0.1 |
| Blocked Shots | 32 | 0.25 |
| Wins (G) | 1 | 2.0 |
| Goals Against (G) | 4 | −1.5 |
| Saves (G) | 6 | 0.2 |
| Shutouts (G) | 7 | 2.0 |
| Overtime Losses (G) | 9 | 1.0 |

### 2.2 Strategic consequences

These fall directly out of the settings and shape the model:

- **No C/LW/RW slots — only `F`.** Forward scarcity is nearly flat; a center and a
  winger compete for the same 7+1 spots. Only **D and G are structurally scarce**.
  Conventional "draft centers early" advice does not apply here.
- **Daily lineups, 21 roster spots, 14 starters.** Games-played volume is a major
  lever. Streaming is highly viable, especially in the 9-team dynasty where the
  free-agent pool is deep.
- **14 vs 9 teams ⇒ different replacement levels.** The same player is worth
  materially more in redraft. Replacement level must be computed per league.
- **Peripherals are ~⅓ of skater value.** Tom Wilson, 2025-26: 179 HIT + 52 BLK +
  153 SOG = 46.2 pts, against 92 from G/A.
- **Goalie starts are almost always net positive — start volume is the goalie edge.**
  The saves/goals-against axis alone breaks even at `1.5 / 1.7 = .8824`, since that
  value is `shots × (1.7 × SV% − 1.5)`. **But that threshold does not generalize to
  total value.** Wins (2.0) and OTL (1.0) dominate it. Measured across all 98 goalies
  with 20+ starts in 2025-26 under our exact scoring: **zero had negative value per
  start**, and all 10 goalies below .8824 SV% were still positive (Lankinen at .8755
  = +0.28/start; Ersson at .8696 = +0.58/start). The correct conclusion is that a
  goalie who *starts* is worth rostering nearly regardless of quality, and the real
  lever is **projected starts**, not save percentage. Save percentage separates good
  goalies from great ones; it does not separate playable from unplayable.

---

## 3. Architecture

```
  ingestion/          →   store/          →   engine/         →   surfaces/
  espn.py                 raw landing         valuation.py        draft.py
  nhl.py                  transforms      →   replacement.py  →   waivers.py
  moneypuck.py            SQLite              projection.py       trades.py
  dailyfaceoff.py                             delta.py            startsit.py
```

Four layers, one job each:

- **`ingestion/`** — one module per source. Fetches and lands raw payloads. No
  interpretation, no analysis. These break when websites change, so they are
  isolated behind a stable schema.
- **`store/`** — raw landing zone, transforms, and the SQLAlchemy models. Owns the
  canonical player identity and the cross-source ID crosswalk.
- **`engine/`** — pure functions, no I/O. Testable without a network.
- **`surfaces/`** — the four decision tools. Each is a function returning a ranked
  dataframe.

**The contract that makes parallel work possible:** layers communicate only through
the store schema. Ingestion can be rewritten without touching the engine, and vice
versa, as long as the tables hold.

**No UI assumptions anywhere.** Every surface returns a dataframe. The CLI, a later
Streamlit page, and a Claude Code session are all just callers.

---

## 4. Data platform (ELT)

### 4.1 Why ELT

Sources are volatile: Daily Faceoff is a scrape, and ESPN renumbers stats without
notice (we already found four unmapped statIds). Transform-on-ingest means a parsing
mistake silently corrupts everything downstream and is unfixable after the fact.

Under ELT, raw payloads land verbatim first. Transforms read raw and are
**replayable** — discovering a mapping error months later costs a re-run, not a lost
season.

This matters most for **snapshot data**. Ownership %, line deployments, and injury
status cannot be retrieved retroactively. If we didn't store it, it's gone.

### 4.2 Raw layer, split by recoverability

| Class | Contents | Location | Synced? |
|---|---|---|---|
| **Snapshot-critical** | ESPN ownership/injury, DFO lines + starting goalies, league rosters | `data/snapshots/YYYY-MM-DD/` | **Committed to git** |
| **Bulk re-fetchable** | MoneyPuck season CSVs, NHL API season stats, full ESPN player dumps | `data/raw/` | gitignored, local only |

Estimated snapshot volume: **~25 KB/day gzipped, ~5 MB per season.** Small enough to
live in git indefinitely, which removes the need for any cloud storage account and
gives Kian full history via `git pull`.

Bulk raw is re-downloadable at will, so it never needs syncing. Optionally mirrored
to Google Drive as insurance against a slim-snapshot extraction bug.

**Decision: SQLite locally**, with `DATABASE_URL` parameterized (already true in
`db.py`) so hosted Postgres is a one-line change if it's ever warranted. It is not
warranted at this scale — the largest table will be a few million rows.

### 4.3 Pipeline tables

**Payload bytes live on disk, not in the database.** The `raw_payloads` table is an
*index* over the files described in §4.2 — this keeps the SQLite file small, keeps
snapshots diffable and git-friendly, and means the DB stays a disposable derived
artifact rather than the thing holding irreplaceable data.

```
raw_payloads(id, source, endpoint, params_json, fetched_at,
             file_path, content_hash, byte_size)
ingest_runs(id, source, started_at, finished_at, status, rows_written, error)
```

`content_hash` enables skipping unchanged payloads. `ingest_runs` gives idempotency
and observability — a failed daily capture must be visible, not silent.

Transforms are pure functions `raw → typed rows`, keyed so re-running is idempotent.

---

## 5. Data model

Kian's hub-and-spoke schema on `feature/database-schema` is the right shape and is
adopted with the corrections below.

### 5.1 Adopted as-is

- `players` as the **hub**, minting our own `player_id`, carrying the `espn_id` /
  `nhl_id` crosswalk. All spokes reference it.
- `teams` reference dimension keyed by tricode.
- TOI stored in **seconds** as the base unit; formatted only for display.
- Separate `goalie_stats` table — genuinely different stat shape than skaters.
- `normalize_name()` (NFKD decompose, strip combining marks, casefold) as the
  cross-source join key.

### 5.2 Required corrections

**Blocker 1 — no league dimension.** `fantasy_teams` is unique on
`(espn_team_id, season)` and `espn_rosters` on `(player_id, season, as_of_date)`.
Dynasty and redraft collide on both, and most players are rostered in both leagues.

> Add `league_id` to `fantasy_teams`, `espn_rosters`, `espn_market`, and
> `league_settings`, and include it in every uniqueness constraint.

**Blocker 2 — split-aware stats overwrite their history.** `nhl_stats` is unique on
`(player_id, season, split, source)` with no capture date, so `last7` is clobbered
every run. "Last 7 as of Dec 3" is exactly the buy-low/sell-high input.

> Add `as_of_date` to the uniqueness key for **all** stat rows, unconditionally —
> a composite constraint cannot be conditional on split. Season-`total` rows simply
> carry the capture date and accumulate one row per capture, which is also what makes
> "what did his season line look like on Dec 3" answerable. Queries wanting current
> values select the max `as_of_date` per player.

**Gap 3 — the market side is missing entirely.** No ADP, ownership %, or draft
position. Without it there is no delta and approach C collapses to plain projection.

```
espn_market(player_id, league_id, as_of_date,
            percent_owned, percent_started, percent_change,
            adp, average_draft_position_pick, espn_projected_points)
```

**Gap 4 — no NHL schedule table.** Daily start/sit is "who plays tonight," and
projected games-played drives the volume multiplier.

```
nhl_schedule(game_id, game_date, home_tricode, away_tricode, start_time_utc, state)
```

**Gap 5 — no league settings table.** The scoring vector is pulled live but must be
persisted so a projection is reproducible against the scoring that produced it.

```
league_settings(league_id, season, name, team_count, roster_slots_json,
                scoring_json, keeper_count, captured_at)
```

**Bug 6 — `seed_teams.py` never applies its promised ESPN-name corrections.**
`espn_name` is set to `full_name` unconditionally. Utah seeds as "Utah Mammoth"
while ESPN returns "Utah Hockey Club", so that team silently fails to match. Arizona
is absent, breaking pre-relocation backfill.

**Bug 7 — `datetime.utcnow` is deprecated in Python 3.12.** Use
`datetime.now(timezone.utc)`.

### 5.2.1 Corrections from review (2026-08-10, Kian's stress test)

**Blocker 8 — SQLite does not enforce foreign keys by default.** Verified: inserting
a stat row for a nonexistent `player_id` **commits silently**; the same insert is
rejected once `PRAGMA foreign_keys = ON`. Every FK guarantee in this schema is
currently decorative. For a DB we intend to rebuild from scratch repeatedly, silent
orphan rows are exactly the failure we would not notice.

> Register a SQLAlchemy `connect` event listener in `db.py` issuing
> `PRAGMA foreign_keys = ON` on every connection. Add a test asserting an orphan
> insert raises.

**Blocker 9 — `normalize_name()` cannot match short-form given names.** It strips
accents but nothing else. Verified misses:

| ESPN | NHL API | Result |
|---|---|---|
| Mitch Marner | Mitchell Marner | ❌ miss |
| Alex Wennberg | Alexander Wennberg | ❌ miss |
| Zach Aston-Reese | Zachary Aston-Reese | ❌ miss |
| Tim Stützle | Tim Stutzle | ✅ match (accent) |

These are not edge cases — Marner is a first-round pick. Name-only matching silently
drops a meaningful share of the player pool, and silence is the problem: a missing
player looks identical to a player with no data.

> Mapping strategy, in priority order: (1) numeric ID where both sources expose one,
> (2) `normalized_name` + team + position, (3) a hand-maintained alias table for
> short forms, (4) fuzzy match above a similarity threshold, **surfaced for review
> rather than auto-accepted**. Every ingestion run emits an **unmapped-players
> report**; a nonzero count is a loud failure, not a log line. The duplicate-name
> case (two Sebastian Ahos) resolves on team+position, except for unmapped free
> agents with neither — those go to the manual-review queue.

**Correction 10 — rebuild safety needs a natural key.** `player_id` is
`autoincrement`, so a rebuild can reassign it. This does *not* affect the committed
snapshots, which hold raw source payloads keyed by source-native IDs — but it does
affect any **derived artifact we persist**, such as stored projections, deltas, and
backtest results.

> Add a stable `natural_key` to `players` (`nhl_id` where known, else `espn_id`, else
> `normalized_name|team|position`). **Invariant: anything intended to survive a
> rebuild references `natural_key`, never `player_id`.** `player_id` stays an
> internal join key only.

**Correction 11 — `as_of_date` has no defined timezone.** With `INDIVIDUAL_GAME`
locks, start/sit depends on the *hockey day*, and a capture at 11pm Pacific is
already tomorrow in UTC.

> Define the hockey day as **US/Eastern**; derive every `as_of_date` from it. For
> slate membership, prefer the NHL API's own `gameDate` field over deriving a date
> from `start_time_utc`.

**Correction 12 — the stat dictionary should be position-aware.**

> **Amended 2026-08-18 (Kian's Phase 1 recon). The original justification was wrong.**
> statId 30 was read as "GP for skaters, GS for goalies" from Hellebuyck, whose GP
> and GS happened to be equal. Blackwood disambiguates: `30` = 39 (GP) while `GS` =
> 36 is a *separate* key — 3 relief appearances. **statId 30 is GP for both
> positions** (§5.3), and no ID is currently known to mean different things by
> position.
>
> Position-awareness is **retained on weaker grounds**: the goalie and skater stat
> sets barely overlap, so keying on `(stat_id, player_type)` still stops a goalie
> entry from being read against a skater row. This is now a defensive choice rather
> than a forced one — if it costs anything at implementation time, drop it.

> Key the dictionary on `(stat_id, player_type)` where `player_type ∈ {skater, goalie}`.

### 5.3 Stat dictionary — we own it

`espn_api`'s `STATS_MAP` has **12 self-mapped placeholder IDs** (5, 12, 16, 25, 30,
40–45, 99 — each maps to its own number as a string) and no correctness guarantee on
the rest. A silent mis-mapping corrupts every projection downstream.

`store/stat_dictionary.py` holds our own mapping, each entry tagged with provenance:
`screenshot_confirmed`, `data_inferred`, or `unknown`.

IDs resolved from live 2025-26 data during design:

| ID | Meaning | How resolved |
|---|---|---|
| 30 | Games Played — **both** skaters and goalies; **duplicate of 34** | Wilson 72 = GP 72; Blackwood 39 = GP 39 (with GS 36) |
| 16 | Points (G+A) | Wilson 62 = 30 G + 32 A |
| 25 | Shifts | Wilson 1,669 over 72 GP ≈ 23/game |
| 12 | Win % (goalies) | Hellebuyck 0.4035 = 23 W / 57 GS |
| `GS` | Games Started (goalies) — a **named** key, not a numeric ID | Blackwood 36 GS against 39 GP; the 3-game gap is relief appearances |

Duplicates (30/34) resolve to one canonical column at transform time.

Goalie `GS` is stored rather than derived — it is the core input to §7.6's
projected-starts model, and GP is not a usable substitute for it.

**Reconciliation test (required):** pull a fixed set of known players and assert
ESPN season totals match NHL API totals. If ESPN renumbers a stat, this fails loudly
instead of quietly poisoning the model.

---

## 6. Sources

| Source | Provides | Cadence | Risk |
|---|---|---|---|
| **ESPN API** | league state, rosters, free agents, ownership %, ADP, scoring settings, draft picks, goalie games started (`GS`) | daily; every ~5s during draft | cookie expiry |
| **NHL API** (`api-web.nhle.com`) | skater/goalie stats, schedule, rosters, NHL Edge | daily | stable |
| **MoneyPuck** | xG, iCF, on-ice rates by situation (all / 5v5 / 5v4) | weekly (cumulative) | CSV format drift |
| **Natural Stat Trick** | deployment-adjusted on-ice rates | weekly | scrape, rate-limit |
| **Daily Faceoff** | line combos, PP units, confirmed starting goalies | daily, **snapshot-critical** | scrape, layout change |

**Auth:** `ESPN_S2` and `SWID` are per-person and live in `.env` (gitignored). Both
leagues share one credential pair — they authenticate the account, not the league.

**`MY_TEAM_ID` is also per-person** and belongs in `.env`. Brandon and Kian are both
in the dynasty league, so "my roster" and "trades that help me" resolve differently
per user and must never be a committed constant.

**On NHL Edge:** kept as a secondary tiebreaker only. Skating speed and shot velocity
are weaker predictors of fantasy points than expected goals. MoneyPuck and NST are
primary for projection inputs.

---

## 7. Valuation engine

Five stages, each a pure function.

### 7.1 Rate projection

Project **per-60 rates**, not season totals — totals conflate skill with health and
games played, which matters enormously in a daily league.

- Weighted multi-year blend, roughly 5/3/2 over three seasons.
- Each rate regressed toward its positional mean by sample size: a 20-game breakout
  pulls back hard, an 82-game track record barely moves.
- **Shooting percentage regresses much harder than shot volume.** Volume is a
  repeatable skill; finishing largely is not. This alone captures most of the field's
  overreaction to hot starts.

### 7.2 Deployment adjustment

Multiply rates by expected ice time: even-strength TOI and — critically — **PP1 vs
PP2 share**, where PPP (0.5/pt) is won. Fed by Daily Faceoff and MoneyPuck. A winger
promoted to PP1 shows in line data days before it shows in box scores.

### 7.3 Scoring conversion

Dot the projected stat vector with the league's scoring vector, read from stored
`league_settings` rather than hardcoded. Same function serves both leagues.

### 7.4 Replacement level, per (league, season)

Value above the last startable player in each position group. Forwards share one
pool, so there is a single forward bar rather than three.

**League size is not stable across seasons.** The dynasty league expands **9 → 10
teams for 2027** (redraft stays at 14). Replacement level is therefore keyed on
**(league, season)** and derived from that season's team count — never from a
hardcoded constant.

| | Redraft (14) | Dynasty 2026 (9) | Dynasty 2027 (10) |
|---|---|---|---|
| Forward | ~112th | ~72nd | ~80th |
| Defense | ~56th | ~36th | ~40th |
| Goalie | ~28th | ~18th | ~20th |

*UTIL occupancy, measured against live 2026 lineups: forward in **9/9** dynasty and
**12/14** redraft. "UTIL = forward" holds as the default and the forward bar above
stands, but it is an approximation, not an invariant — ~14% of redraft managers run
a D there.*

Per-game value is then multiplied by **expected games played** — a 65-game and an
82-game producer at equal rates are not equal assets under daily locks.

### 7.5 Market delta

Compare our VORP rank against ESPN ADP, ownership %, and ESPN's own projections.

**The delta is the output** — not our ranking and not theirs. A player we rank 30
spots above ADP is the actionable signal.

### 7.6 Goalies are a separate model

Goalie value is driven by **projected starts**, not rate quality (§2.2). The pipeline
is therefore different in shape from skaters:

1. Project **starts** — the hard part. Inputs: historical
   `goalie_stats.games_started` (a first-class stored column, distinct from
   `games_played` — Blackwood 2026 was 36 GS on 39 GP), depth chart, recent start
   share, Daily Faceoff confirmed starters, back-to-back scheduling, team games
   remaining.
2. Project rate stats (SV%, shots faced per start) with heavy regression — goalie
   save percentage is the noisiest repeatable-skill signal in hockey.
3. Value = projected starts × per-start value, where per-start value depends
   materially on **team quality** (wins at 2.0) as well as the goalie.

The practical consequence: a clear starter on a mediocre team outranks a
better goalie in a timeshare. This is the largest single divergence between our model
and conventional goalie rankings, and the backtest in §9 should report goalies
separately so we can confirm it rather than assume it.

### 7.7 Dynasty overlay

On top of the above: an age curve (forwards peak ~24–27, defensemen later, goalies
noisiest) and a discounted multi-year value sum. Keeping 8 of 21 makes the keeper
question "which 8 have the best *remaining* value," which falls out of the same numbers.

---

## 8. Decision surfaces

Each returns a ranked dataframe; none assumes a UI.

**`draft.py`** — best available by VORP, with tier breaks (gaps in the sorted value
curve) and scarcity-adjusted urgency. Because forwards share a pool, urgency is
driven by D and G. Live mode polls ESPN's `mDraftDetail` for picks and re-ranks.
Dynasty mode swaps in the age-adjusted value.

**`waivers.py`** — free agents sorted by projected value above our worst rostered
player at the same slot, weighted by opportunity signals (PP promotion, line change,
injury to a teammate ahead of them). Surfaces the drop candidate alongside each add.

**`trades.py`** — enumerate two-for-one and two-for-two packages; keep those where
our surplus gain is positive *and* the counterparty also gains by their own likely
valuation (approximated by ESPN projections and ownership). A trade that only helps
us won't get accepted, so plausibility is part of the ranking.

**`startsit.py`** — daily assignment of 21 players to 14 slots given tonight's NHL
schedule, confirmed goalies, and injury status. This is a small assignment problem;
solve exactly rather than greedily.

---

## 9. Validation

Nothing is trusted until it backtests.

- **Holdout:** project 2025-26 using only data available before it, compare against
  actual 2025-26 fantasy points under our exact scoring.
- **Benchmark:** our ranking must beat ESPN ADP at predicting realized points. If it
  doesn't, the projection is not adding value and we say so.
- **Metric:** Spearman correlation with realized points, plus mean absolute error on
  the top 200.
- **Delta calibration:** bucket players by our delta vs. market and check whether
  high-delta players actually outperform. This directly tests the core premise.
- **Reconciliation test:** ESPN totals vs NHL API totals for known players (§5.3).
- **Goalies scored separately** (§7.6). Their model is starts-driven rather than
  rate-driven, so pooling them with skaters would hide a failure in either.
- **Mapper coverage:** report the count and identity of unmapped players every run.
  Target is zero; anything above it is a failure, not a warning (§5.2.1).

Unit tests cover the engine (pure functions, no network) and the transforms
(fixtures of real raw payloads), plus a test asserting that an orphan foreign-key
insert raises (§5.2.1).

---

## 10. Phasing

This spec covers the whole system. **Implementation is phased, and the first plan
covers Phase 1 only.**

| Phase | Contents | Gate |
|---|---|---|
| **1 — Data platform** | Schema corrections, ELT raw layer, stat dictionary, ESPN + NHL ingestion, reconciliation test | All four sources land and replay cleanly |
| **2 — Valuation engine** | Rate projection, deployment adjustment, replacement level, market delta | Backtest beats ADP |
| **3 — Decision surfaces** | Draft, waivers, trades, start/sit | Usable from CLI |
| **4 — Streamlit UI** | Draft-day interface | Before the draft |

Phase 2 does not start until Phase 1's reconciliation test passes. Phase 3 does not
start until Phase 2 clears its backtest gate.

---

## 11. Work split

The store schema is the interface. Phase 1's models are **merged to `main` as of
2026-09-01**, so work against them can proceed in parallel from here.

**Updated 2026-09-02 — Phase 1 is Brandon's to execute.** The original split gave
`ingestion/` to Kian, but Phase 1 is being implemented end to end against the plan
in `docs/superpowers/plans/2026-09-01-phase1-data-platform.md`, Brandon driving.

- **Brandon** — all of Phase 1: `store/`, `ingestion/`, and the raw/transform layer,
  then `engine/` and the valuation model in Phase 2.
- **Kian** — authored the hub-and-spoke schema and the Phase 1 reconnaissance that
  resolved §12. Reviewer on `store/models.py` and `store/stat_dictionary.py`; picks
  up Phase 2+ work by agreement rather than by standing assignment.
- **Shared** — `store/models.py` and `store/stat_dictionary.py`. Changes here are
  reviewed by both, because everything depends on them.

---

## 12. Open questions

Q1–Q3 were resolved against both live leagues on **2026-08-18** (Kian's Phase 1
reconnaissance). Q4 remains open.

1. **`WAIVERS_TRADITIONAL` with `budget: 100`** — **RESOLVED: rolling priority, not
   FAAB.** `isUsingAcquisitionBudget = False` in both leagues; the
   `acquisitionBudget: 100` is a dormant default ESPN carries regardless. Waiver
   period is 24h dynasty / 48h redraft.
   *Consequence:* `waivers.py` ranks a claim list by waiver priority order. **There is
   no bid-sizing logic to build.**
2. **UTIL slot occupancy** — **RESOLVED: forward-dominant, not forward-exclusive.**
   Measured occupants: dynasty 9 F / 0 D, redraft 12 F / 2 D.
   *Consequence:* §7.4's forward bar is correct as the default, but ~14% of redraft
   managers run a D at UTIL. Treat it as "≈forward," not a hard invariant.
3. **2027 season availability** — **RESOLVED, and the original assumption was wrong.**
   ESPN *has* created seasonId 2027 — `mSettings` returns HTTP 200 for both leagues —
   but rosters are empty and no draft date is set.
   *Consequence:* ingestion must distinguish **"season exists but is unpopulated"**
   from "season not found"; they are different states. **A 200 on the season is not
   "data is ready."** Model-building continues on the completed 2026 season.
4. **Draft dates** — **still open.** 2027 `draftSettings.date` is `None` in both
   leagues, and the dates in the 2026 settings are last season's (dynasty
   2025-10-04, redraft 2025-10-01 UTC). Unknown; gates Phase 4. Re-check closer to
   the season.
