# Phase 1 Reconnaissance — Findings

**Date:** 2026-08-18
**Author:** Kian Collins
**Purpose:** Resolve the design spec's §12 open questions against the live leagues
and finalize the stubbed `goalie_stats` shape, so the Phase 1 implementation plan
starts from answers instead of open questions.

All data pulled live from the ESPN API (`fhl` game, seasons 2026/2027) using the
account's own cookies. Read-only.

---

## §12 open questions — resolved

### Q1 — Waivers are rolling PRIORITY, not FAAB
`isUsingAcquisitionBudget = False` in **both** leagues. The `acquisitionBudget: 100`
that looked like FAAB is a dormant default ESPN carries regardless. Waiver period is
24h (dynasty) / 48h (redraft); `acquisitionType = WAIVERS_TRADITIONAL`.

**Consequence:** `waivers.py` ranks a claim list by waiver priority order. There is
no bid-sizing logic to build. Closes the fork the spec flagged.

### Q2 — UTIL is forward-dominant, not forward-exclusive
UTIL-slot occupants in current lineups:

| League | Forward | Defense |
|---|---|---|
| Dynasty (9 teams) | 9 | 0 |
| Redraft (14 teams) | 12 | 2 |

**Consequence:** §7.4's "UTIL = forward" is right as the default and fine for the
forward replacement bar, but ~14% of redraft managers run a D there. Treat it as
"≈forward," not a hard invariant.

### Q3 — Season 2027 exists but is undrafted (overturns the spec's assumption)
The spec assumed ESPN had not created seasonId 2027. It **has** — `mSettings`
returns HTTP 200 for both leagues — but rosters are empty and no draft date is set.

**Consequence:** ingestion must handle **"season exists but is unpopulated,"** a
*different* state than "season not found." Model-building continues on the completed
2026 season. A 200 on the season is not "data is ready."

### Q4 — Real draft dates are not published yet
2027 `draftSettings.date = None` in both leagues. The dates in the 2026 settings are
historical (dynasty 2025-10-04, redraft 2025-10-01 UTC) — last season's draft.

**Consequence:** still unknown; still gates Phase 4. Re-check closer to the season.

### Bonus — league size is not stable across seasons
The **dynasty league expands 9 → 10 teams for 2027** (redraft stays 14). Replacement
level must be computed per **(league, season)**, not per-league with a fixed count.

---

## Goalie stat dictionary — a correction + the finalized shape

Decoded Mackenzie Blackwood's `Total 2026` dump (playerId 3904177).

### Correction: statId 30 is Games Played, NOT Games Started
The spec (§5.3 / Correction 12) resolved `30 = GS for goalies` from Hellebuyck,
where GP happened to equal GS. Blackwood disambiguates:

- `30` = **39** (Games Played)
- `GS` = **36** (Games Started) — a *separate* key; 3 relief appearances.

So `30` = **GP for both skaters and goalies**, and `GS` is its own goalie stat.
statId 30 was therefore a poor example for the position-aware-dictionary argument;
position-awareness may still be worth keeping, but is not justified by 30.

### Decoded goalie keys → `goalie_stats` columns

| ESPN key | Value | Column | Status |
|---|---|---|---|
| `W` / `L` / `OTL` | 23 / 10 / 2 | wins / losses / ot_losses | have |
| `GS` | 36 | **games_started** | **added this pass** |
| `30` | 39 | games_played | have |
| `SA` / `SV` / `GA` | 933 / 843 / 90 | shots_against / saves / goals_against | have |
| `SO` / `SV%` / `GAA` | 3 / .9035 / 2.505 | shutouts / save_pct / gaa | have |
| `MIN ?` | 129341 | toi_seconds (unit is seconds) | have |
| `12` | .657 | win_pct = W/(W+L+OTL) = 23/35 | derivable, not stored |
| `PPP`/`SHP`/`STP*` | 0 | n/a for goalies | ignore |

### Schema change applied
`games_started` added to `goalie_stats` on `feature/database-schema`. Distinct from
`games_played`, it is the **core input to §7.6's projected-starts model** — the
goalie thesis runs on GS, so it can't be derived away.

---

## Suggested spec edits for Brandon (Phase 1 plan inputs)
1. §12: mark Q1 (priority), Q2 (≈forward), Q3 (2027 exists-but-empty) resolved; Q4 open.
2. §5.3 / Correction 12: fix the statId-30 claim (GP, not GS); add `GS` as a goalie key.
3. §7.4: note per-(league, season) replacement; dynasty is 10 teams in 2027.
4. §6 / §7.6: `games_started` is now a first-class stored column feeding start projection.
