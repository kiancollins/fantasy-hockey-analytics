# Fantasy Hockey Analytics

A decision-support tool for two private ESPN fantasy hockey leagues. It ingests
the ESPN fantasy API, the NHL API, NHL Edge tracking and Daily Faceoff into
SQLite, converts raw stats to fantasy points under each league's own scoring
vector, and surfaces draft, waiver, trade and start-sit decisions.

The product is the **delta between our valuation and the league's** — not raw
projections. Anyone can tell you Connor McDavid is good. The useful question is
which rostered player your league is mispricing tonight.

```
ingestion/  →  store.raw.land()  →  transforms  →  SQLite spokes  →  engine/  →  dashboard JSON
  fetch         bytes to disk        upserts        18 tables        scoring       published page
```

## Why this is more interesting than it sounds

Most of the engineering here is about **not lying to yourself with data**.

**ESPN only serves today.** Ownership percentages, standings, rosters and
starting goalies are available for *right now* and never retroactively. So the
capture is the product: `espn_rosters`, `espn_market`, `fantasy_teams`,
`line_deployments` and the stat tables all carry `as_of_date` in their primary
key. Overwriting a row in place would destroy the only record that the day ever
looked that way. "Where was this team last week" is answerable *only* from our
own captures.

**Upsert alone cannot express a removal.** A second capture on the same day has
to reconcile, not just upsert — a player dropped between two same-day captures
would otherwise keep the roster row the first capture wrote and silently stay
rostered all day. The reconcile is scoped to the fantasy teams the payload
actually contains, because ESPN omits teams that have not drafted and an omitted
team must keep its roster.

**Two sources, no shared key.** ESPN and the NHL share no numeric player id, so
identity resolution is name + team + position, plus an alias table and a
human-verdict queue. A match also *follows a player to a new club*: team tricode
used to be written once at creation and never again, so traded players kept
their old team forever — which quietly put another team's fixtures in a player's
schedule panel. ESPN will also silently change a player's own id mid-season; two
ids on one name is as consistent with two people as with one, so the run refuses
to guess and asks for a verdict.

**Absent is not zero.** A player with no games averages `None`, not `0.0`. A
split the API does not send is a missing row, not a row of zeros. Zeros that
mean "no data" sort and render as if they were measurements. The one documented
exception is justified against a real payload rather than assumed.

**Replay is a re-derivation, not a re-run.** `ingest --replay` re-runs every
transform over the newest landed payloads and fetches nothing, so a parser fix
can be applied to history. It pins the clock to each capture's own day —
replaying Tuesday's payload on Thursday would otherwise write a Thursday row
holding Tuesday's ownership, inventing a capture that never happened. Verified
idempotent: one replay re-derived 12,957 rows and moved no table's row count.

**Replacement level is measured, not assumed.** There is no bench in fantasy
hockey — lineups are set per night and NHL teams play on different nights, so
the player outside tonight's lineup starts tomorrow. Cutting replacement level
at lineup slots painted a third of every roster "below replacement" while their
points were counting all along. Measured against a real season, ~95% of a
roster's games count, so the cut is taken from how many players are *rostered*.
Recalibrating moved 109 of 306 rostered players, every one upward.

## Verification

Parsers are written against captured payloads, never against documentation or
memory — several "documented" ESPN field names do not exist in the payloads the
project actually fetches. Where a field's meaning was inferred, it is reconciled
against an independent source and the agreement is recorded: goalie games
started (an undocumented numeric stat id) was established 66/66 against the NHL
API, and per-game fantasy points 608/608 against ESPN's own totals.

Tests are expected to be mutation-checked — broken on purpose and watched to
fail — because a test that cannot fail is worse than no test. An early audit
found six that could not.

```bash
python -m pytest            # 440 tests, offline; live-API tests auto-skip
python -m pytest -m live    # reconciliation gate (hits real APIs)
```

| Area | Lines |
|---|---|
| `ingestion/` | 2,232 |
| `store/` | 2,228 |
| `engine/` | 1,987 |
| `scripts/` | 1,177 |
| `tests/` (40 files) | 8,267 |

## Layout

| Path | Role |
|---|---|
| `ingestion/` | One module per source: ESPN fantasy, ESPN injuries, NHL API, NHL Edge, Daily Faceoff |
| `store/` | `players` is the hub minting internal ids and holding the source crosswalk; every spoke joins on it |
| `store/raw.py` | Landing zone — bytes to disk, indexed, so transforms re-read rather than re-fetch |
| `store/mapper.py` | Cross-source identity resolution and the manual-verdict queue |
| `store/stat_dictionary.py` | Single source of truth for stat id → column, each entry tagged with how it was established |
| `engine/` | Scoring under each league's vector, roster cards, matchup simulation, draft board |
| `scripts/` | CLI entry points: `init_db`, `ingest`, `dashboard`, `draft_board` |

## Quickstart

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements.txt   # Windows needs tzdata
cp .env.example .env                                          # your own ESPN cookies
.venv/Scripts/python.exe -m scripts.init_db
.venv/Scripts/python.exe -m scripts.ingest --all
.venv/Scripts/python.exe -m scripts.dashboard
```

Cookies authenticate as *you personally*, so each league member supplies their
own; `.env` is gitignored and never committed. The test suite needs no cookies
and no network.

## A note on the data

This repository is **code only**. The daily capture history lives in a separate
private repository, because ESPN's payloads carry other league members' real
names and account identifiers alongside the fantasy data. Publishing the capture
would publish them, so it stays private. The schema, parsers, tests and fixtures
here are complete and runnable against your own league.

## Authors

Brandon Dong and Kian Collins.
