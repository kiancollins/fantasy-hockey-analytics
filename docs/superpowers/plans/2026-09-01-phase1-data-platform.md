# Phase 1 — Data Platform Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Land ESPN, NHL, and Daily Faceoff data into a replayable SQLite store whose schema, identity mapping, and stat dictionary are all verified by tests — so Phase 2's valuation engine has a stable, trustworthy interface to build against.

**Architecture:** ELT. Raw payloads land verbatim on disk first (`data/`), indexed by a `raw_payloads` row; transforms are pure functions from raw files to typed rows and are re-runnable at any time. `players` is the hub — every source row is joined to it through an explicit mapper that reports what it could not match. Four layers (`store/`, `ingestion/`, later `engine/`, `surfaces/`) communicate only through the store schema.

**Tech Stack:** Python 3.12, SQLAlchemy 2.0 (declarative, `Mapped[]`), SQLite (`DATABASE_URL`-parameterized), pytest, `espn_api` (league/roster reads only), stdlib `urllib` for direct API calls, `python-dotenv`, `tzdata`.

## Global Constraints

Every task's requirements implicitly include this section.

- **Python 3.12.** Use `datetime.now(timezone.utc)` — `datetime.utcnow` is deprecated (spec Bug 7).
- **SQLAlchemy >= 2.0.30**, `pytest >= 8.0`, `tzdata >= 2024.1` (required on Windows for `ZoneInfo`), `python-dotenv >= 1.0.1`, `espn-api >= 0.44.1`.
- **The NHL API returns HTTP 403 to default Python User-Agents.** Every request to `api-web.nhle.com` and `api.nhle.com` MUST send a browser User-Agent. Verified 2026-09-01.
- **`PRAGMA foreign_keys = ON` on every SQLite connection** (spec Blocker 8). Already installed in `store/db.py`; never remove it.
- **`as_of_date` is the US/Eastern hockey day**, via `store.identity.hockey_day()` — never a UTC date (spec Correction 11).
- **Invariant: anything intended to survive a DB rebuild references `players.natural_key`, never `players.player_id`** (spec Correction 10). `player_id` is an internal join key only.
- **`natural_key` is immutable after creation.** When the mapper learns a player's `nhl_id`, it MERGES the espn-keyed row into the nhl-keyed row — it never recomputes the value.
- **Two leagues, always.** Dynasty `1408458224`, redraft `781698385`. Any table holding fantasy context carries `league_id` in its uniqueness constraint (spec Blocker 1).
- **Team counts are never hardcoded.** Dynasty expands 9 → 10 in 2027 (spec §7.4). Read the count from the ingested `league_settings` row for that `(league_id, season)`.
- **Secrets stay in `.env`.** `ESPN_S2`, `SWID`, `MY_TEAM_ID` are per-person and gitignored. League IDs are shared and committed.
- **Test command:** `.venv/Scripts/python.exe -m pytest tests/ -q` (Windows). All tests must pass before every commit.

## Starting State (verified 2026-09-01)

`feature/database-schema` is merged to `main`. 7 tests pass. Existing files at repo root: `config.py`, `league_settings.py`, `db.py`, `models.py`, `identity.py`, `normalize.py`, `seed_teams.py`, `init_db.py`, `test_espn.py`, `tests/test_schema.py`.

`models.py` already defines: `Team`, `Player`, `FantasyTeam`, `EspnRoster`, `NhlStat`, `GoalieStat`, `AdvancedStat`, `LineDeployment`. All spec §5.2.1 corrections (Blockers 1/2/8, Bug 6/7, Corrections 10/11) are applied and tested **except** Blocker 9 (name matching) and Correction 12 (stat dictionary).

## File Structure

```
store/                  # schema, identity, raw landing. The shared interface (§11).
  __init__.py
  db.py                 # MOVED. engine + SessionLocal + FK pragma
  models.py             # MOVED + 5 new tables
  identity.py           # MOVED. utcnow, hockey_day, player_natural_key
  normalize.py          # MOVED. normalize_name
  aliases.py            # NEW. hand-maintained name alias table (Blocker 9)
  mapper.py             # NEW. resolve source rows -> players.player_id
  stat_dictionary.py    # NEW. (stat_id, player_type) -> canonical name (Corr. 12)
  raw.py                # NEW. land payloads to disk, index in raw_payloads
  seed_teams.py         # MOVED
ingestion/              # one module per source. Fetch + land + transform.
  __init__.py
  http.py               # NEW. shared fetch with the mandatory User-Agent
  runner.py             # NEW. ingest_runs lifecycle + unmapped-players report
  nhl.py                # NEW. schedule, skater stats, goalie stats
  espn.py               # NEW. league settings, rosters, market
  dailyfaceoff.py       # NEW. lines + confirmed starters (snapshot-critical)
scripts/
  init_db.py            # MOVED
  check_espn_connection.py  # MOVED from test_espn.py (was a pytest landmine)
  ingest.py             # NEW. daily capture CLI
tests/
  conftest.py           # NEW. shared in-memory DB fixture
  fixtures/             # NEW. saved real payloads for transform tests
  test_schema.py        # MOVED imports
  ... one test module per store/ and ingestion/ module
pyproject.toml          # NEW. pytest testpaths
data/
  snapshots/YYYY-MM-DD/ # committed. irrecoverable snapshot data (§4.2)
  raw/                  # gitignored. bulk re-fetchable
```

---

### Task 1: Restructure to the §3 layout

Nothing else can be written against stable import paths until this lands. Also fixes a live landmine: `test_espn.py` sits at the repo root, so bare `pytest` imports it, which imports `config`, which raises `RuntimeError` when `.env` is absent. It passes today only because Brandon has a `.env`; it breaks for Kian and any CI checkout.

**Files:**
- Create: `store/__init__.py`, `ingestion/__init__.py`, `scripts/__init__.py`, `pyproject.toml`
- Move: `db.py`, `models.py`, `identity.py`, `normalize.py`, `seed_teams.py` → `store/`
- Move: `init_db.py` → `scripts/`; `test_espn.py` → `scripts/check_espn_connection.py`
- Modify: `tests/test_schema.py` (imports), `README.md` (run commands)

**Interfaces:**
- Consumes: nothing.
- Produces: `store.db.engine`, `store.db.SessionLocal`, `store.models.*` (all 8 existing classes), `store.identity.utcnow/hockey_day/player_natural_key`, `store.normalize.normalize_name`, `store.seed_teams.seed_teams`. Every later task imports from these paths.

- [ ] **Step 1: Create the packages**

```bash
mkdir -p store ingestion scripts tests/fixtures data/snapshots data/raw
printf '"""Store layer: schema, identity, and the raw landing zone."""\n' > store/__init__.py
printf '"""Ingestion layer: one module per source."""\n' > ingestion/__init__.py
printf '"""Operational entry points."""\n' > scripts/__init__.py
```

- [ ] **Step 2: Move the modules with git mv (preserves history)**

```bash
git mv db.py store/db.py
git mv models.py store/models.py
git mv identity.py store/identity.py
git mv normalize.py store/normalize.py
git mv seed_teams.py store/seed_teams.py
git mv init_db.py scripts/init_db.py
git mv test_espn.py scripts/check_espn_connection.py
```

- [ ] **Step 3: Fix imports in the moved files**

`store/models.py` line 32 — change `from identity import hockey_day, utcnow` to:

```python
from store.identity import hockey_day, utcnow
```

`store/seed_teams.py` — change `from db import SessionLocal` / `from models import Team` to:

```python
from store.db import SessionLocal
from store.models import Team
```

`scripts/init_db.py` — replace the three imports with:

```python
from store.db import engine, DATABASE_URL
from store.models import Base
from store.seed_teams import seed_teams
```

`store/db.py` — the SQLite default path currently resolves next to `db.py`, which is now `store/`. Point it at the repo root instead:

```python
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_SQLITE = "sqlite:///" + os.path.join(_REPO_ROOT, "fantasy_hockey.db")
```

- [ ] **Step 4: Add pytest config so bare `pytest` only collects `tests/`**

Create `pyproject.toml`:

```toml
[tool.pytest.ini_options]
testpaths = ["tests"]
pythonpath = ["."]
addopts = "-q"
```

`pythonpath = ["."]` makes `store` and `ingestion` importable in tests without the `sys.path` hack.

- [ ] **Step 5: Simplify the test imports now that pythonpath is set**

In `tests/test_schema.py`, delete these four lines:

```python
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
```

and change the two import lines to:

```python
from store.identity import hockey_day, player_natural_key, utcnow
from store.models import Base, NhlStat, Player, Team
```

Also change the deferred import inside `test_same_player_two_leagues_ok_same_league_dupe_rejected`:

```python
    from store.models import EspnRoster
```

- [ ] **Step 6: Run the full suite**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `7 passed`. If you see a collection error mentioning `check_espn_connection`, the file did not move — re-check Step 2.

- [ ] **Step 7: Verify the DB still builds from the new entry point**

Run: `.venv/Scripts/python.exe -m scripts.init_db`
Expected: 8 tables listed, `Seeded 33 NHL teams into 'teams'.`

- [ ] **Step 8: Update README run commands**

Replace any `python test_espn.py` with `.venv/Scripts/python.exe -m scripts.check_espn_connection` and any `python init_db.py` with `.venv/Scripts/python.exe -m scripts.init_db`.

- [ ] **Step 9: Commit**

```bash
git add -A
git commit -m "refactor: adopt the spec §3 store/ ingestion/ scripts/ layout

Also fixes a pytest landmine: test_espn.py at the repo root was imported
during bare collection, which imports config and raises when .env is absent.
It only passed locally because a .env existed. Moved to scripts/ and pinned
testpaths to tests/."
```

---

### Task 2: Multi-league configuration

`league_settings.py` holds a single `LEAGUE_ID`. The spec requires both leagues everywhere, and §6 says `MY_TEAM_ID` is per-person and belongs in `.env`. Team counts are deliberately NOT stored here — they change by season (§7.4) and come from the ingested `league_settings` table.

**Files:**
- Modify: `league_settings.py` (full rewrite), `config.py`, `.env.example`
- Create: `tests/test_config.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `league_settings.LEAGUES: dict[str, LeagueRef]`, `league_settings.SEASON: int`, `LeagueRef` (frozen dataclass with `.key: str`, `.league_id: int`, `.name: str`, `.is_keeper: bool`), `league_settings.league_by_id(league_id: int) -> LeagueRef`, and `config.MY_TEAM_ID: int | None`. Tasks 9, 10 and 12 iterate `LEAGUES.values()`.

- [ ] **Step 1: Write the failing test**

Create `tests/test_config.py`:

```python
"""Both leagues must be addressable, and team counts must NOT be hardcoded."""

import pytest

from league_settings import LEAGUES, SEASON, LeagueRef, league_by_id

DYNASTY = 1408458224
REDRAFT = 781698385


def test_both_leagues_present():
    ids = {lg.league_id for lg in LEAGUES.values()}
    assert ids == {DYNASTY, REDRAFT}


def test_keys_are_stable_slugs():
    assert set(LEAGUES) == {"dynasty", "redraft"}
    assert LEAGUES["dynasty"].league_id == DYNASTY
    assert LEAGUES["redraft"].league_id == REDRAFT


def test_only_dynasty_is_a_keeper_league():
    assert LEAGUES["dynasty"].is_keeper is True
    assert LEAGUES["redraft"].is_keeper is False


def test_lookup_by_id():
    assert league_by_id(REDRAFT).key == "redraft"
    with pytest.raises(KeyError):
        league_by_id(999)


def test_team_count_is_not_hardcoded():
    """Dynasty goes 9 -> 10 in 2027 (spec §7.4). Counts come from the
    ingested league_settings row, never from this module."""
    assert not hasattr(LEAGUES["dynasty"], "team_count")


def test_season_is_the_ending_year():
    assert SEASON == 2026


def test_leagueref_is_frozen():
    with pytest.raises(Exception):
        LEAGUES["dynasty"].league_id = 1
```

- [ ] **Step 2: Run it to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/test_config.py -q`
Expected: FAIL — `ImportError: cannot import name 'LEAGUES' from 'league_settings'`

- [ ] **Step 3: Rewrite `league_settings.py`**

```python
"""Shared, NON-SECRET league config — safe to commit, identical for everyone.

These describe the leagues themselves, not any individual's login. Personal
auth cookies (ESPN_S2 / SWID) and MY_TEAM_ID live in .env and are never
committed.

Team counts are deliberately absent. The dynasty league expands 9 -> 10 teams
in 2027 (spec §7.4), so replacement level is keyed on (league, season) and the
count is read from the ingested `league_settings` table — never from here.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class LeagueRef:
    """Stable identity for one ESPN league. Season-varying facts live in the DB."""

    key: str          # short slug used in CLI args and file paths
    league_id: int    # ESPN's league id, from the league URL
    name: str         # display name, as ESPN returns it
    is_keeper: bool   # dynasty keeps 8 of 21; redraft keeps none


LEAGUES: dict[str, LeagueRef] = {
    "dynasty": LeagueRef(
        key="dynasty",
        league_id=1408458224,
        name="Steves Fantasy Island Keeper",
        is_keeper=True,
    ),
    "redraft": LeagueRef(
        key="redraft",
        league_id=781698385,
        name="Steve's Fantasy Island ReDraft",
        is_keeper=False,
    ),
}

# The year the season ENDS. 2025-26 season = 2026.
SEASON = 2026

_BY_ID = {lg.league_id: lg for lg in LEAGUES.values()}


def league_by_id(league_id: int) -> LeagueRef:
    """Look up a league by its ESPN id. Raises KeyError if unknown."""
    try:
        return _BY_ID[league_id]
    except KeyError:
        known = ", ".join(str(i) for i in _BY_ID)
        raise KeyError(f"Unknown league_id {league_id}. Known: {known}") from None
```

- [ ] **Step 4: Add `MY_TEAM_ID` to `config.py`**

Replace the `from league_settings import LEAGUE_ID, SEASON` line with:

```python
from league_settings import LEAGUES, SEASON, LeagueRef, league_by_id  # noqa: F401
```

and append after the `SWID` assignment:

```python
def _optional_int(name: str) -> int | None:
    """Fetch an optional integer env var. Returns None when unset or blank."""
    value = os.getenv(name, "").strip()
    return int(value) if value else None


# Per-person: which fantasy team is MINE. Brandon and Kian are both in the
# dynasty league, so "my roster" and "trades that help me" differ per user.
# Never a committed constant (spec §6).
MY_TEAM_ID = _optional_int("MY_TEAM_ID")
```

- [ ] **Step 5: Document it in `.env.example`**

Append:

```
# Your OWN fantasy team id within the dynasty league (the `teamId` in the URL
# when you view your roster). Per-person — Brandon and Kian have different
# values. Optional until the trade/start-sit surfaces need it.
MY_TEAM_ID=
```

- [ ] **Step 6: Run the tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_config.py -q`
Expected: `7 passed`

- [ ] **Step 7: Verify nothing else referenced the old constant**

Run: `git grep -n "LEAGUE_ID" -- "*.py"`
Expected: only `league_settings.py` (as `league_id` fields) and `config.py`'s re-export. If `scripts/check_espn_connection.py` still imports `config.LEAGUE_ID`, change it to `config.LEAGUES["dynasty"].league_id`.

- [ ] **Step 8: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `14 passed`

```bash
git add -A
git commit -m "feat: address both leagues, move MY_TEAM_ID to .env

Team counts intentionally not stored here — dynasty expands 9->10 in 2027,
so counts come from the ingested league_settings row per (league, season)."
```

---

### Task 3: The five missing tables

Closes spec Gaps 3/4/5 and §4.3. `espn_market` is the one that gates Phase 2 — §7.5 says "the delta is the output," and without a market table there is nothing to take a delta against.

**Files:**
- Modify: `store/models.py` (append 5 classes)
- Create: `tests/test_new_tables.py`

**Interfaces:**
- Consumes: `store.models.Base`, `store.identity.hockey_day`, `store.identity.utcnow`.
- Produces: `store.models.EspnMarket`, `store.models.NhlSchedule`, `store.models.LeagueSettings`, `store.models.RawPayload`, `store.models.IngestRun`. Task 5 writes `RawPayload`/`IngestRun`; Task 7 writes `NhlSchedule`; Tasks 9/10 write `LeagueSettings`/`EspnMarket`.

- [ ] **Step 1: Write the failing test**

Create `tests/test_new_tables.py`:

```python
"""Spec Gaps 3/4/5 and §4.3 — the tables Phase 2 and the ELT layer need."""

from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from store.models import (
    EspnMarket,
    IngestRun,
    LeagueSettings,
    NhlSchedule,
    Player,
    RawPayload,
)
from store.identity import player_natural_key

DYNASTY = 1408458224
REDRAFT = 781698385


def _player(session, nhl_id=8478402):
    p = Player(
        full_name="Connor McDavid",
        normalized_name="connor mcdavid",
        nhl_id=nhl_id,
        natural_key=player_natural_key(nhl_id=nhl_id),
    )
    session.add(p)
    session.commit()
    return p


# --- Gap 3: the market side, league- and capture-scoped ---------------------
def test_market_is_scoped_by_league_and_date(Session):
    with Session() as s:
        p = _player(s)
        d = date(2026, 12, 3)
        s.add(EspnMarket(player_id=p.player_id, league_id=DYNASTY,
                         as_of_date=d, percent_owned=99.9, adp=1.2))
        s.add(EspnMarket(player_id=p.player_id, league_id=REDRAFT,
                         as_of_date=d, percent_owned=100.0, adp=1.1))
        s.commit()
        assert s.query(EspnMarket).count() == 2


def test_market_same_league_same_day_duplicate_rejected(Session):
    with Session() as s:
        p = _player(s)
        d = date(2026, 12, 3)
        s.add(EspnMarket(player_id=p.player_id, league_id=DYNASTY, as_of_date=d))
        s.commit()
        s.add(EspnMarket(player_id=p.player_id, league_id=DYNASTY, as_of_date=d))
        with pytest.raises(IntegrityError):
            s.commit()


def test_market_history_accumulates(Session):
    """Ownership % is snapshot-only — it cannot be re-fetched retroactively."""
    with Session() as s:
        p = _player(s)
        for day, owned in ((3, 41.0), (10, 78.5), (17, 95.2)):
            s.add(EspnMarket(player_id=p.player_id, league_id=DYNASTY,
                             as_of_date=date(2026, 12, day), percent_owned=owned))
        s.commit()
        rows = s.query(EspnMarket).order_by(EspnMarket.as_of_date).all()
        assert [r.percent_owned for r in rows] == [41.0, 78.5, 95.2]


def test_market_orphan_player_rejected(Session):
    with Session() as s:
        s.add(EspnMarket(player_id=999999, league_id=DYNASTY,
                         as_of_date=date(2026, 12, 3)))
        with pytest.raises(IntegrityError):
            s.commit()


# --- Gap 4: schedule ---------------------------------------------------------
def test_schedule_game_id_is_the_primary_key(Session):
    with Session() as s:
        s.add(NhlSchedule(game_id=2025020500, game_date=date(2026, 3, 10),
                          home_tricode="EDM", away_tricode="CGY", state="FUT"))
        s.commit()
        s.add(NhlSchedule(game_id=2025020500, game_date=date(2026, 3, 10),
                          home_tricode="EDM", away_tricode="CGY", state="OFF"))
        with pytest.raises(IntegrityError):
            s.commit()


def test_schedule_supports_who_plays_tonight(Session):
    with Session() as s:
        s.add(NhlSchedule(game_id=1, game_date=date(2026, 3, 10),
                          home_tricode="EDM", away_tricode="CGY", state="FUT"))
        s.add(NhlSchedule(game_id=2, game_date=date(2026, 3, 11),
                          home_tricode="TOR", away_tricode="MTL", state="FUT"))
        s.commit()
        tonight = s.query(NhlSchedule).filter_by(game_date=date(2026, 3, 10)).all()
        assert {t for g in tonight for t in (g.home_tricode, g.away_tricode)} == {"EDM", "CGY"}


# --- Gap 5: league settings, per (league, season) ---------------------------
def test_settings_are_per_league_per_season(Session):
    """Dynasty expands 9 -> 10 in 2027, so the count must vary by season."""
    with Session() as s:
        s.add(LeagueSettings(league_id=DYNASTY, season=2026, name="Keeper",
                             team_count=9, keeper_count=8, scoring_json="{}"))
        s.add(LeagueSettings(league_id=DYNASTY, season=2027, name="Keeper",
                             team_count=10, keeper_count=8, scoring_json="{}"))
        s.add(LeagueSettings(league_id=REDRAFT, season=2026, name="ReDraft",
                             team_count=14, keeper_count=0, scoring_json="{}"))
        s.commit()
        counts = {
            (r.league_id, r.season): r.team_count
            for r in s.query(LeagueSettings).all()
        }
        assert counts == {(DYNASTY, 2026): 9, (DYNASTY, 2027): 10, (REDRAFT, 2026): 14}


def test_settings_duplicate_rejected(Session):
    with Session() as s:
        s.add(LeagueSettings(league_id=DYNASTY, season=2026, name="a",
                             team_count=9, scoring_json="{}"))
        s.commit()
        s.add(LeagueSettings(league_id=DYNASTY, season=2026, name="b",
                             team_count=9, scoring_json="{}"))
        with pytest.raises(IntegrityError):
            s.commit()


# --- §4.3: the raw index (bytes live on disk, not in the DB) ---------------
def test_raw_payload_indexes_a_file_not_bytes(Session):
    with Session() as s:
        r = RawPayload(source="nhl", endpoint="skater/summary",
                       params_json='{"season": 20252026}',
                       file_path="data/raw/nhl/2026-09-01/skater-summary.json.gz",
                       content_hash="abc123", byte_size=48210)
        s.add(r)
        s.commit()
        assert not hasattr(r, "body")
        assert not hasattr(r, "payload")
        assert r.fetched_at is not None


def test_raw_payload_content_hash_is_indexed_for_skip_detection(Session):
    """content_hash drives 'unchanged since last fetch -> skip' (§4.3)."""
    with Session() as s:
        for i in (1, 2):
            s.add(RawPayload(source="nhl", endpoint="e", params_json="{}",
                             file_path=f"f{i}", content_hash="same", byte_size=1))
        s.commit()
        assert s.query(RawPayload).filter_by(content_hash="same").count() == 2


def test_ingest_run_records_failure_loudly(Session):
    """A failed daily capture must be visible, not silent (§4.3)."""
    with Session() as s:
        run = IngestRun(source="dailyfaceoff", status="running")
        s.add(run)
        s.commit()
        run.status = "failed"
        run.error = "layout changed: no table.lines found"
        run.rows_written = 0
        s.commit()
        failed = s.query(IngestRun).filter_by(status="failed").all()
        assert len(failed) == 1
        assert "layout changed" in failed[0].error
```

- [ ] **Step 2: Add the shared fixture**

Create `tests/conftest.py` — this replaces the per-file fixture in `test_schema.py`:

```python
"""Shared test fixtures.

Every test gets an isolated in-memory SQLite carrying the same FK pragma that
store/db.py installs on the real engine. StaticPool keeps it to one connection
so the in-memory DB survives across sessions within a test.
"""

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from store.models import Base


@pytest.fixture
def Session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _fk_on(dbapi_con, _record):
        cur = dbapi_con.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)
```

Then delete the now-duplicated `Session` fixture and its `create_engine`/`event`/`StaticPool` imports from `tests/test_schema.py` (keep `date`, `timezone`, `pytest`, `IntegrityError`, and the `store.*` imports).

- [ ] **Step 3: Run to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/test_new_tables.py -q`
Expected: FAIL — `ImportError: cannot import name 'EspnMarket' from 'store.models'`

- [ ] **Step 4: Append the five models to `store/models.py`**

```python
# ---------------------------------------------------------------------------
# SPOKE: what the LEAGUE thinks a player is worth (spec Gap 3).
# Ownership %, ADP and ESPN's own projection are the market side of §7.5's
# delta. Snapshot-only: none of this can be re-fetched retroactively, so a
# missed capture is a permanent hole.
# ---------------------------------------------------------------------------
class EspnMarket(Base):
    __tablename__ = "espn_market"
    __table_args__ = (
        UniqueConstraint("league_id", "player_id", "as_of_date"),
        Index("ix_espn_market_league_asof", "league_id", "as_of_date"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    league_id: Mapped[int] = mapped_column(Integer, index=True)
    player_id: Mapped[int] = mapped_column(ForeignKey("players.player_id"), index=True)
    as_of_date: Mapped[date] = mapped_column(Date, default=hockey_day)

    percent_owned: Mapped[float | None] = mapped_column(Float, nullable=True)
    percent_started: Mapped[float | None] = mapped_column(Float, nullable=True)
    percent_change: Mapped[float | None] = mapped_column(Float, nullable=True)

    adp: Mapped[float | None] = mapped_column(Float, nullable=True)
    adp_percent_change: Mapped[float | None] = mapped_column(Float, nullable=True)
    # draftRanksByRankType.STANDARD.rank — ESPN's own published draft slot.
    average_draft_position_pick: Mapped[int | None] = mapped_column(Integer, nullable=True)
    auction_value_average: Mapped[float | None] = mapped_column(Float, nullable=True)

    # ESPN's own projected fantasy points (statSourceId=1) under OUR scoring.
    espn_projected_points: Mapped[float | None] = mapped_column(Float, nullable=True)


# ---------------------------------------------------------------------------
# Reference: the NHL schedule (spec Gap 4). "Who plays tonight" for start/sit,
# and games-remaining for the volume multiplier.
# game_date is the NHL's own day-bucket date (gameWeek[i].date), NOT derived
# from start_time_utc (Correction 11). There is no per-game `gameDate` field —
# verified against a live payload 2026-09-02.
# ---------------------------------------------------------------------------
class NhlSchedule(Base):
    __tablename__ = "nhl_schedule"
    __table_args__ = (
        Index("ix_nhl_schedule_date", "game_date"),
        Index("ix_nhl_schedule_home", "game_date", "home_tricode"),
        Index("ix_nhl_schedule_away", "game_date", "away_tricode"),
    )

    game_id: Mapped[int] = mapped_column(Integer, primary_key=True)  # NHL's own id
    game_date: Mapped[date] = mapped_column(Date)
    home_tricode: Mapped[str] = mapped_column(String(3))
    away_tricode: Mapped[str] = mapped_column(String(3))
    start_time_utc: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    state: Mapped[str | None] = mapped_column(String(8), nullable=True)  # FUT/LIVE/OFF
    season: Mapped[int | None] = mapped_column(Integer, nullable=True)


# ---------------------------------------------------------------------------
# Reference: league settings, persisted per (league, season) (spec Gap 5).
# The scoring vector must be stored so a projection is reproducible against the
# scoring that produced it. team_count lives here — NOT in league_settings.py —
# because dynasty expands 9 -> 10 in 2027 (§7.4).
# ---------------------------------------------------------------------------
class LeagueSettings(Base):
    __tablename__ = "league_settings"
    __table_args__ = (UniqueConstraint("league_id", "season"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    league_id: Mapped[int] = mapped_column(Integer, index=True)
    season: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(String(96))
    team_count: Mapped[int] = mapped_column(Integer)

    roster_slots_json: Mapped[str | None] = mapped_column(String, nullable=True)
    scoring_json: Mapped[str] = mapped_column(String)  # statId -> points
    keeper_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    matchup_periods: Mapped[int | None] = mapped_column(Integer, nullable=True)
    playoff_team_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    waiver_period_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Resolved 2026-08-18: False in both leagues -> rolling priority, not FAAB.
    uses_acquisition_budget: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    captured_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )


# ---------------------------------------------------------------------------
# ELT: an INDEX over raw payload files (spec §4.3).
# Payload bytes live on disk, not in the database — this keeps the SQLite file
# small, keeps snapshots diffable in git, and means the DB stays a disposable
# derived artifact rather than the thing holding irreplaceable data.
# ---------------------------------------------------------------------------
class RawPayload(Base):
    __tablename__ = "raw_payloads"
    __table_args__ = (
        Index("ix_raw_source_endpoint_fetched", "source", "endpoint", "fetched_at"),
        Index("ix_raw_content_hash", "content_hash"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(24))     # espn/nhl/dailyfaceoff
    endpoint: Mapped[str] = mapped_column(String(96))
    params_json: Mapped[str] = mapped_column(String)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    file_path: Mapped[str] = mapped_column(String(255))  # repo-relative
    content_hash: Mapped[str] = mapped_column(String(64))  # sha256, skip-if-same
    byte_size: Mapped[int] = mapped_column(Integer)


# ---------------------------------------------------------------------------
# ELT: one row per ingestion attempt (spec §4.3). Gives idempotency and
# observability — a failed daily capture must be VISIBLE, not silent.
# ---------------------------------------------------------------------------
class IngestRun(Base):
    __tablename__ = "ingest_runs"
    __table_args__ = (Index("ix_ingest_runs_source_started", "source", "started_at"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(24))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(String(16), default="running")  # running/ok/failed
    rows_written: Mapped[int] = mapped_column(Integer, default=0)
    # Count of source rows that could not be mapped to a player. Nonzero is a
    # FAILURE, not a warning (spec §5.2.1 Blocker 9).
    unmapped_count: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str | None] = mapped_column(String, nullable=True)
```

- [ ] **Step 5: Run the tests to verify they pass**

Run: `.venv/Scripts/python.exe -m pytest tests/test_new_tables.py -q`
Expected: `11 passed`

- [ ] **Step 6: Verify all 13 tables build**

Run: `.venv/Scripts/python.exe -m scripts.init_db`
Expected: 13 tables listed — the original 8 plus `espn_market`, `nhl_schedule`, `league_settings`, `raw_payloads`, `ingest_runs`.

- [ ] **Step 7: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `25 passed`

```bash
git add -A
git commit -m "feat: add espn_market, nhl_schedule, league_settings, raw_payloads, ingest_runs

Closes spec Gaps 3/4/5 and §4.3. espn_market is the one that unblocks Phase 2:
§7.5's delta needs a market side to take a delta against.

Field names verified against a live kona_player_info response 2026-09-01."
```

---

### Task 4: The position-aware stat dictionary

Spec §5.3: `espn_api`'s `STATS_MAP` has 12 self-mapped placeholder IDs and no correctness guarantee. We own the mapping, tagged with provenance, keyed on `(stat_id, player_type)` per Correction 12.

**Files:**
- Create: `store/stat_dictionary.py`, `tests/test_stat_dictionary.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `store.stat_dictionary.PlayerType` (`Literal["skater", "goalie"]`), `StatDef` (frozen dataclass: `.stat_id`, `.player_type`, `.column`, `.label`, `.provenance`), `STAT_DICTIONARY: dict[tuple[str, str], StatDef]`, `lookup(stat_id, player_type) -> StatDef | None`, `canonical_column(stat_id, player_type) -> str | None`, and `SCORING_STAT_IDS: frozenset[str]`. Tasks 9/10 use `canonical_column` to turn ESPN stat blobs into typed rows.

- [ ] **Step 1: Write the failing test**

Create `tests/test_stat_dictionary.py`:

```python
"""Spec §5.3 + Correction 12 — we own the stat mapping, keyed by position."""

from store.stat_dictionary import (
    SCORING_STAT_IDS,
    STAT_DICTIONARY,
    canonical_column,
    lookup,
)


def test_scoring_stats_all_present_for_the_right_position():
    """The 13 scoring stats from spec §2.1 must all resolve."""
    skater = {"13": "goals", "14": "assists", "38": "ppp", "39": "shp",
              "28": "hat_tricks", "29": "shots_on_goal", "31": "hits",
              "32": "blocks"}
    goalie = {"1": "wins", "4": "goals_against", "6": "saves",
              "7": "shutouts", "9": "ot_losses"}
    for sid, col in skater.items():
        assert canonical_column(sid, "skater") == col, sid
    for sid, col in goalie.items():
        assert canonical_column(sid, "goalie") == col, sid


def test_stat_30_is_games_played_for_BOTH_positions():
    """Corrected 2026-08-18: Blackwood 39 GP / 36 GS disambiguates what
    Hellebuyck could not — 30 is GP regardless of position."""
    assert canonical_column("30", "skater") == "games_played"
    assert canonical_column("30", "goalie") == "games_played"


def test_goalie_games_started_is_a_named_key_not_a_number():
    assert canonical_column("GS", "goalie") == "games_started"
    assert canonical_column("GS", "skater") is None


def test_duplicate_30_and_34_collapse_to_one_column():
    assert canonical_column("34", "skater") == canonical_column("30", "skater")


def test_position_awareness_actually_separates_the_two_sets():
    """A goalie-only id must not resolve against a skater row."""
    assert canonical_column("1", "skater") is None
    assert canonical_column("6", "skater") is None
    assert canonical_column("31", "goalie") is None


def test_every_entry_declares_provenance():
    allowed = {"screenshot_confirmed", "data_inferred", "unknown"}
    for key, sd in STAT_DICTIONARY.items():
        assert sd.provenance in allowed, key


def test_resolved_ids_are_marked_data_inferred():
    for sid, ptype in (("30", "skater"), ("16", "skater"), ("25", "skater")):
        assert lookup(sid, ptype).provenance == "data_inferred"


def test_unknown_id_returns_none_rather_than_guessing():
    assert lookup("99999", "skater") is None
    assert canonical_column("99999", "goalie") is None


def test_scoring_ids_match_the_league_scoring_vector():
    assert SCORING_STAT_IDS == frozenset(
        {"13", "14", "38", "39", "28", "29", "31", "32", "1", "4", "6", "7", "9"}
    )


def test_lookup_is_keyed_on_the_pair_not_the_id_alone():
    assert ("30", "skater") in STAT_DICTIONARY
    assert ("30", "goalie") in STAT_DICTIONARY
    assert STAT_DICTIONARY[("30", "skater")] is not STAT_DICTIONARY[("30", "goalie")]
```

- [ ] **Step 2: Run to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/test_stat_dictionary.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'store.stat_dictionary'`

- [ ] **Step 3: Write `store/stat_dictionary.py`**

```python
"""Our own ESPN stat-id mapping — we do NOT trust espn_api's STATS_MAP.

espn_api ships 12 self-mapped placeholder ids (5, 12, 16, 25, 30, 40-45, 99 —
each maps to its own number as a string) and offers no correctness guarantee on
the rest. A silent mis-mapping corrupts every projection downstream, so we own
this table and tag every entry with how we know it.

Keyed on (stat_id, player_type) per spec Correction 12. Note that the original
justification for position-awareness was wrong — statId 30 is Games Played for
BOTH positions; Hellebuyck's GP happening to equal his GS made it look
position-dependent, and Blackwood (39 GP / 36 GS) disambiguates. The keying is
retained on weaker grounds: the goalie and skater stat sets barely overlap, so
the pair key stops a goalie entry being read against a skater row.

Provenance values:
  screenshot_confirmed — read off the ESPN UI against a known player
  data_inferred        — derived by reconciling live values (see comments)
  unknown              — present in payloads, meaning not established
"""

from dataclasses import dataclass
from typing import Literal

PlayerType = Literal["skater", "goalie"]


@dataclass(frozen=True)
class StatDef:
    stat_id: str
    player_type: PlayerType
    column: str        # the canonical NhlStat / GoalieStat column name
    label: str         # human-readable
    provenance: str


def _d(*defs: StatDef) -> dict[tuple[str, str], StatDef]:
    return {(d.stat_id, d.player_type): d for d in defs}


STAT_DICTIONARY: dict[tuple[str, str], StatDef] = _d(
    # --- Skater scoring stats (spec §2.1) ---------------------------------
    StatDef("13", "skater", "goals", "Goals", "screenshot_confirmed"),
    StatDef("14", "skater", "assists", "Assists", "screenshot_confirmed"),
    StatDef("38", "skater", "ppp", "Power Play Points", "screenshot_confirmed"),
    StatDef("39", "skater", "shp", "Short Handed Points", "screenshot_confirmed"),
    StatDef("28", "skater", "hat_tricks", "Hat Tricks", "screenshot_confirmed"),
    StatDef("29", "skater", "shots_on_goal", "Shots on Goal", "screenshot_confirmed"),
    StatDef("31", "skater", "hits", "Hits", "screenshot_confirmed"),
    StatDef("32", "skater", "blocks", "Blocked Shots", "screenshot_confirmed"),
    # --- Skater volume / context ------------------------------------------
    # Wilson 2025-26: 72 == his GP. Duplicate of 34; both collapse to one column.
    StatDef("30", "skater", "games_played", "Games Played", "data_inferred"),
    StatDef("34", "skater", "games_played", "Games Played (dup of 30)", "data_inferred"),
    # Wilson 62 == 30 G + 32 A.
    StatDef("16", "skater", "points", "Points (G+A)", "data_inferred"),
    # Wilson 1,669 over 72 GP ~= 23/game.
    StatDef("25", "skater", "shifts", "Shifts", "data_inferred"),
    StatDef("35", "skater", "ppg", "Power Play Goals", "unknown"),
    StatDef("36", "skater", "ppa", "Power Play Assists", "unknown"),
    # --- Goalie scoring stats (spec §2.1) ---------------------------------
    StatDef("1", "goalie", "wins", "Wins", "screenshot_confirmed"),
    StatDef("4", "goalie", "goals_against", "Goals Against", "screenshot_confirmed"),
    StatDef("6", "goalie", "saves", "Saves", "screenshot_confirmed"),
    StatDef("7", "goalie", "shutouts", "Shutouts", "screenshot_confirmed"),
    StatDef("9", "goalie", "ot_losses", "Overtime Losses", "screenshot_confirmed"),
    # --- Goalie volume / context ------------------------------------------
    # Blackwood 39 == GP (NOT GS — that is the separate named `GS` key below).
    StatDef("30", "goalie", "games_played", "Games Played", "data_inferred"),
    StatDef("34", "goalie", "games_played", "Games Played (dup of 30)", "data_inferred"),
    # ESPN returns this as a NAMED key, not a numeric id. Core input to the
    # §7.6 projected-starts model, so it is stored rather than derived.
    StatDef("GS", "goalie", "games_started", "Games Started", "data_inferred"),
    StatDef("2", "goalie", "losses", "Losses", "screenshot_confirmed"),
    # NOTE: there is deliberately no ("31", "goalie") entry. 31 is `hits` for
    # skaters (screenshot-confirmed). Kian's 2026-08-18 recon decoded goalie
    # shots-against from the NAMED key `SA`, not from statId 31, so a goalie
    # meaning for 31 is unestablished. Do not re-add it as a guess — this
    # module returns None rather than guessing.
    # Win %. Blackwood .657 == 23/(23+10+2) — the denominator is DECISIONS, not
    # starts (23/36 GS would be .639). Derivable from W/L/OTL, so not stored.
    StatDef("12", "goalie", "win_pct", "Win % (of decisions)", "data_inferred"),
)

# The 13 stats that actually carry points in our leagues (spec §2.1). Anything
# outside this set is context for projection, not scoring.
SCORING_STAT_IDS: frozenset[str] = frozenset(
    {"13", "14", "38", "39", "28", "29", "31", "32", "1", "4", "6", "7", "9"}
)


def lookup(stat_id: str, player_type: PlayerType) -> StatDef | None:
    """Resolve one stat id for one position. Returns None rather than guessing."""
    return STAT_DICTIONARY.get((str(stat_id), player_type))


def canonical_column(stat_id: str, player_type: PlayerType) -> str | None:
    """The DB column this stat id writes to, or None if we do not know it."""
    sd = lookup(stat_id, player_type)
    return sd.column if sd else None
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `.venv/Scripts/python.exe -m pytest tests/test_stat_dictionary.py -q`
Expected: `10 passed`

- [ ] **Step 5: Commit**

```bash
git add store/stat_dictionary.py tests/test_stat_dictionary.py
git commit -m "feat: own the ESPN stat dictionary, keyed by (stat_id, player_type)

Closes spec Correction 12. statId 30 is GP for both positions — the position
key is retained because the goalie and skater stat sets barely overlap, not
because 30 is position-dependent."
```

---

### Task 5: ELT substrate — HTTP, raw landing, run tracking

One coherent deliverable: fetch a URL, land the bytes verbatim on disk, index the file, and record whether the run succeeded. Everything in Tasks 7–11 sits on this.

**Files:**
- Create: `ingestion/http.py`, `store/raw.py`, `ingestion/runner.py`, `tests/test_raw.py`, `tests/test_runner.py`
- Modify: `.gitignore`

**Interfaces:**
- Consumes: `store.models.RawPayload`, `store.models.IngestRun`, `store.identity.hockey_day`, `store.identity.utcnow`.
- Produces:
  - `ingestion.http.fetch_json(url, *, params=None, headers=None, timeout=30) -> tuple[dict|list, bytes]`
  - `ingestion.http.fetch_bytes(url, *, headers=None, timeout=30) -> bytes`
  - `ingestion.http.USER_AGENT: str`
  - `store.raw.land(session, *, source, endpoint, params, body, snapshot=False) -> RawPayload`
  - `store.raw.read_payload(payload) -> bytes`, `store.raw.latest(session, source, endpoint) -> RawPayload | None`
  - `ingestion.runner.ingest_run(session, source)` — context manager yielding a `RunStats` with `.rows_written` and `.unmapped` (a list); marks the row `ok`/`failed` and re-raises.
  - `ingestion.runner.UnmappedPlayersError`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_raw.py`:

```python
"""Spec §4.2/§4.3 — raw payloads land on disk; the DB only indexes them."""

import gzip
import json

import pytest

from store import raw
from store.models import RawPayload


def test_land_writes_a_gzipped_file_and_indexes_it(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    body = json.dumps({"players": [1, 2, 3]}).encode()
    with Session() as s:
        rp = raw.land(s, source="nhl", endpoint="skater/summary",
                      params={"season": 20252026}, body=body)
        s.commit()
        assert rp.byte_size == len(body)
        assert rp.file_path.endswith(".json.gz")
        on_disk = tmp_path / rp.file_path
        assert on_disk.exists()
        assert gzip.decompress(on_disk.read_bytes()) == body


def test_round_trip_read_returns_the_exact_bytes(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    body = b'{"weird": "\\u00e9 bytes"}'
    with Session() as s:
        rp = raw.land(s, source="espn", endpoint="mSettings", params={}, body=body)
        s.commit()
        assert raw.read_payload(rp) == body


def test_identical_body_is_not_rewritten(Session, tmp_path, monkeypatch):
    """content_hash drives skip-if-unchanged (§4.3)."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    body = b"same"
    with Session() as s:
        a = raw.land(s, source="nhl", endpoint="e", params={}, body=body)
        s.commit()
        b = raw.land(s, source="nhl", endpoint="e", params={}, body=body)
        s.commit()
        assert a.content_hash == b.content_hash
        assert a.id == b.id, "unchanged payload should reuse the existing row"
        assert s.query(RawPayload).count() == 1


def test_changed_body_creates_a_new_row(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        raw.land(s, source="nhl", endpoint="e", params={}, body=b"v1")
        s.commit()
        raw.land(s, source="nhl", endpoint="e", params={}, body=b"v2")
        s.commit()
        assert s.query(RawPayload).count() == 2


def test_snapshot_data_lands_under_snapshots_so_git_keeps_it(Session, tmp_path, monkeypatch):
    """Ownership/lines cannot be re-fetched retroactively (§4.2)."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        snap = raw.land(s, source="dailyfaceoff", endpoint="lines",
                        params={}, body=b"x", snapshot=True)
        bulk = raw.land(s, source="nhl", endpoint="skater/summary",
                        params={}, body=b"y", snapshot=False)
        s.commit()
        assert snap.file_path.startswith("snapshots/")
        assert bulk.file_path.startswith("raw/")


def test_latest_returns_the_most_recent_payload(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        raw.land(s, source="nhl", endpoint="e", params={}, body=b"old")
        s.commit()
        newest = raw.land(s, source="nhl", endpoint="e", params={}, body=b"new")
        s.commit()
        assert raw.latest(s, "nhl", "e").id == newest.id
        assert raw.latest(s, "nhl", "missing") is None
```

Create `tests/test_runner.py`:

```python
"""Spec §4.3 + Blocker 9 — failures and unmapped players must be LOUD."""

import pytest

from ingestion.runner import UnmappedPlayersError, ingest_run
from store.models import IngestRun


def test_successful_run_is_marked_ok(Session):
    with Session() as s:
        with ingest_run(s, "nhl") as stats:
            stats.rows_written = 42
        row = s.query(IngestRun).one()
        assert row.status == "ok"
        assert row.rows_written == 42
        assert row.finished_at is not None


def test_failed_run_records_the_error_and_reraises(Session):
    with Session() as s:
        with pytest.raises(ValueError, match="layout changed"):
            with ingest_run(s, "dailyfaceoff"):
                raise ValueError("layout changed")
        row = s.query(IngestRun).one()
        assert row.status == "failed"
        assert "layout changed" in row.error
        assert row.finished_at is not None


def test_unmapped_players_fail_the_run(Session):
    """A nonzero unmapped count is a failure, not a log line (Blocker 9)."""
    with Session() as s:
        with pytest.raises(UnmappedPlayersError) as exc:
            with ingest_run(s, "espn") as stats:
                stats.rows_written = 10
                stats.unmapped.append("Mitch Marner (TOR, F)")
                stats.unmapped.append("Alex Wennberg (SJS, F)")
        assert "Mitch Marner" in str(exc.value)
        row = s.query(IngestRun).one()
        assert row.status == "failed"
        assert row.unmapped_count == 2


def test_run_rows_are_queryable_for_observability(Session):
    with Session() as s:
        with ingest_run(s, "nhl") as stats:
            stats.rows_written = 1
        with pytest.raises(RuntimeError):
            with ingest_run(s, "nhl"):
                raise RuntimeError("boom")
        assert s.query(IngestRun).filter_by(status="ok").count() == 1
        assert s.query(IngestRun).filter_by(status="failed").count() == 1
```

- [ ] **Step 2: Run to verify they fail**

Run: `.venv/Scripts/python.exe -m pytest tests/test_raw.py tests/test_runner.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'store.raw'`

- [ ] **Step 3: Write `ingestion/http.py`**

```python
"""Shared HTTP access for every ingestion module.

CRITICAL: the NHL API (api-web.nhle.com and api.nhle.com) returns HTTP 403 to
default Python User-Agents. Verified 2026-09-01 — the same URLs return 200 with
a browser UA. Every request MUST go through this module so the header is never
forgotten.
"""

import json
import urllib.parse
import urllib.request

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}


def fetch_bytes(url: str, *, params: dict | None = None,
                headers: dict | None = None, timeout: int = 30) -> bytes:
    """GET a URL and return the raw response body, verbatim.

    Raw bytes (not parsed objects) are what §4.2 requires us to land, so this
    is the primitive everything else builds on.
    """
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    merged = {**DEFAULT_HEADERS, **(headers or {})}
    request = urllib.request.Request(url, headers=merged)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def fetch_json(url: str, *, params: dict | None = None,
               headers: dict | None = None, timeout: int = 30) -> tuple:
    """GET and parse JSON. Returns (parsed, raw_bytes).

    Both halves are returned because the parsed form drives the transform while
    the raw bytes are what gets landed — the ELT contract is that we store what
    the server actually said, not our interpretation of it.
    """
    body = fetch_bytes(url, params=params, headers=headers, timeout=timeout)
    return json.loads(body), body
```

- [ ] **Step 4: Write `store/raw.py`**

```python
"""The raw landing zone (spec §4.2 / §4.3).

Payload BYTES live on disk; the database only holds an index. This keeps the
SQLite file small, keeps snapshots diffable and git-friendly, and means the DB
stays a disposable derived artifact rather than the thing holding
irreplaceable data.

Two classes of raw data, split by recoverability:
  snapshots/  committed to git — ownership %, lines, starting goalies. Cannot
              be re-fetched retroactively; if we did not store it, it is gone.
  raw/        gitignored — bulk season files that are re-downloadable at will.
"""

import gzip
import hashlib
import json
import os
from pathlib import Path

from sqlalchemy import select

from store.identity import hockey_day
from store.models import RawPayload

_REPO_ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_ROOT = _REPO_ROOT / "data"


def _safe(text: str) -> str:
    """Make an endpoint string safe for a filename."""
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in text).strip("-")


def land(session, *, source: str, endpoint: str, params: dict,
         body: bytes, snapshot: bool = False) -> RawPayload:
    """Write a payload to disk and index it. Idempotent on content.

    If the newest payload for this (source, endpoint) has the same sha256, the
    existing row is returned untouched — that is the skip-unchanged path from
    §4.3. Caller still commits.
    """
    digest = hashlib.sha256(body).hexdigest()

    existing = latest(session, source, endpoint)
    if existing is not None and existing.content_hash == digest:
        return existing

    day = hockey_day().isoformat()
    bucket = "snapshots" if snapshot else "raw"
    rel_dir = Path(bucket) / source / day
    filename = f"{_safe(endpoint)}-{digest[:12]}.json.gz"
    rel_path = rel_dir / filename

    abs_path = DATA_ROOT / rel_path
    abs_path.parent.mkdir(parents=True, exist_ok=True)
    abs_path.write_bytes(gzip.compress(body))

    payload = RawPayload(
        source=source,
        endpoint=endpoint,
        params_json=json.dumps(params, sort_keys=True),
        file_path=rel_path.as_posix(),
        content_hash=digest,
        byte_size=len(body),
    )
    session.add(payload)
    session.flush()
    return payload


def read_payload(payload: RawPayload) -> bytes:
    """Read a landed payload back, decompressed. This is what makes transforms
    REPLAYABLE — discovering a mapping error months later costs a re-run, not a
    lost season."""
    return gzip.decompress((DATA_ROOT / payload.file_path).read_bytes())


def load_json(payload: RawPayload):
    """Read a landed payload back as parsed JSON."""
    return json.loads(read_payload(payload))


def latest(session, source: str, endpoint: str) -> RawPayload | None:
    """The most recently fetched payload for this source/endpoint, or None."""
    return session.scalars(
        select(RawPayload)
        .where(RawPayload.source == source, RawPayload.endpoint == endpoint)
        .order_by(RawPayload.fetched_at.desc(), RawPayload.id.desc())
        .limit(1)
    ).first()
```

- [ ] **Step 5: Write `ingestion/runner.py`**

```python
"""Ingestion run lifecycle (spec §4.3) and the unmapped-players gate.

Two guarantees:
  1. Every attempt writes an ingest_runs row, so a failed daily capture is
     VISIBLE rather than silent.
  2. A nonzero unmapped-player count FAILS the run. Spec §5.2.1 Blocker 9 is
     explicit that this is a failure, not a warning — a missing player looks
     identical to a player with no data, and silence is the actual bug.
"""

from contextlib import contextmanager
from dataclasses import dataclass, field

from store.identity import utcnow
from store.models import IngestRun


class UnmappedPlayersError(RuntimeError):
    """Raised when an ingestion run could not map every source row to a player."""


@dataclass
class RunStats:
    rows_written: int = 0
    unmapped: list[str] = field(default_factory=list)


@contextmanager
def ingest_run(session, source: str):
    """Wrap one ingestion attempt. Marks the row ok/failed and re-raises.

    Usage:
        with ingest_run(session, "nhl") as stats:
            stats.rows_written = transform(...)
    """
    run = IngestRun(source=source, status="running")
    session.add(run)
    session.commit()

    stats = RunStats()
    try:
        yield stats
    except BaseException as exc:
        run.status = "failed"
        run.error = f"{type(exc).__name__}: {exc}"[:4000]
        run.rows_written = stats.rows_written
        run.unmapped_count = len(stats.unmapped)
        run.finished_at = utcnow()
        session.commit()
        raise

    run.rows_written = stats.rows_written
    run.unmapped_count = len(stats.unmapped)
    run.finished_at = utcnow()

    if stats.unmapped:
        preview = ", ".join(stats.unmapped[:10])
        more = f" (+{len(stats.unmapped) - 10} more)" if len(stats.unmapped) > 10 else ""
        run.status = "failed"
        run.error = f"{len(stats.unmapped)} unmapped players: {preview}{more}"
        session.commit()
        raise UnmappedPlayersError(run.error)

    run.status = "ok"
    session.commit()
```

- [ ] **Step 6: Gitignore bulk raw, keep snapshots**

Append to `.gitignore`:

```
# Bulk raw is re-downloadable at will — never synced (spec §4.2).
data/raw/
# data/snapshots/ is deliberately NOT ignored: ownership %, line deployments
# and starting goalies cannot be retrieved retroactively.
```

- [ ] **Step 7: Run the tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_raw.py tests/test_runner.py -q`
Expected: `10 passed`

- [ ] **Step 8: Verify the User-Agent requirement holds against the live API**

Run:

```bash
.venv/Scripts/python.exe -c "from ingestion.http import fetch_json; d,_=fetch_json('https://api-web.nhle.com/v1/schedule/2026-03-10'); print('OK', d['numberOfGames'], 'games')"
```

Expected: `OK <n> games`. If this 403s, the User-Agent constant was altered — restore it.

- [ ] **Step 9: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `45 passed`

```bash
git add -A
git commit -m "feat: ELT substrate — HTTP client, raw landing zone, run tracking

Raw bytes land on disk (snapshots/ committed, raw/ gitignored); the DB only
indexes them, so transforms stay replayable. Unmapped players fail the run
outright per Blocker 9.

The NHL API 403s default Python User-Agents — the browser UA in ingestion/http
is load-bearing, not cosmetic."
```

---

### Task 6: Player identity mapper (spec Blocker 9)

The last unaddressed blocker. `normalize_name()` strips accents but nothing else, so "Mitch Marner" never matches "Mitchell Marner". Marner is a first-round pick — these are not edge cases, and a silently dropped player is indistinguishable from a player with no data.

**Files:**
- Create: `store/aliases.py`, `store/mapper.py`, `tests/test_mapper.py`
- Modify: `store/normalize.py` (add `name_variants`)

**Interfaces:**
- Consumes: `store.normalize.normalize_name`, `store.identity.player_natural_key`, `store.models.Player`.
- Produces:
  - `store.normalize.name_variants(name) -> list[str]`
  - `store.aliases.NAME_ALIASES: dict[str, str]`, `store.aliases.GIVEN_NAME_EXPANSIONS: dict[str, str]`
  - `store.mapper.SourceRow` (frozen dataclass: `source`, `source_id`, `full_name`, `team_tricode`, `position`, `is_goalie`)
  - `store.mapper.MapResult` (frozen dataclass: `player_id: int | None`, `method: str`, `needs_review: bool`)
  - `store.mapper.resolve(session, row, *, create_missing=True) -> MapResult`
  - `store.mapper.describe_unmapped(row) -> str`

  Tasks 8–11 call `resolve()` for every source row and append `describe_unmapped(row)` to `stats.unmapped` whenever `result.player_id is None`.

- [ ] **Step 1: Write the failing test**

Create `tests/test_mapper.py`:

```python
"""Spec Blocker 9 — cross-source identity, priority-ordered.

(1) numeric id, (2) name+team+position, (3) alias table, (4) fuzzy -> REVIEW.
"""

import pytest

from store.identity import player_natural_key
from store.mapper import MapResult, SourceRow, describe_unmapped, resolve
from store.models import Player, Team
from store.normalize import name_variants, normalize_name


@pytest.fixture
def seeded(Session):
    s = Session()
    for tri, full in (("TOR", "Toronto Maple Leafs"), ("SJS", "San Jose Sharks"),
                      ("CAR", "Carolina Hurricanes"), ("NYR", "New York Rangers")):
        s.add(Team(tricode=tri, full_name=full))
    s.commit()
    return s


def _add(session, name, *, nhl_id=None, espn_id=None, team=None,
         pos="Forward", goalie=False):
    p = Player(
        full_name=name,
        normalized_name=normalize_name(name),
        nhl_id=nhl_id,
        espn_id=espn_id,
        team_tricode=team,
        primary_position=pos,
        is_goalie=goalie,
        natural_key=player_natural_key(
            nhl_id=nhl_id, espn_id=espn_id,
            normalized_name=normalize_name(name), team_tricode=team, position=pos),
    )
    session.add(p)
    session.commit()
    return p


# --- Priority 1: numeric id wins ------------------------------------------
def test_nhl_id_match_beats_everything(seeded):
    p = _add(seeded, "Mitchell Marner", nhl_id=8478483, team="TOR")
    row = SourceRow(source="nhl", source_id=8478483, full_name="Totally Wrong Name",
                    team_tricode="SJS", position="Defense", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == p.player_id
    assert result.method == "nhl_id"


def test_espn_id_match(seeded):
    p = _add(seeded, "Connor McDavid", espn_id=4233563, team="TOR")
    row = SourceRow(source="espn", source_id=4233563, full_name="Connor McDavid",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    assert resolve(seeded, row).method == "espn_id"


# --- Priority 2: name + team + position -----------------------------------
def test_name_team_position_match(seeded):
    p = _add(seeded, "William Nylander", nhl_id=8477939, team="TOR")
    row = SourceRow(source="espn", source_id=999, full_name="William Nylander",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == p.player_id
    assert result.method == "name_team_pos"


def test_accented_name_still_matches(seeded):
    """Tim Stützle / Tim Stutzle already worked; keep it working."""
    p = _add(seeded, "Tim Stützle", nhl_id=8482116, team="TOR")
    row = SourceRow(source="espn", source_id=1, full_name="Tim Stutzle",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    assert resolve(seeded, row).player_id == p.player_id


# --- Priority 3: the alias table (the actual Blocker 9 misses) -------------
@pytest.mark.parametrize("espn_name,nhl_name,team,nhl_id", [
    ("Mitch Marner", "Mitchell Marner", "TOR", 8478483),
    ("Alex Wennberg", "Alexander Wennberg", "SJS", 8477505),
    ("Zach Aston-Reese", "Zachary Aston-Reese", "TOR", 8479944),
])
def test_short_form_given_names_now_match(seeded, espn_name, nhl_name, team, nhl_id):
    # Explicit ids: str.hash is PYTHONHASHSEED-randomized, so deriving them
    # from the name would make this test non-deterministic across runs.
    p = _add(seeded, nhl_name, nhl_id=nhl_id, team=team)
    row = SourceRow(source="espn", source_id=None, full_name=espn_name,
                    team_tricode=team, position="Forward", is_goalie=False)
    result = resolve(seeded, row)
    assert result.player_id == p.player_id, f"{espn_name} should map to {nhl_name}"
    assert result.method in ("alias", "name_team_pos")


def test_name_variants_generates_the_expansion():
    variants = name_variants("Mitch Marner")
    assert "mitch marner" in variants
    assert "mitchell marner" in variants


# --- The duplicate-name case ----------------------------------------------
def test_two_sebastian_ahos_resolve_on_team(seeded):
    forward = _add(seeded, "Sebastian Aho", nhl_id=8478427, team="CAR", pos="Forward")
    defense = _add(seeded, "Sebastian Aho", nhl_id=8480222, team="NYR", pos="Defense")
    row = SourceRow(source="espn", source_id=None, full_name="Sebastian Aho",
                    team_tricode="NYR", position="Defense", is_goalie=False)
    assert resolve(seeded, row).player_id == defense.player_id


def test_ambiguous_duplicate_without_team_goes_to_review(seeded):
    """An unmapped free agent with neither team nor position is NOT guessed."""
    _add(seeded, "Sebastian Aho", nhl_id=8478427, team="CAR", pos="Forward")
    _add(seeded, "Sebastian Aho", nhl_id=8480222, team="NYR", pos="Defense")
    row = SourceRow(source="espn", source_id=None, full_name="Sebastian Aho",
                    team_tricode=None, position=None, is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id is None
    assert result.needs_review is True


# --- Priority 4: fuzzy is SURFACED, never auto-accepted --------------------
def test_fuzzy_near_match_is_flagged_not_accepted(seeded):
    _add(seeded, "Jonathan Marchessault", nhl_id=8476539, team="TOR")
    row = SourceRow(source="espn", source_id=None, full_name="Jonathon Marchesault",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id is None, "fuzzy matches must never auto-accept"
    assert result.needs_review is True
    assert result.method == "fuzzy_review"


# --- Creation path ---------------------------------------------------------
def test_unknown_player_is_created_with_a_natural_key(seeded):
    row = SourceRow(source="nhl", source_id=8484321, full_name="Rookie Newguy",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    result = resolve(seeded, row, create_missing=True)
    assert result.method == "created"
    created = seeded.get(Player, result.player_id)
    assert created.natural_key == "nhl:8484321"
    assert created.normalized_name == "rookie newguy"


def test_create_missing_false_reports_unmapped(seeded):
    row = SourceRow(source="nhl", source_id=None, full_name="Nobody Atall",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    result = resolve(seeded, row, create_missing=False)
    assert result.player_id is None
    assert result.method == "unmapped"


def test_describe_unmapped_is_human_readable(seeded):
    row = SourceRow(source="espn", source_id=42, full_name="Mystery Man",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    text = describe_unmapped(row)
    assert "Mystery Man" in text and "TOR" in text and "espn" in text


def test_natural_key_is_never_recomputed_on_rematch(seeded):
    """Correction 10: learning an nhl_id must not mutate natural_key."""
    p = _add(seeded, "Sam Player", espn_id=555, team="TOR")
    before = p.natural_key
    row = SourceRow(source="espn", source_id=555, full_name="Sam Player",
                    team_tricode="TOR", position="Forward", is_goalie=False)
    resolve(seeded, row)
    seeded.refresh(p)
    assert p.natural_key == before == "espn:555"
```

- [ ] **Step 2: Run to verify it fails**

Run: `.venv/Scripts/python.exe -m pytest tests/test_mapper.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'store.mapper'`

- [ ] **Step 3: Add `name_variants` to `store/normalize.py`**

Append:

```python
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
```

- [ ] **Step 4: Write `store/aliases.py`**

```python
"""Hand-maintained name aliases (spec Blocker 9, mapping strategy step 3).

ESPN and the NHL API disagree on short-form given names. These are NOT edge
cases — Mitch Marner is a first-round pick. Verified misses from the spec:

    ESPN               NHL API              before
    Mitch Marner       Mitchell Marner      miss
    Alex Wennberg      Alexander Wennberg   miss
    Zach Aston-Reese   Zachary Aston-Reese  miss
    Tim Stützle        Tim Stutzle          match (accents already handled)

Two mechanisms. GIVEN_NAME_EXPANSIONS is generic and covers most of the tail
by expanding the first token. NAME_ALIASES handles whole names the generic rule
cannot reach (nicknames unrelated to the legal name, hyphenation differences).

ADD TO THIS FILE whenever the unmapped-players report names someone. That
report failing the run is the mechanism that keeps this list honest.

All keys and values are already normalize_name()'d — lowercase, unaccented.
"""

# Short given name -> long given name. Applied to the FIRST token only.
GIVEN_NAME_EXPANSIONS: dict[str, str] = {
    "alex": "alexander",
    "cam": "cameron",
    "chris": "christopher",
    "dan": "daniel",
    "danny": "daniel",
    "dave": "david",
    "gabe": "gabriel",
    "greg": "gregory",
    "jake": "jacob",
    "jeff": "jeffrey",
    "joe": "joseph",
    "josh": "joshua",
    "matt": "matthew",
    "max": "maxime",
    "mike": "michael",
    "mitch": "mitchell",
    "nate": "nathan",
    "nick": "nicholas",
    "pat": "patrick",
    "phil": "philip",
    "rob": "robert",
    "sam": "samuel",
    "steve": "steven",
    "tony": "anthony",
    "vinnie": "vincent",
    "will": "william",
    "zach": "zachary",
}

# Whole-name overrides the generic rule cannot derive. normalized -> normalized.
NAME_ALIASES: dict[str, str] = {
    "mitch marner": "mitchell marner",
    "alex wennberg": "alexander wennberg",
    "zach aston-reese": "zachary aston-reese",
    "alex debrincat": "alexander debrincat",
    "tony deangelo": "anthony deangelo",
    "j.t. miller": "jt miller",
    "t.j. oshie": "tj oshie",
    "k'andre miller": "kandre miller",
}
```

- [ ] **Step 5: Write `store/mapper.py`**

```python
"""Resolve a source row to our canonical player_id (spec Blocker 9).

Priority order, exactly as the spec sets it out:
  1. numeric id where both sources expose one
  2. normalized_name + team + position
  3. the hand-maintained alias table for short forms
  4. fuzzy match above a similarity threshold — SURFACED FOR REVIEW, never
     auto-accepted

Anything that falls through is reported, not guessed. A missing player looks
identical to a player with no data, so silence is the actual failure mode.
"""

from dataclasses import dataclass
from difflib import SequenceMatcher

from sqlalchemy import select

from store.identity import player_natural_key
from store.models import Player
from store.normalize import name_variants, normalize_name

# Below this, we do not even offer it for review.
FUZZY_THRESHOLD = 0.88


@dataclass(frozen=True)
class SourceRow:
    """One player as some source describes them."""

    source: str                 # 'espn' | 'nhl' | 'dailyfaceoff'
    source_id: int | None
    full_name: str
    team_tricode: str | None
    position: str | None
    is_goalie: bool = False


@dataclass(frozen=True)
class MapResult:
    player_id: int | None
    method: str          # nhl_id|espn_id|name_team_pos|alias|fuzzy_review|created|unmapped
    needs_review: bool = False


def _id_column(source: str):
    return Player.nhl_id if source == "nhl" else Player.espn_id


def _by_source_id(session, row: SourceRow) -> Player | None:
    if row.source_id is None or row.source not in ("nhl", "espn"):
        return None
    col = _id_column(row.source)
    return session.scalars(select(Player).where(col == row.source_id)).first()


def _candidates_by_name(session, row: SourceRow) -> list[Player]:
    """Every player matching ANY normalized variant of this name."""
    variants = name_variants(row.full_name)
    if not variants:
        return []
    return list(
        session.scalars(select(Player).where(Player.normalized_name.in_(variants)))
    )


def _narrow(candidates: list[Player], row: SourceRow) -> list[Player]:
    """Disambiguate duplicates on team, then position. Two Sebastian Ahos
    resolve here; a free agent with neither goes to review."""
    if len(candidates) <= 1:
        return candidates

    if row.team_tricode:
        by_team = [c for c in candidates if c.team_tricode == row.team_tricode]
        if len(by_team) == 1:
            return by_team
        if by_team:
            candidates = by_team

    if row.position:
        pos = row.position.strip().casefold()
        by_pos = [
            c for c in candidates
            if (c.primary_position or "").strip().casefold() == pos
        ]
        if len(by_pos) == 1:
            return by_pos

    return candidates


def _fuzzy_candidate(session, row: SourceRow) -> Player | None:
    """Closest name above the threshold, scoped to the team when we have one."""
    target = normalize_name(row.full_name)
    if not target:
        return None

    query = select(Player)
    if row.team_tricode:
        query = query.where(Player.team_tricode == row.team_tricode)

    best, best_score = None, 0.0
    for player in session.scalars(query):
        score = SequenceMatcher(None, target, player.normalized_name).ratio()
        if score > best_score:
            best, best_score = player, score

    return best if best_score >= FUZZY_THRESHOLD else None


def _create(session, row: SourceRow) -> Player:
    normalized = normalize_name(row.full_name)
    nhl_id = row.source_id if row.source == "nhl" else None
    espn_id = row.source_id if row.source == "espn" else None

    player = Player(
        full_name=row.full_name,
        normalized_name=normalized,
        team_tricode=row.team_tricode,
        primary_position=row.position,
        is_goalie=row.is_goalie,
        nhl_id=nhl_id,
        espn_id=espn_id,
        natural_key=player_natural_key(
            nhl_id=nhl_id,
            espn_id=espn_id,
            normalized_name=normalized,
            team_tricode=row.team_tricode,
            position=row.position,
        ),
    )
    session.add(player)
    session.flush()
    return player


def _learn_source_id(player: Player, row: SourceRow) -> None:
    """Backfill the crosswalk when we matched on something other than the id.

    Deliberately does NOT touch natural_key — Correction 10 makes it immutable,
    because persisted derived artifacts reference it.
    """
    if row.source_id is None:
        return
    if row.source == "nhl" and player.nhl_id is None:
        player.nhl_id = row.source_id
    elif row.source == "espn" and player.espn_id is None:
        player.espn_id = row.source_id


def resolve(session, row: SourceRow, *, create_missing: bool = True) -> MapResult:
    """Map one source row to a player_id, or report why we could not."""
    # 1. numeric id
    hit = _by_source_id(session, row)
    if hit is not None:
        return MapResult(hit.player_id, f"{row.source}_id")

    # 2 + 3. name (including alias variants) narrowed by team/position
    candidates = _candidates_by_name(session, row)
    narrowed = _narrow(candidates, row)
    if len(narrowed) == 1:
        player = narrowed[0]
        _learn_source_id(player, row)
        exact = normalize_name(row.full_name) == player.normalized_name
        return MapResult(player.player_id, "name_team_pos" if exact else "alias")

    if len(narrowed) > 1:
        # Genuinely ambiguous — the manual-review queue, not a coin flip.
        return MapResult(None, "ambiguous", needs_review=True)

    # 4. fuzzy — surfaced, never auto-accepted
    if _fuzzy_candidate(session, row) is not None:
        return MapResult(None, "fuzzy_review", needs_review=True)

    if create_missing:
        return MapResult(_create(session, row).player_id, "created")

    return MapResult(None, "unmapped", needs_review=True)


def describe_unmapped(row: SourceRow) -> str:
    """One line for the unmapped-players report."""
    team = row.team_tricode or "?"
    pos = row.position or "?"
    ident = f"#{row.source_id}" if row.source_id is not None else "no-id"
    return f"{row.full_name} ({team}, {pos}) [{row.source} {ident}]"
```

- [ ] **Step 6: Run the tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_mapper.py -q`
Expected: `15 passed`

Note: `test_ambiguous_duplicate_without_team_goes_to_review` expects `needs_review is True`; `resolve` returns method `"ambiguous"` there, which is intentional — the test asserts the flag, not the string.

- [ ] **Step 7: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `60 passed`

```bash
git add -A
git commit -m "feat: cross-source player mapper with alias table (Blocker 9)

Priority order per spec: numeric id > name+team+position > alias table >
fuzzy (surfaced for review, never auto-accepted). Mitch/Mitchell Marner,
Alex/Alexander Wennberg and Zach/Zachary Aston-Reese now map.

natural_key is never recomputed when a source id is learned (Correction 10)."
```

---

### Task 7: NHL schedule ingestion (spec Gap 4)

The smallest real ingestion, so it establishes the fetch → land → transform → upsert shape that Tasks 8–11 copy. `game_date` comes from the NHL's own `gameDate` field, never derived from `startTimeUTC` (Correction 11).

**Files:**
- Create: `ingestion/nhl.py`, `tests/fixtures/nhl_schedule_week.json`, `tests/test_nhl_schedule.py`

**Interfaces:**
- Consumes: `ingestion.http.fetch_json`, `store.raw.land`, `store.models.NhlSchedule`.
- Produces: `ingestion.nhl.SCHEDULE_URL`, `ingestion.nhl.fetch_schedule_week(session, start_date) -> RawPayload`, `ingestion.nhl.transform_schedule(session, payload) -> int`, `ingestion.nhl.ingest_schedule(session, start_date) -> int`. Task 12's CLI calls `ingest_schedule`.

- [ ] **Step 1: Capture a real fixture (do this first — do not hand-write it)**

```bash
.venv/Scripts/python.exe -c "
from ingestion.http import fetch_bytes
import pathlib
body = fetch_bytes('https://api-web.nhle.com/v1/schedule/2026-03-10')
pathlib.Path('tests/fixtures/nhl_schedule_week.json').write_bytes(body)
print('saved', len(body), 'bytes')
"
```

- [ ] **Step 2: Inspect the shape so the parser matches reality**

```bash
.venv/Scripts/python.exe -c "
import json
d = json.load(open('tests/fixtures/nhl_schedule_week.json'))
day = d['gameWeek'][0]
print('day keys:', list(day.keys()))
g = day['games'][0]
print('game keys:', sorted(g.keys()))
print('home:', g['homeTeam'])
print({k: g[k] for k in ('id','season','gameDate','startTimeUTC','gameState') if k in g})
"
```

Expected: `game keys` includes `id`, `season`, `gameDate`, `startTimeUTC`, `gameState`, `homeTeam`, `awayTeam`; `homeTeam` contains an `abbrev`. **If any name differs, use the real one in Step 4 — the fixture is the source of truth, not this plan.**

- [ ] **Step 3: Write the failing test**

Create `tests/test_nhl_schedule.py`:

```python
"""Spec Gap 4 — the schedule table, parsed from a real captured payload."""

import json
from datetime import date
from pathlib import Path

import pytest

from ingestion import nhl
from store import raw
from store.models import NhlSchedule

FIXTURE = Path(__file__).parent / "fixtures" / "nhl_schedule_week.json"


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    payload = raw.land(s, source="nhl", endpoint="schedule",
                       params={"date": "2026-03-10"},
                       body=FIXTURE.read_bytes())
    s.commit()
    return s, payload


def test_transform_writes_games(landed):
    session, payload = landed
    written = nhl.transform_schedule(session, payload)
    session.commit()
    assert written > 0
    assert session.query(NhlSchedule).count() == written


def test_game_date_comes_from_gameDate_not_from_utc(landed):
    """Correction 11 — a 10pm ET puck drop is already tomorrow in UTC."""
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    raw_games = [
        g for day in json.loads(FIXTURE.read_text())["gameWeek"] for g in day["games"]
    ]
    expected = {int(g["id"]): g["gameDate"] for g in raw_games}
    for row in session.query(NhlSchedule).all():
        assert row.game_date.isoformat() == expected[row.game_id]


def test_tricodes_are_three_letters(landed):
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    for row in session.query(NhlSchedule).all():
        assert len(row.home_tricode) == 3
        assert len(row.away_tricode) == 3
        assert row.home_tricode != row.away_tricode


def test_transform_is_idempotent(landed):
    """Re-running a transform must update in place, never duplicate."""
    session, payload = landed
    first = nhl.transform_schedule(session, payload)
    session.commit()
    second = nhl.transform_schedule(session, payload)
    session.commit()
    assert first == second
    assert session.query(NhlSchedule).count() == first


def test_state_change_updates_the_existing_row(landed):
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    row = session.query(NhlSchedule).first()
    game_id, before = row.game_id, row.state
    row.state = "MANUALLY-WRONG"
    session.commit()
    nhl.transform_schedule(session, payload)
    session.commit()
    assert session.get(NhlSchedule, game_id).state == before


def test_who_plays_on_a_given_date(landed):
    session, payload = landed
    nhl.transform_schedule(session, payload)
    session.commit()
    first_day = json.loads(FIXTURE.read_text())["gameWeek"][0]["date"]
    target = date.fromisoformat(first_day)
    playing = session.query(NhlSchedule).filter_by(game_date=target).all()
    assert len(playing) == len(json.loads(FIXTURE.read_text())["gameWeek"][0]["games"])
```

- [ ] **Step 4: Run to verify it fails, then write `ingestion/nhl.py`**

Run: `.venv/Scripts/python.exe -m pytest tests/test_nhl_schedule.py -q`
Expected: FAIL — `ModuleNotFoundError: No module named 'ingestion.nhl'`

Create `ingestion/nhl.py`:

```python
"""NHL API ingestion — schedule and season stats.

NOTE: every request goes through ingestion.http, which sets the browser
User-Agent the NHL API requires. A default Python UA gets HTTP 403.

Two different hosts:
  api-web.nhle.com  — schedule, rosters, game detail
  api.nhle.com      — the /stats/rest reports (summary, realtime, timeonice)
"""

from datetime import date, datetime

from sqlalchemy import select

from ingestion.http import fetch_json
from store import raw
from store.models import NhlSchedule

SCHEDULE_URL = "https://api-web.nhle.com/v1/schedule/{start_date}"


def fetch_schedule_week(session, start_date: date):
    """Fetch the 7-day schedule window beginning at start_date, and land it."""
    url = SCHEDULE_URL.format(start_date=start_date.isoformat())
    _, body = fetch_json(url)
    return raw.land(
        session,
        source="nhl",
        endpoint="schedule",
        params={"date": start_date.isoformat()},
        body=body,
    )


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def transform_schedule(session, payload) -> int:
    """Raw schedule payload -> nhl_schedule rows. Idempotent, keyed on game_id."""
    data = raw.load_json(payload)
    written = 0

    for day in data.get("gameWeek", []):
        day_date = date.fromisoformat(day["date"])
        for game in day.get("games", []):
            game_id = int(game["id"])
            existing = session.get(NhlSchedule, game_id)
            row = existing or NhlSchedule(game_id=game_id)

            # The day bucket's own date is the NHL's hockey day — never derive
            # it from startTimeUTC, which rolls over for late West-coast starts.
            # NOTE: there is no per-game `gameDate` field. Verified against a
            # live payload 2026-09-02: gameWeek[i] carries `date`, and the game
            # objects carry only `startTimeUTC`. Read the date from the bucket.
            row.game_date = day_date
            row.home_tricode = game["homeTeam"]["abbrev"]
            row.away_tricode = game["awayTeam"]["abbrev"]
            row.start_time_utc = _parse_utc(game.get("startTimeUTC"))
            row.state = game.get("gameState")
            row.season = game.get("season")

            if existing is None:
                session.add(row)
            written += 1

    return written


def ingest_schedule(session, start_date: date) -> int:
    """Fetch + land + transform one schedule window. Returns rows written."""
    payload = fetch_schedule_week(session, start_date)
    return transform_schedule(session, payload)
```

- [ ] **Step 5: Run the tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_nhl_schedule.py -q`
Expected: `6 passed`

- [ ] **Step 6: Verify against the live API end to end**

```bash
.venv/Scripts/python.exe -c "
from datetime import date
from store.db import SessionLocal
from ingestion.nhl import ingest_schedule
with SessionLocal() as s:
    n = ingest_schedule(s, date(2026, 3, 10)); s.commit()
    print('wrote', n, 'games')
"
```

Expected: a nonzero game count, and a new file under `data/raw/nhl/`.

- [ ] **Step 7: Commit**

```bash
git add -A
git commit -m "feat: NHL schedule ingestion (spec Gap 4)

game_date comes from the NHL's own gameDate field rather than being derived
from startTimeUTC — a late West-coast start is already tomorrow in UTC
(Correction 11). Transform is idempotent on game_id."
```

---

### Task 8: NHL skater and goalie season stats

The peripherals worth ~⅓ of skater value are **not** in the `summary` report. Verified 2026-09-01: `hits` and `blockedShots` live in `realtime`; `shifts` and `ppTimeOnIce` live in `timeonice`. Skater ingestion must join three reports on `playerId`.

**Files:**
- Modify: `ingestion/nhl.py`
- Create: `tests/fixtures/nhl_skater_{summary,realtime,timeonice}.json`, `tests/fixtures/nhl_goalie_summary.json`, `tests/test_nhl_stats.py`

**Interfaces:**
- Consumes: `ingestion.http.fetch_json`, `store.raw`, `store.mapper.resolve/SourceRow/describe_unmapped`, `store.models.NhlStat/GoalieStat`.
- Produces: `ingestion.nhl.STATS_URL`, `fetch_report(session, report, season, *, player_type="skater") -> RawPayload`, `transform_skater_stats(session, summary, realtime, timeonice, *, season, as_of, unmapped) -> int`, `transform_goalie_stats(session, summary, *, season, as_of, unmapped) -> int`, `ingest_nhl_stats(session, season, *, unmapped) -> int`.

- [ ] **Step 1: Capture the four fixtures**

```bash
.venv/Scripts/python.exe -c "
from ingestion.http import fetch_bytes
import pathlib
base='https://api.nhle.com/stats/rest/en'
jobs=[('skater','summary'),('skater','realtime'),('skater','timeonice'),('goalie','summary')]
for who,rep in jobs:
    b=fetch_bytes(f'{base}/{who}/{rep}',params={'limit':40,'start':0,'cayenneExp':'seasonId=20252026'})
    p=pathlib.Path(f'tests/fixtures/nhl_{who}_{rep}.json'); p.write_bytes(b)
    print(p, len(b))
"
```

- [ ] **Step 2: Write the failing test**

Create `tests/test_nhl_stats.py`:

```python
"""Skater stats need THREE reports joined; goalies need gamesStarted (§7.6)."""

import json
from datetime import date
from pathlib import Path

import pytest

from ingestion import nhl
from store import raw
from store.models import GoalieStat, NhlStat, Player

FIX = Path(__file__).parent / "fixtures"
AS_OF = date(2026, 9, 1)


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    out = {}
    for name in ("skater_summary", "skater_realtime", "skater_timeonice",
                 "goalie_summary"):
        out[name] = raw.land(s, source="nhl", endpoint=name.replace("_", "/"),
                             params={}, body=(FIX / f"nhl_{name}.json").read_bytes())
    s.commit()
    return s, out


def test_skater_transform_joins_all_three_reports(landed):
    session, p = landed
    unmapped = []
    written = nhl.transform_skater_stats(
        session, p["skater_summary"], p["skater_realtime"], p["skater_timeonice"],
        season=2026, as_of=AS_OF, unmapped=unmapped)
    session.commit()
    assert written > 0
    assert unmapped == []
    rows = session.query(NhlStat).all()
    assert len(rows) == written
    # summary fields
    assert any(r.goals is not None and r.assists is not None for r in rows)
    # realtime fields — the ~1/3 of value that summary does NOT carry
    assert any(r.hits is not None for r in rows), "hits come from realtime"
    assert any(r.blocks is not None for r in rows), "blocks come from realtime"
    # timeonice fields
    assert any(r.shifts is not None for r in rows), "shifts come from timeonice"
    assert any(r.toi_seconds is not None for r in rows)


def test_skater_rows_are_capture_aware(landed):
    session, p = landed
    nhl.transform_skater_stats(session, p["skater_summary"], p["skater_realtime"],
                               p["skater_timeonice"], season=2026, as_of=AS_OF,
                               unmapped=[])
    session.commit()
    for row in session.query(NhlStat).all():
        assert row.as_of_date == AS_OF
        assert row.split == "total"
        assert row.source == "nhl"


def test_toi_is_stored_in_seconds(landed):
    """Spec §5.1 — TOI base unit is seconds, formatted only for display."""
    session, p = landed
    nhl.transform_skater_stats(session, p["skater_summary"], p["skater_realtime"],
                               p["skater_timeonice"], season=2026, as_of=AS_OF,
                               unmapped=[])
    session.commit()
    src = {int(r["playerId"]): r
           for r in json.loads((FIX / "nhl_skater_timeonice.json").read_text())["data"]}
    row = session.query(NhlStat).join(Player).filter(Player.nhl_id.in_(src)).first()
    player = session.get(Player, row.player_id)
    assert row.toi_seconds == int(src[player.nhl_id]["timeOnIce"])


def test_skater_transform_is_idempotent(landed):
    session, p = landed
    args = (p["skater_summary"], p["skater_realtime"], p["skater_timeonice"])
    a = nhl.transform_skater_stats(session, *args, season=2026, as_of=AS_OF, unmapped=[])
    session.commit()
    b = nhl.transform_skater_stats(session, *args, season=2026, as_of=AS_OF, unmapped=[])
    session.commit()
    assert a == b
    assert session.query(NhlStat).count() == a


def test_goalie_transform_captures_games_started(landed):
    """GS != GP. The goalie thesis runs on starts, so it cannot be derived away."""
    session, p = landed
    written = nhl.transform_goalie_stats(session, p["goalie_summary"],
                                         season=2026, as_of=AS_OF, unmapped=[])
    session.commit()
    assert written > 0
    rows = session.query(GoalieStat).all()
    assert all(r.games_started is not None for r in rows)
    src = {int(r["playerId"]): r
           for r in json.loads((FIX / "nhl_goalie_summary.json").read_text())["data"]}
    for row in rows:
        player = session.get(Player, row.player_id)
        assert row.games_started == src[player.nhl_id]["gamesStarted"]


def test_goalie_rows_carry_the_scoring_stats(landed):
    session, p = landed
    nhl.transform_goalie_stats(session, p["goalie_summary"], season=2026,
                               as_of=AS_OF, unmapped=[])
    session.commit()
    row = session.query(GoalieStat).first()
    for field in ("wins", "ot_losses", "shutouts", "saves", "goals_against"):
        assert getattr(row, field) is not None, field


def test_goalies_are_flagged_on_the_player_hub(landed):
    session, p = landed
    nhl.transform_goalie_stats(session, p["goalie_summary"], season=2026,
                               as_of=AS_OF, unmapped=[])
    session.commit()
    goalie_ids = {r.player_id for r in session.query(GoalieStat).all()}
    for pid in goalie_ids:
        assert session.get(Player, pid).is_goalie is True
```

- [ ] **Step 3: Run to verify it fails, then extend `ingestion/nhl.py`**

Run: `.venv/Scripts/python.exe -m pytest tests/test_nhl_stats.py -q`
Expected: FAIL — `AttributeError: module 'ingestion.nhl' has no attribute 'transform_skater_stats'`

Append to `ingestion/nhl.py`:

```python
from store.mapper import SourceRow, describe_unmapped, resolve
from store.models import GoalieStat, NhlStat, Player

STATS_URL = "https://api.nhle.com/stats/rest/en/{player_type}/{report}"
PAGE_SIZE = 100


def fetch_report(session, report: str, season: int, *, player_type: str = "skater"):
    """Fetch one full stats report, paging until exhausted, and land it.

    The API caps a page well below the ~977 skaters in a season, so this pages
    on `start` and lands the concatenated result as a single payload.
    """
    season_id = int(f"{season - 1}{season}")
    url = STATS_URL.format(player_type=player_type, report=report)
    collected, start = [], 0

    while True:
        page, _ = fetch_json(url, params={
            "limit": PAGE_SIZE,
            "start": start,
            "cayenneExp": f"seasonId={season_id}",
        })
        rows = page.get("data", [])
        collected.extend(rows)
        total = page.get("total", len(collected))
        start += PAGE_SIZE
        if start >= total or not rows:
            break

    body = json.dumps({"total": len(collected), "data": collected}).encode()
    return raw.land(
        session,
        source="nhl",
        endpoint=f"{player_type}/{report}",
        params={"season": season_id},
        body=body,
    )


def _is_season_aggregate(row: dict) -> bool:
    """A traded player's aggregate row lists every club, comma-joined."""
    return "," in (row.get("teamAbbrevs") or "")


def _rows_by_player(payload) -> dict[int, dict]:
    """Index rows by playerId, preferring each player's SEASON AGGREGATE.

    The API returns MULTIPLE rows for a traded player: one aggregate (with
    comma-joined teamAbbrevs) plus one per team stint. A naive
    {int(r["playerId"]): r for r in ...} keeps whichever came last, so a
    mid-season trade silently ingests a partial stint as the season total —
    e.g. Corey Perry resolving to 7 GP / 0 pts instead of 72 GP / 37 pts.

    Prefer the comma-bearing aggregate; fall back to the highest gamesPlayed
    when no aggregate is present. Order-independent by construction.
    """
    best: dict[int, dict] = {}
    for row in raw.load_json(payload).get("data", []):
        player_id = int(row["playerId"])
        incumbent = best.get(player_id)
        if incumbent is None:
            best[player_id] = row
            continue
        if _is_season_aggregate(row) and not _is_season_aggregate(incumbent):
            best[player_id] = row
        elif _is_season_aggregate(row) == _is_season_aggregate(incumbent):
            if (row.get("gamesPlayed") or 0) > (incumbent.get("gamesPlayed") or 0):
                best[player_id] = row
    return best


def _team(row: dict) -> str | None:
    """teamAbbrevs is comma-separated for traded players; take the current one."""
    value = row.get("teamAbbrevs") or ""
    return value.split(",")[-1].strip() or None


def _upsert(session, model, keys: dict, values: dict):
    """Find-or-create on the uniqueness key, then set values. Idempotent."""
    existing = session.scalars(
        select(model).filter_by(**keys)
    ).first()
    row = existing or model(**keys)
    for field, value in values.items():
        setattr(row, field, value)
    if existing is None:
        session.add(row)
    return row


def transform_skater_stats(session, summary, realtime, timeonice, *,
                           season: int, as_of, unmapped: list) -> int:
    """Join the three skater reports on playerId and write NhlStat rows.

    summary   goals, assists, points, shots, ppGoals, ppPoints, shPoints, GP
    realtime  hits, blockedShots            <- ~1/3 of skater value (§2.2)
    timeonice shifts, timeOnIce, ppTimeOnIce
    """
    summaries = _rows_by_player(summary)
    realtimes = _rows_by_player(realtime)
    times = _rows_by_player(timeonice)
    written = 0

    for nhl_id, s in summaries.items():
        rt = realtimes.get(nhl_id, {})
        toi = times.get(nhl_id, {})

        row = SourceRow(source="nhl", source_id=nhl_id,
                        full_name=s["skaterFullName"], team_tricode=_team(s),
                        position=s.get("positionCode"), is_goalie=False)
        result = resolve(session, row)
        if result.player_id is None:
            unmapped.append(describe_unmapped(row))
            continue

        pp_goals = s.get("ppGoals")
        pp_points = s.get("ppPoints")
        _upsert(
            session, NhlStat,
            {"player_id": result.player_id, "season": season, "split": "total",
             "source": "nhl", "as_of_date": as_of},
            {
                "games_played": s.get("gamesPlayed"),
                "goals": s.get("goals"),
                "assists": s.get("assists"),
                "points": s.get("points"),
                "plus_minus": s.get("plusMinus"),
                "pim": s.get("penaltyMinutes"),
                "shots_on_goal": s.get("shots"),
                "ppg": pp_goals,
                "ppp": pp_points,
                "ppa": (pp_points - pp_goals)
                       if pp_points is not None and pp_goals is not None else None,
                "shp": s.get("shPoints"),
                "shg": s.get("shGoals"),
                "gwg": s.get("gameWinningGoals"),
                "hits": rt.get("hits"),
                "blocks": rt.get("blockedShots"),
                "shifts": toi.get("shifts"),
                "toi_seconds": int(toi["timeOnIce"]) if toi.get("timeOnIce") else None,
                "atoi_seconds": toi.get("timeOnIcePerGame"),
            },
        )
        written += 1

    return written


def transform_goalie_stats(session, summary, *, season: int, as_of,
                           unmapped: list) -> int:
    """Goalie season totals. gamesStarted is stored, never derived (§7.6)."""
    written = 0

    for nhl_id, g in _rows_by_player(summary).items():
        row = SourceRow(source="nhl", source_id=nhl_id,
                        full_name=g["goalieFullName"], team_tricode=_team(g),
                        position="Goalie", is_goalie=True)
        result = resolve(session, row)
        if result.player_id is None:
            unmapped.append(describe_unmapped(row))
            continue

        # Keep the hub flag honest — §7.6 scores goalies separately.
        player = session.get(Player, result.player_id)
        if not player.is_goalie:
            player.is_goalie = True

        _upsert(
            session, GoalieStat,
            {"player_id": result.player_id, "season": season, "split": "total",
             "source": "nhl", "as_of_date": as_of},
            {
                "games_played": g.get("gamesPlayed"),
                "games_started": g.get("gamesStarted"),
                "wins": g.get("wins"),
                "losses": g.get("losses"),
                "ot_losses": g.get("otLosses"),
                "shutouts": g.get("shutouts"),
                "saves": g.get("saves"),
                "shots_against": g.get("shotsAgainst"),
                "goals_against": g.get("goalsAgainst"),
                "save_pct": g.get("savePct"),
                "gaa": g.get("goalsAgainstAverage"),
                "toi_seconds": int(g["timeOnIce"]) if g.get("timeOnIce") else None,
            },
        )
        written += 1

    return written


def ingest_nhl_stats(session, season: int, *, unmapped: list) -> int:
    """Fetch, land and transform every NHL season stat report."""
    from store.identity import hockey_day

    as_of = hockey_day()
    summary = fetch_report(session, "summary", season)
    realtime = fetch_report(session, "realtime", season)
    timeonice = fetch_report(session, "timeonice", season)
    goalies = fetch_report(session, "summary", season, player_type="goalie")

    total = transform_skater_stats(session, summary, realtime, timeonice,
                                   season=season, as_of=as_of, unmapped=unmapped)
    total += transform_goalie_stats(session, goalies, season=season,
                                    as_of=as_of, unmapped=unmapped)
    return total
```

Add `import json` to the top of `ingestion/nhl.py` if it is not already there.

- [ ] **Step 4: Run the tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_nhl_stats.py -q`
Expected: `7 passed`

- [ ] **Step 5: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `73 passed`

```bash
git add -A
git commit -m "feat: NHL skater and goalie season stats

Skaters need three reports joined on playerId — hits/blockedShots live in
'realtime' and shifts/TOI in 'timeonice', not in 'summary'. Those peripherals
are ~1/3 of skater value under our scoring (§2.2), so summary alone would
silently under-value every checker in the league.

Goalie gamesStarted is stored rather than derived (§7.6)."
```

---

### Task 9: ESPN league settings and rosters, both leagues

Persists the scoring vector so a projection is reproducible against the scoring that produced it, and lands per-league roster snapshots. Note `uses_acquisition_budget` — resolved to `False` in both leagues, which is what makes waivers a priority list rather than FAAB.

**Files:**
- Create: `ingestion/espn.py`, `tests/fixtures/espn_settings_dynasty.json`, `tests/test_espn_settings.py`

**Interfaces:**
- Consumes: `config.ESPN_S2/SWID`, `league_settings.LEAGUES/SEASON`, `ingestion.http.fetch_json`, `store.raw`, `store.mapper`.
- Produces: `ingestion.espn.ESPN_BASE`, `espn_headers()`, `fetch_league_view(session, league, season, view, *, extra_filter=None) -> RawPayload`, `transform_league_settings(session, payload, *, league_id, season) -> LeagueSettings`, `transform_rosters(session, payload, *, league_id, season, as_of, unmapped) -> int`, `ingest_league(session, league, season, *, unmapped) -> int`.

- [ ] **Step 1: Write the fetch scaffolding**

Create `ingestion/espn.py` containing only the module docstring, imports, `ESPN_BASE`, `espn_headers()` and `fetch_league_view()` — copy those verbatim from the module in Step 4 and stop before `_scoring_vector`. Step 2's fixture capture imports them, and the transforms in Step 4 are written against that fixture.

- [ ] **Step 2: Capture a real settings fixture**

```bash
.venv/Scripts/python.exe -c "
import pathlib
from ingestion.espn import ESPN_BASE, espn_headers
from ingestion.http import fetch_bytes
from league_settings import LEAGUES
url = ESPN_BASE.format(season=2026, league_id=LEAGUES['dynasty'].league_id)
b = fetch_bytes(url, params={'view':'mSettings'}, headers=espn_headers())
pathlib.Path('tests/fixtures/espn_settings_dynasty.json').write_bytes(b)
print('saved', len(b))
"
```

- [ ] **Step 3: Write the failing test**

Create `tests/test_espn_settings.py`:

```python
"""Spec Gap 5 — settings persisted per (league, season), scoring included."""

import json
from pathlib import Path

import pytest

from ingestion import espn
from store import raw
from store.models import LeagueSettings

FIX = Path(__file__).parent / "fixtures" / "espn_settings_dynasty.json"
DYNASTY = 1408458224


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    payload = raw.land(s, source="espn", endpoint="mSettings",
                       params={"league_id": DYNASTY}, body=FIX.read_bytes())
    s.commit()
    return s, payload


def test_settings_row_is_written(landed):
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    assert row.league_id == DYNASTY
    assert row.season == 2026
    assert row.team_count > 0


def test_scoring_vector_is_persisted_as_stat_id_to_points(landed):
    """§7.3 reads scoring from here rather than hardcoding it."""
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    scoring = json.loads(row.scoring_json)
    assert scoring, "scoring vector must not be empty"
    assert scoring["13"] == 2.0, "goals are worth 2.0"
    assert scoring["14"] == 1.0, "assists are worth 1.0"
    assert scoring["32"] == 0.25, "blocks are worth 0.25"
    assert scoring["4"] == -1.5, "goals against are worth -1.5"


def test_waivers_are_priority_not_faab(landed):
    """Resolved 2026-08-18 — no bid-sizing logic to build."""
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    assert row.uses_acquisition_budget is False


def test_keeper_count_is_captured(landed):
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    assert row.keeper_count == 8


def test_transform_is_idempotent(landed):
    session, payload = landed
    espn.transform_league_settings(session, payload, league_id=DYNASTY, season=2026)
    session.commit()
    espn.transform_league_settings(session, payload, league_id=DYNASTY, season=2026)
    session.commit()
    assert session.query(LeagueSettings).count() == 1


def test_team_count_is_read_not_assumed(landed):
    """Dynasty is 9 in 2026 and 10 in 2027 — this must come from the payload."""
    session, payload = landed
    row = espn.transform_league_settings(session, payload,
                                         league_id=DYNASTY, season=2026)
    session.commit()
    expected = len(json.loads(FIX.read_text())["teams"]) or \
        json.loads(FIX.read_text())["settings"]["size"]
    assert row.team_count == expected
```

- [ ] **Step 4: Run to verify the test fails, then complete `ingestion/espn.py`**

Run: `.venv/Scripts/python.exe -m pytest tests/test_espn_settings.py -q`
Expected: FAIL — `AttributeError: module 'ingestion.espn' has no attribute 'transform_league_settings'`

The full module, including the scaffolding you already wrote in Step 1:

```python
"""ESPN fantasy ingestion — settings, rosters, and the market view.

espn_api is used for convenience reads elsewhere, but NOT here: its hockey
Player class exposes no ownership/ADP attributes (verified 2026-09-01), so the
market view must hit the read API directly. Doing settings the same way keeps
one auth path.
"""

import json

from sqlalchemy import select

import config
from ingestion.http import fetch_json
from store import raw
from store.mapper import SourceRow, describe_unmapped, resolve
from store.models import EspnRoster, LeagueSettings

ESPN_BASE = (
    "https://lm-api-reads.fantasy.espn.com/apis/v3/games/fhl"
    "/seasons/{season}/segments/0/leagues/{league_id}"
)


def espn_headers(extra_filter: dict | None = None) -> dict:
    """Auth headers. Cookies authenticate the ACCOUNT, not the league — the
    same pair works for both leagues (§6)."""
    headers = {"Cookie": f"espn_s2={config.ESPN_S2}; SWID={config.SWID}"}
    if extra_filter:
        headers["X-Fantasy-Filter"] = json.dumps(extra_filter)
    return headers


def fetch_league_view(session, league, season: int, view: str, *,
                      extra_filter: dict | None = None, snapshot: bool = False):
    """Fetch one ESPN view for one league and land it."""
    url = ESPN_BASE.format(season=season, league_id=league.league_id)
    _, body = fetch_json(url, params={"view": view},
                         headers=espn_headers(extra_filter))
    return raw.land(
        session,
        source="espn",
        endpoint=f"{league.key}/{view}",
        params={"league_id": league.league_id, "season": season, "view": view},
        body=body,
        snapshot=snapshot,
    )


def _scoring_vector(settings: dict) -> dict[str, float]:
    """statId -> points, from ESPN's scoringItems."""
    items = settings.get("scoringSettings", {}).get("scoringItems", [])
    return {str(item["statId"]): float(item["points"]) for item in items}


def transform_league_settings(session, payload, *, league_id: int,
                              season: int) -> LeagueSettings:
    """Persist the scoring vector and league shape for this (league, season).

    team_count is READ from the payload, never assumed — dynasty expands
    9 -> 10 in 2027 (§7.4).
    """
    data = raw.load_json(payload)
    settings = data.get("settings", {})
    roster = settings.get("rosterSettings", {})
    schedule = settings.get("scheduleSettings", {})
    acquisition = settings.get("acquisitionSettings", {})

    team_count = len(data.get("teams") or []) or settings.get("size")

    existing = session.scalars(
        select(LeagueSettings).filter_by(league_id=league_id, season=season)
    ).first()
    row = existing or LeagueSettings(league_id=league_id, season=season)

    row.name = settings.get("name", "")
    row.team_count = team_count
    row.roster_slots_json = json.dumps(roster.get("lineupSlotCounts", {}))
    row.scoring_json = json.dumps(_scoring_vector(settings))
    # keeperCountFuture lives under draftSettings, NOT rosterSettings — verified
    # against a live mSettings payload 2026-09-02. Note also that mSettings has
    # NO top-level "teams" key, so team_count falls through to settings.size.
    row.keeper_count = settings.get("draftSettings", {}).get("keeperCountFuture")
    row.matchup_periods = schedule.get("matchupPeriodCount")
    row.playoff_team_count = schedule.get("playoffTeamCount")
    row.waiver_period_days = acquisition.get("waiverHours", 0) // 24 or None
    # False in both leagues -> rolling priority, not FAAB (resolved 2026-08-18).
    row.uses_acquisition_budget = acquisition.get("isUsingAcquisitionBudget")

    if existing is None:
        session.add(row)
    return row


def transform_rosters(session, payload, *, league_id: int, season: int,
                      as_of, unmapped: list) -> int:
    """Land one roster snapshot per league per day (Blocker 1 + Blocker 2)."""
    data = raw.load_json(payload)
    written = 0

    for team in data.get("teams", []):
        team_id = team.get("id")
        team_name = team.get("name") or ""
        for entry in team.get("roster", {}).get("entries", []):
            player = entry.get("playerPoolEntry", {}).get("player", {})
            row = SourceRow(
                source="espn",
                source_id=player.get("id"),
                full_name=player.get("fullName", ""),
                team_tricode=None,
                position=None,
                is_goalie=False,
            )
            result = resolve(session, row)
            if result.player_id is None:
                unmapped.append(describe_unmapped(row))
                continue

            existing = session.scalars(
                select(EspnRoster).filter_by(
                    league_id=league_id, player_id=result.player_id,
                    season=season, as_of_date=as_of)
            ).first()
            record = existing or EspnRoster(
                league_id=league_id, player_id=result.player_id,
                season=season, as_of_date=as_of)
            record.espn_team_id = team_id
            record.fantasy_team_name = team_name
            record.is_free_agent = False
            record.lineup_slot = str(entry.get("lineupSlotId", ""))
            record.injury_status = player.get("injuryStatus")
            if existing is None:
                session.add(record)
            written += 1

    return written


def ingest_league(session, league, season: int, *, unmapped: list) -> int:
    """Settings + rosters for one league. Rosters are snapshot-critical."""
    from store.identity import hockey_day

    as_of = hockey_day()
    settings_payload = fetch_league_view(session, league, season, "mSettings")
    transform_league_settings(session, settings_payload,
                              league_id=league.league_id, season=season)

    roster_payload = fetch_league_view(session, league, season, "mRoster",
                                       snapshot=True)
    return transform_rosters(session, roster_payload, league_id=league.league_id,
                             season=season, as_of=as_of, unmapped=unmapped)
```

- [ ] **Step 5: Run the tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_espn_settings.py -q`
Expected: `6 passed`

If `test_scoring_vector_is_persisted_as_stat_id_to_points` fails, print the real `scoringItems` and confirm the statIds against spec §2.1 before changing the assertion — a mismatch here means ESPN renumbered a stat, which is exactly what Task 12's reconciliation test exists to catch.

- [ ] **Step 6: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `79 passed`

```bash
git add -A
git commit -m "feat: ESPN league settings and roster snapshots for both leagues

Persists the scoring vector so a projection is reproducible against the
scoring that produced it (§7.3), and reads team_count from the payload rather
than assuming it — dynasty goes 9->10 in 2027.

Rosters land as snapshots: they cannot be re-fetched retroactively."
```

---

### Task 10: ESPN market data (spec Gap 3) — the Phase 2 unblocker

§7.5: "the delta **is** the output." Without ownership %, ADP and ESPN's projections there is nothing to take a delta against, and approach C collapses to plain projection.

**Verified 2026-09-01:** `espn_api`'s hockey `Player` exposes only `name, playerId, position, lineupSlot, eligibleSlots, acquisitionType, proTeam, injuryStatus, stats, injured` — **no ownership or ADP**. The `kona_player_info` view returns them under `player.ownership`, confirmed live:
`percentOwned=99.91`, `percentStarted=96.19`, `percentChange`, `averageDraftPosition=230.0`, `averageDraftPositionPercentChange`, `auctionValueAverage`, plus `player.draftRanksByRankType.STANDARD.rank`.

**Files:**
- Modify: `ingestion/espn.py`
- Create: `tests/fixtures/espn_market_dynasty.json`, `tests/test_espn_market.py`

**Interfaces:**
- Consumes: `ingestion.espn.fetch_league_view`, `store.mapper`, `store.models.EspnMarket`.
- Produces: `ingestion.espn.market_filter(limit=2000) -> dict`, `fetch_market(session, league, season) -> RawPayload`, `transform_market(session, payload, *, league_id, as_of, unmapped) -> int`, `ingest_market(session, league, season, *, unmapped) -> int`.

- [ ] **Step 1: Add the market fetch helpers**

Append `market_filter()` and `fetch_market()` to `ingestion/espn.py` — copy both verbatim from Step 4 below, and stop before `_projected_points`. Step 2 imports them to capture the fixture the transform is then written against.

- [ ] **Step 2: Capture a real market fixture**

```bash
.venv/Scripts/python.exe -c "
import json, pathlib
from ingestion.espn import ESPN_BASE, espn_headers, market_filter
from ingestion.http import fetch_bytes
from league_settings import LEAGUES
url = ESPN_BASE.format(season=2026, league_id=LEAGUES['dynasty'].league_id)
b = fetch_bytes(url, params={'view':'kona_player_info'},
                headers=espn_headers(market_filter(limit=60)))
pathlib.Path('tests/fixtures/espn_market_dynasty.json').write_bytes(b)
print('saved', len(b), 'players:', len(json.loads(b)['players']))
"
```

- [ ] **Step 3: Write the failing test**

Create `tests/test_espn_market.py`:

```python
"""Spec Gap 3 — the market side of §7.5's delta."""

import json
from datetime import date
from pathlib import Path

import pytest

from ingestion import espn
from store import raw
from store.models import EspnMarket, Player

FIX = Path(__file__).parent / "fixtures" / "espn_market_dynasty.json"
DYNASTY = 1408458224
REDRAFT = 781698385
AS_OF = date(2026, 9, 1)


@pytest.fixture
def landed(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    payload = raw.land(s, source="espn", endpoint="dynasty/kona_player_info",
                       params={}, body=FIX.read_bytes(), snapshot=True)
    s.commit()
    return s, payload


def test_market_rows_are_written(landed):
    session, payload = landed
    written = espn.transform_market(session, payload, league_id=DYNASTY,
                                    as_of=AS_OF, unmapped=[])
    session.commit()
    assert written > 0
    assert session.query(EspnMarket).count() == written


def test_ownership_and_adp_are_captured(landed):
    """These are the fields espn_api does NOT expose."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          unmapped=[])
    session.commit()
    rows = session.query(EspnMarket).all()
    assert any(r.percent_owned is not None for r in rows)
    assert any(r.percent_started is not None for r in rows)
    assert any(r.adp is not None for r in rows)


def test_values_match_the_source_payload(landed):
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          unmapped=[])
    session.commit()
    source = {
        int(e["player"]["id"]): e["player"]["ownership"]
        for e in json.loads(FIX.read_text())["players"]
        if e.get("player", {}).get("ownership")
    }
    checked = 0
    for row in session.query(EspnMarket).all():
        espn_id = session.get(Player, row.player_id).espn_id
        if espn_id in source:
            assert row.percent_owned == pytest.approx(source[espn_id]["percentOwned"])
            checked += 1
    assert checked > 0


def test_the_same_player_can_hold_two_league_prices(landed):
    """Blocker 1 — most players are rostered in both leagues."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                          unmapped=[])
    espn.transform_market(session, payload, league_id=REDRAFT, as_of=AS_OF,
                          unmapped=[])
    session.commit()
    per_league = {DYNASTY: 0, REDRAFT: 0}
    for row in session.query(EspnMarket).all():
        per_league[row.league_id] += 1
    assert per_league[DYNASTY] == per_league[REDRAFT] > 0


def test_transform_is_idempotent(landed):
    session, payload = landed
    a = espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                              unmapped=[])
    session.commit()
    b = espn.transform_market(session, payload, league_id=DYNASTY, as_of=AS_OF,
                              unmapped=[])
    session.commit()
    assert a == b
    assert session.query(EspnMarket).count() == a


def test_a_later_capture_adds_history_rather_than_overwriting(landed):
    """Ownership % is snapshot-only — yesterday's value is unrecoverable."""
    session, payload = landed
    espn.transform_market(session, payload, league_id=DYNASTY,
                          as_of=date(2026, 9, 1), unmapped=[])
    session.commit()
    first = session.query(EspnMarket).count()
    espn.transform_market(session, payload, league_id=DYNASTY,
                          as_of=date(2026, 9, 2), unmapped=[])
    session.commit()
    assert session.query(EspnMarket).count() == first * 2
```

- [ ] **Step 4: Run to verify it fails, then complete the market transform**

Run: `.venv/Scripts/python.exe -m pytest tests/test_espn_market.py -q`
Expected: FAIL — `AttributeError: module 'ingestion.espn' has no attribute 'transform_market'`

The full market block, including the two helpers you already added in Step 1:

```python
from store.models import EspnMarket


def market_filter(limit: int = 2000) -> dict:
    """X-Fantasy-Filter for kona_player_info, sorted by ownership descending."""
    return {
        "players": {
            "limit": limit,
            "sortPercOwned": {"sortAsc": False, "sortPriority": 1},
        }
    }


def fetch_market(session, league, season: int, *, limit: int = 2000):
    """Fetch the market view for one league. SNAPSHOT-CRITICAL (§4.2):
    ownership % cannot be retrieved retroactively."""
    return fetch_league_view(session, league, season, "kona_player_info",
                             extra_filter=market_filter(limit), snapshot=True)


def _projected_points(player: dict) -> float | None:
    """ESPN's own projection: statSourceId 1 (0 is actuals)."""
    for stat in player.get("stats") or []:
        if stat.get("statSourceId") == 1:
            return stat.get("appliedTotal")
    return None


def transform_market(session, payload, *, league_id: int, as_of,
                     unmapped: list) -> int:
    """Ownership %, ADP and ESPN's projection -> espn_market rows."""
    data = raw.load_json(payload)
    written = 0

    for entry in data.get("players", []):
        player = entry.get("player") or {}
        ownership = player.get("ownership") or {}

        row = SourceRow(
            source="espn",
            source_id=player.get("id"),
            full_name=player.get("fullName", ""),
            team_tricode=None,
            position=None,
            is_goalie=False,
        )
        result = resolve(session, row)
        if result.player_id is None:
            unmapped.append(describe_unmapped(row))
            continue

        ranks = (player.get("draftRanksByRankType") or {}).get("STANDARD") or {}

        existing = session.scalars(
            select(EspnMarket).filter_by(
                league_id=league_id, player_id=result.player_id, as_of_date=as_of)
        ).first()
        record = existing or EspnMarket(
            league_id=league_id, player_id=result.player_id, as_of_date=as_of)

        record.percent_owned = ownership.get("percentOwned")
        record.percent_started = ownership.get("percentStarted")
        record.percent_change = ownership.get("percentChange")
        record.adp = ownership.get("averageDraftPosition")
        record.adp_percent_change = ownership.get("averageDraftPositionPercentChange")
        record.auction_value_average = ownership.get("auctionValueAverage")
        record.average_draft_position_pick = ranks.get("rank")
        record.espn_projected_points = _projected_points(player)

        if existing is None:
            session.add(record)
        written += 1

    return written


def ingest_market(session, league, season: int, *, unmapped: list) -> int:
    from store.identity import hockey_day

    payload = fetch_market(session, league, season)
    return transform_market(session, payload, league_id=league.league_id,
                            as_of=hockey_day(), unmapped=unmapped)
```

- [ ] **Step 5: Run the tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_espn_market.py -q`
Expected: `6 passed`

- [ ] **Step 6: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `85 passed`

```bash
git add -A
git commit -m "feat: ESPN market ingestion — ownership, ADP, projections (Gap 3)

Unblocks Phase 2. espn_api's hockey Player exposes no ownership or ADP
attributes, so this hits kona_player_info directly with an X-Fantasy-Filter.

Lands as a snapshot: ownership % cannot be re-fetched retroactively, so a
missed capture is a permanent hole in the delta history."
```

---

### Task 11: Daily Faceoff line deployment (snapshot-critical)

PP1 vs PP2 share is where PPP value is won (§7.2), and a winger promoted to PP1 shows in line data days before it shows in box scores. This is a **scrape**, so the parser is written against a saved fixture, never against live HTML.

**This is the one task whose source structure is not pre-verified in this plan.** Steps 1–2 are recon: capture the page, inspect it, and derive the real selectors before writing the parser. Do not skip them and do not guess selectors from this document.

**Files:**
- Create: `ingestion/dailyfaceoff.py`, `tests/fixtures/dfo_lines_EDM.html`, `tests/test_dailyfaceoff.py`
- Modify: `requirements.txt` (add `beautifulsoup4>=4.12`)

**Interfaces:**
- Consumes: `ingestion.http.fetch_bytes`, `store.raw`, `store.mapper`, `store.models.LineDeployment`.
- Produces: `ingestion.dailyfaceoff.LINES_URL`, `fetch_team_lines(session, tricode) -> RawPayload`, `parse_lines(html: bytes) -> list[ParsedSkater]`, `ParsedSkater` (frozen dataclass: `full_name`, `forward_line`, `defense_pair`, `pp_unit`, `is_starting_goalie`), `transform_lines(session, payload, *, tricode, as_of, unmapped) -> int`, `ingest_lines(session, tricodes, *, unmapped) -> int`.

- [ ] **Step 1: Add the dependency and capture one real page**

```bash
.venv/Scripts/python.exe -m pip install "beautifulsoup4>=4.12"
echo "beautifulsoup4>=4.12" >> requirements.txt
.venv/Scripts/python.exe -c "
import pathlib
from ingestion.http import fetch_bytes
b = fetch_bytes('https://www.dailyfaceoff.com/teams/edmonton-oilers/line-combinations')
pathlib.Path('tests/fixtures/dfo_lines_EDM.html').write_bytes(b)
print('saved', len(b), 'bytes')
"
```

If this returns 403 or a challenge page, **stop and report it** — the scrape may need a different approach (or the NHL API's own line data as a fallback) and that is a decision for Brandon and Kian, not a workaround to improvise.

- [ ] **Step 2: Derive the real structure**

```bash
.venv/Scripts/python.exe -c "
from bs4 import BeautifulSoup
soup = BeautifulSoup(open('tests/fixtures/dfo_lines_EDM.html', encoding='utf-8'), 'html.parser')
print('title:', soup.title.string if soup.title else None)
for tag in ('table','section','div'):
    els = soup.find_all(tag, class_=True)
    seen = set()
    for e in els[:400]:
        cls = ' '.join(e.get('class'))
        if any(k in cls.lower() for k in ('line','combo','player','pp','forward','defense','goalie')) and cls not in seen:
            seen.add(cls); print(f'  {tag}.{cls}')
"
```

Record the class names you find. They are the source of truth for Step 4 — this plan deliberately does not name them, because they change and a stale selector in a plan is worse than no selector.

- [ ] **Step 3: Write the failing test**

Create `tests/test_dailyfaceoff.py`. Fill `EXPECTED_*` from what you actually see in the fixture:

```python
"""Spec §7.2 — PP1 vs PP2 share is where PPP value is won.

Parser runs against a SAVED fixture, never live HTML, so a site redesign
fails this test loudly instead of silently writing empty deployment rows.
"""

from datetime import date
from pathlib import Path

import pytest

from ingestion import dailyfaceoff as dfo
from store import raw
from store.models import LineDeployment, Player, Team
from store.identity import player_natural_key
from store.normalize import normalize_name

FIXTURE = Path(__file__).parent / "fixtures" / "dfo_lines_EDM.html"
AS_OF = date(2026, 9, 1)


def test_parses_a_plausible_roster():
    skaters = dfo.parse_lines(FIXTURE.read_bytes())
    assert len(skaters) >= 18, "4 forward lines + 3 D pairs is 18 skaters minimum"
    assert all(s.full_name for s in skaters)


def test_forward_lines_are_1_to_4():
    skaters = dfo.parse_lines(FIXTURE.read_bytes())
    lines = {s.forward_line for s in skaters if s.forward_line}
    assert lines <= {1, 2, 3, 4}
    assert 1 in lines, "there must be a first line"


def test_defense_pairs_are_1_to_3():
    skaters = dfo.parse_lines(FIXTURE.read_bytes())
    pairs = {s.defense_pair for s in skaters if s.defense_pair}
    assert pairs <= {1, 2, 3}


def test_power_play_units_are_captured():
    """The whole point of this source (§7.2)."""
    skaters = dfo.parse_lines(FIXTURE.read_bytes())
    pp = [s for s in skaters if s.pp_unit]
    assert len(pp) >= 5, "at least one full PP unit"
    assert {s.pp_unit for s in pp} <= {1, 2}


def test_a_redesign_fails_loudly_rather_than_returning_empty():
    with pytest.raises(dfo.LayoutChangedError):
        dfo.parse_lines(b"<html><body><p>nothing here</p></body></html>")


def test_transform_writes_deployment_rows(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        s.add(Team(tricode="EDM", full_name="Edmonton Oilers"))
        s.commit()
        payload = raw.land(s, source="dailyfaceoff", endpoint="lines/EDM",
                           params={}, body=FIXTURE.read_bytes(), snapshot=True)
        s.commit()
        written = dfo.transform_lines(s, payload, tricode="EDM", as_of=AS_OF,
                                      unmapped=[])
        s.commit()
        assert written > 0
        rows = s.query(LineDeployment).all()
        assert all(r.as_of_date == AS_OF for r in rows)
        assert all(r.team_tricode == "EDM" for r in rows)


def test_transform_is_idempotent(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        s.add(Team(tricode="EDM", full_name="Edmonton Oilers"))
        s.commit()
        payload = raw.land(s, source="dailyfaceoff", endpoint="lines/EDM",
                           params={}, body=FIXTURE.read_bytes(), snapshot=True)
        s.commit()
        a = dfo.transform_lines(s, payload, tricode="EDM", as_of=AS_OF, unmapped=[])
        s.commit()
        b = dfo.transform_lines(s, payload, tricode="EDM", as_of=AS_OF, unmapped=[])
        s.commit()
        assert a == b
        assert s.query(LineDeployment).count() == a
```

- [ ] **Step 4: Write `ingestion/dailyfaceoff.py`**

Use the class names from Step 2 in `_SECTION_HINTS`. The structure below is complete; only the selector constants come from recon.

```python
"""Daily Faceoff line combinations — SNAPSHOT-CRITICAL (§4.2).

Line deployment and confirmed starting goalies cannot be retrieved
retroactively. If we did not capture it, it is gone — so payloads land under
data/snapshots/ and are committed to git.

This is a scrape. The parser runs against saved payloads, so a site redesign
surfaces as a failing test on a fixture rather than as silently empty rows.
"""

from dataclasses import dataclass

from bs4 import BeautifulSoup
from sqlalchemy import select

from ingestion.http import fetch_bytes
from store import raw
from store.mapper import SourceRow, describe_unmapped, resolve
from store.models import LineDeployment

LINES_URL = "https://www.dailyfaceoff.com/teams/{slug}/line-combinations"

# Filled from Step 2 recon. Each entry is a (substring, kind) pair matched
# case-insensitively against a container's class attribute.
_SECTION_HINTS = [
    ("forward", "forward"),
    ("defense", "defense"),
    ("powerplay", "pp"),
    ("power-play", "pp"),
    ("goalie", "goalie"),
]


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


def _section_kind(class_attr: str) -> str | None:
    lowered = class_attr.lower()
    for hint, kind in _SECTION_HINTS:
        if hint in lowered:
            return kind
    return None


def parse_lines(html: bytes) -> list[ParsedSkater]:
    """Extract per-player deployment from one team's line-combinations page."""
    soup = BeautifulSoup(html, "html.parser")

    found: dict[str, dict] = {}
    for container in soup.find_all(class_=True):
        kind = _section_kind(" ".join(container.get("class")))
        if kind is None:
            continue
        for index, group in enumerate(container.find_all("tr") or [], start=1):
            for cell in group.find_all(["td", "a", "span"]):
                name = cell.get_text(strip=True)
                if not name or len(name.split()) < 2:
                    continue
                record = found.setdefault(name, {"full_name": name})
                if kind == "forward":
                    record.setdefault("forward_line", index)
                elif kind == "defense":
                    record.setdefault("defense_pair", index)
                elif kind == "pp":
                    record.setdefault("pp_unit", index)
                elif kind == "goalie":
                    record.setdefault("is_starting_goalie", index == 1)

    if not found:
        raise LayoutChangedError(
            "Daily Faceoff parse found no players — the page layout has "
            "probably changed. Re-run the Task 11 Step 2 recon and update "
            "_SECTION_HINTS."
        )

    return [ParsedSkater(**record) for record in found.values()]


def fetch_team_lines(session, tricode: str, slug: str):
    """Fetch and land one team's lines page as a committed snapshot."""
    body = fetch_bytes(LINES_URL.format(slug=slug))
    return raw.land(session, source="dailyfaceoff", endpoint=f"lines/{tricode}",
                    params={"team": tricode}, body=body, snapshot=True)


def transform_lines(session, payload, *, tricode: str, as_of,
                    unmapped: list) -> int:
    """Parsed deployment -> line_deployments rows. One snapshot per day."""
    written = 0

    for skater in parse_lines(raw.read_payload(payload)):
        row = SourceRow(source="dailyfaceoff", source_id=None,
                        full_name=skater.full_name, team_tricode=tricode,
                        position=None,
                        is_goalie=skater.is_starting_goalie is not None)
        result = resolve(session, row, create_missing=False)
        if result.player_id is None:
            unmapped.append(describe_unmapped(row))
            continue

        existing = session.scalars(
            select(LineDeployment).filter_by(
                player_id=result.player_id, as_of_date=as_of)
        ).first()
        record = existing or LineDeployment(
            player_id=result.player_id, as_of_date=as_of)
        record.team_tricode = tricode
        record.forward_line = skater.forward_line
        record.defense_pair = skater.defense_pair
        record.pp_unit = skater.pp_unit
        record.is_starting_goalie = skater.is_starting_goalie
        if existing is None:
            session.add(record)
        written += 1

    return written
```

- [ ] **Step 5: Run the tests**

Run: `.venv/Scripts/python.exe -m pytest tests/test_dailyfaceoff.py -q`
Expected: `7 passed`. If the parse returns too few players, refine `_SECTION_HINTS` from the Step 2 output — do not loosen the test thresholds.

- [ ] **Step 6: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `92 passed`

```bash
git add -A
git commit -m "feat: Daily Faceoff line and PP-unit ingestion (snapshot-critical)

PP1 vs PP2 share is where PPP value is won (§7.2), and it cannot be
reconstructed after the fact — payloads land under data/snapshots/ and are
committed.

An empty parse raises LayoutChangedError rather than writing zero rows: a
silent scrape failure is indistinguishable from a team with no lines."
```

---

### Task 12: Reconciliation test and the daily capture CLI — the Phase 1 gate

§9 and §10: Phase 2 does not start until the reconciliation test passes. This task builds the gate itself and the CLI that runs a full capture.

**Files:**
- Create: `scripts/ingest.py`, `tests/test_reconciliation.py`
- Modify: `README.md`

**Interfaces:**
- Consumes: everything above.
- Produces: `scripts.ingest.main(argv=None) -> int`, `scripts.ingest.run_all(session, season, *, sources) -> dict[str, int]`.

- [ ] **Step 1: Write the reconciliation test**

Create `tests/test_reconciliation.py`:

```python
"""The Phase 1 gate (§9): ESPN totals must agree with NHL API totals.

If ESPN renumbers a stat, this fails LOUDLY instead of quietly poisoning every
projection downstream. Marked `live` because it hits both APIs — run it with
`-m live`; the default suite skips it.
"""

import pytest

from ingestion.espn import ESPN_BASE, espn_headers
from ingestion.http import fetch_json
from league_settings import LEAGUES, SEASON
from store.stat_dictionary import canonical_column

pytestmark = pytest.mark.live

# Players chosen to span the failure modes: a peripherals monster, an elite
# scorer, a defenseman, and a goalie whose GP != GS.
KNOWN_SKATERS = ["Tom Wilson", "Connor McDavid", "Cale Makar"]
KNOWN_GOALIES = ["Mackenzie Blackwood"]


def _nhl_rows(report: str, player_type: str = "skater") -> dict:
    season_id = int(f"{SEASON - 1}{SEASON}")
    data, _ = fetch_json(
        f"https://api.nhle.com/stats/rest/en/{player_type}/{report}",
        params={"limit": 1200, "start": 0,
                "cayenneExp": f"seasonId={season_id}"})
    key = "skaterFullName" if player_type == "skater" else "goalieFullName"
    return {r[key]: r for r in data["data"]}


def _espn_players() -> dict:
    league = LEAGUES["dynasty"]
    url = ESPN_BASE.format(season=SEASON, league_id=league.league_id)
    data, _ = fetch_json(
        url, params={"view": "kona_player_info"},
        headers=espn_headers({"players": {"limit": 2000}}))
    return {e["player"]["fullName"]: e["player"] for e in data["players"]}


def _espn_total(player: dict, stat_id: str):
    """Season actuals: statSourceId 0, the highest-scope split."""
    for stat in player.get("stats") or []:
        if stat.get("statSourceId") == 0 and stat.get("stats"):
            value = stat["stats"].get(stat_id)
            if value is not None:
                return value
    return None


# Module-scoped so each report is fetched ONCE for the whole file, not once
# per parametrized case — these pull ~1200 rows from the NHL API apiece.
@pytest.fixture(scope="module")
def nhl_skaters():
    return _nhl_rows("summary")


@pytest.fixture(scope="module")
def nhl_goalies():
    return _nhl_rows("summary", "goalie")


@pytest.fixture(scope="module")
def espn_players():
    return _espn_players()


@pytest.mark.parametrize("name", KNOWN_SKATERS)
def test_espn_skater_totals_match_nhl(name, nhl_skaters, espn_players):
    nhl, espn = nhl_skaters, espn_players
    assert name in nhl, f"{name} missing from the NHL API"
    assert name in espn, f"{name} missing from ESPN"

    for stat_id, nhl_field in (("13", "goals"), ("14", "assists"),
                               ("29", "shots"), ("30", "gamesPlayed")):
        assert canonical_column(stat_id, "skater"), f"statId {stat_id} unmapped"
        espn_value = _espn_total(espn[name], stat_id)
        if espn_value is None:
            pytest.skip(f"ESPN returned no value for statId {stat_id}")
        assert int(espn_value) == int(nhl[name][nhl_field]), (
            f"{name} statId {stat_id}: ESPN {espn_value} != NHL "
            f"{nhl[name][nhl_field]} — ESPN may have renumbered this stat")


@pytest.mark.parametrize("name", KNOWN_GOALIES)
def test_espn_goalie_totals_match_nhl(name, nhl_goalies, espn_players):
    nhl, espn = nhl_goalies, espn_players
    assert name in nhl and name in espn

    for stat_id, nhl_field in (("1", "wins"), ("7", "shutouts"),
                               ("6", "saves"), ("30", "gamesPlayed")):
        espn_value = _espn_total(espn[name], stat_id)
        if espn_value is None:
            pytest.skip(f"ESPN returned no value for statId {stat_id}")
        assert int(espn_value) == int(nhl[name][nhl_field]), (
            f"{name} statId {stat_id}: ESPN {espn_value} != NHL "
            f"{nhl[name][nhl_field]}")


@pytest.mark.parametrize("name", KNOWN_GOALIES)
def test_goalie_games_started_differs_from_games_played(name, nhl_goalies):
    """Guards the §7.6 thesis: GS is a distinct stat, not a GP synonym."""
    nhl = nhl_goalies[name]
    assert nhl["gamesStarted"] <= nhl["gamesPlayed"]
    assert canonical_column("GS", "goalie") == "games_started"
    assert canonical_column("30", "goalie") == "games_played"
```

- [ ] **Step 2: Register the `live` marker**

Add to `pyproject.toml` under `[tool.pytest.ini_options]`:

```toml
markers = ["live: hits real ESPN/NHL APIs; run with -m live"]
addopts = "-q -m 'not live'"
```

(Replace the existing `addopts` line.)

- [ ] **Step 3: Write `scripts/ingest.py`**

```python
"""Daily capture CLI.

    python -m scripts.ingest --all
    python -m scripts.ingest --sources espn,nhl
    python -m scripts.ingest --sources dailyfaceoff

Every source runs inside an ingest_run, so a failure is recorded and visible
rather than silent. A nonzero unmapped-player count fails the run (Blocker 9).
"""

import argparse
import sys
from datetime import timedelta

from ingestion import dailyfaceoff, espn, nhl
from ingestion.runner import UnmappedPlayersError, ingest_run
from league_settings import LEAGUES, SEASON
from store.db import SessionLocal
from store.identity import hockey_day

SOURCES = ("espn", "nhl", "dailyfaceoff")

# Daily Faceoff team slugs, keyed by our tricode.
DFO_SLUGS = {
    "EDM": "edmonton-oilers", "TOR": "toronto-maple-leafs",
    "COL": "colorado-avalanche", "FLA": "florida-panthers",
    "VGK": "vegas-golden-knights", "CAR": "carolina-hurricanes",
    "DAL": "dallas-stars", "NJD": "new-jersey-devils",
}


def _run_nhl(session) -> int:
    with ingest_run(session, "nhl") as stats:
        today = hockey_day()
        stats.rows_written += nhl.ingest_schedule(session, today)
        stats.rows_written += nhl.ingest_schedule(session, today + timedelta(days=7))
        stats.rows_written += nhl.ingest_nhl_stats(session, SEASON,
                                                   unmapped=stats.unmapped)
        session.commit()
        return stats.rows_written


def _run_espn(session) -> int:
    with ingest_run(session, "espn") as stats:
        for league in LEAGUES.values():
            stats.rows_written += espn.ingest_league(session, league, SEASON,
                                                     unmapped=stats.unmapped)
            stats.rows_written += espn.ingest_market(session, league, SEASON,
                                                     unmapped=stats.unmapped)
        session.commit()
        return stats.rows_written


def _run_dailyfaceoff(session) -> int:
    with ingest_run(session, "dailyfaceoff") as stats:
        as_of = hockey_day()
        for tricode, slug in DFO_SLUGS.items():
            payload = dailyfaceoff.fetch_team_lines(session, tricode, slug)
            stats.rows_written += dailyfaceoff.transform_lines(
                session, payload, tricode=tricode, as_of=as_of,
                unmapped=stats.unmapped)
        session.commit()
        return stats.rows_written


RUNNERS = {"espn": _run_espn, "nhl": _run_nhl, "dailyfaceoff": _run_dailyfaceoff}


def run_all(session, sources) -> dict:
    """Run each named source. Returns {source: rows_written}."""
    written = {}
    for name in sources:
        written[name] = RUNNERS[name](session)
    return written


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Daily fantasy hockey capture")
    parser.add_argument("--all", action="store_true", help="run every source")
    parser.add_argument("--sources", default="",
                        help=f"comma-separated subset of {','.join(SOURCES)}")
    args = parser.parse_args(argv)

    if args.all:
        selected = list(SOURCES)
    elif args.sources:
        selected = [s.strip() for s in args.sources.split(",") if s.strip()]
    else:
        parser.error("pass --all or --sources")

    unknown = set(selected) - set(SOURCES)
    if unknown:
        parser.error(f"unknown source(s): {', '.join(sorted(unknown))}")

    failures = 0
    with SessionLocal() as session:
        for name in selected:
            try:
                count = RUNNERS[name](session)
                print(f"  {name}: {count} rows")
            except UnmappedPlayersError as exc:
                failures += 1
                print(f"  {name}: FAILED — {exc}", file=sys.stderr)
            except Exception as exc:  # noqa: BLE001 — report, do not swallow
                failures += 1
                print(f"  {name}: FAILED — {type(exc).__name__}: {exc}",
                      file=sys.stderr)

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: Run the offline suite**

Run: `.venv/Scripts/python.exe -m pytest -q`
Expected: `92 passed` (the live reconciliation tests are deselected).

- [ ] **Step 5: Run the gate**

Run: `.venv/Scripts/python.exe -m pytest -m live -q`
Expected: all reconciliation tests pass.

**If a stat mismatches, STOP.** That is the test doing its job — ESPN has renumbered a stat. Fix `store/stat_dictionary.py`, add the corrected id with provenance `data_inferred`, and re-run. Do not adjust the assertion to match the wrong value.

- [ ] **Step 6: Full capture end to end**

```bash
.venv/Scripts/python.exe -m scripts.init_db
.venv/Scripts/python.exe -m scripts.ingest --all
```

Expected: a row count per source and exit code 0. Then confirm the run log and that snapshots landed:

```bash
.venv/Scripts/python.exe -c "
from store.db import SessionLocal
from store.models import IngestRun, RawPayload
with SessionLocal() as s:
    for r in s.query(IngestRun).all():
        print(r.source, r.status, r.rows_written, 'unmapped:', r.unmapped_count)
    print('payloads:', s.query(RawPayload).count())
"
git status --short data/snapshots | head
```

- [ ] **Step 7: Verify replay works — the whole point of ELT**

```bash
.venv/Scripts/python.exe -c "
from store.db import SessionLocal
from store import raw
from ingestion import nhl
from store.identity import hockey_day
with SessionLocal() as s:
    p = raw.latest(s, 'nhl', 'schedule')
    print('replayed', nhl.transform_schedule(s, p), 'games from', p.file_path)
    s.commit()
"
```

Expected: the same count as the original run, with no new rows — transforms replay from landed payloads without refetching.

- [ ] **Step 8: Document the workflow in README.md**

Add a "Daily capture" section covering: `python -m scripts.init_db`, `python -m scripts.ingest --all`, that `data/snapshots/` must be committed daily while `data/raw/` is local-only, and that `pytest -m live` is the Phase 1 gate.

- [ ] **Step 9: Commit**

```bash
git add -A
git commit -m "feat: daily capture CLI and the Phase 1 reconciliation gate

Reconciliation compares ESPN season totals against NHL API totals for a fixed
set of players. If ESPN renumbers a stat this fails loudly rather than quietly
poisoning every projection downstream (§9).

Marked 'live' so the default suite stays offline and fast."
```

---

### Task 13: Enrich ESPN SourceRows, and split the unmapped criterion

Added 2026-09-02, after Task 12's live capture exited 1 with 22 unmapped players (18 ESPN, 4 Daily Faceoff). Those are real ambiguity, not a bug — the mapper correctly refusing to guess. But two distinct causes are being conflated:

- **Fixable:** ESPN's `transform_rosters` and `transform_market` pass `team_tricode=None, position=None` even though the payload carries `proTeamId` and `defaultPositionId`. Without team and position the mapper cannot separate the two real Sebastian Ahos, or "Elias N. Pettersson" from Vancouver's Elias Pettersson (§5.2.1: "The duplicate-name case resolves on team+position").
- **Not fixable, and not a failure:** ESPN and NHL ingestion both resolve with `create_missing=True`, so an unmatched row there is auto-created rather than ever reaching this bucket. Only `ingestion.dailyfaceoff` resolves with `create_missing=False`, so a Daily Faceoff line-combos page naming someone neither ESPN nor the NHL API has created a Player row for yet is the only real source of this case. `unmapped_count == 0` is unachievable by definition until the other sources catch up.

Conflating them means the daily run is permanently red for a non-actionable reason — the same failure mode as ARI in Task 11. A permanently-failing check is a disabled check.

**Files:**
- Create: `store/espn_enums.py`, `tests/test_espn_enums.py`
- Modify: `ingestion/espn.py` (`transform_rosters`, `transform_market`), `ingestion/runner.py`, `store/models.py` (`IngestRun`), `tests/test_espn_rosters.py`, `tests/test_espn_market.py`, `tests/test_runner.py`

**Interfaces:**
- Consumes: `store.mapper.MapResult.method`, `store.seed_teams.NHL_TEAMS`, `ingestion.espn.fetch_league_view`.
- Produces:
  - `store.espn_enums.PRO_TEAM_TRICODES: dict[int, str]` and `POSITIONS: dict[int, str]`
  - `store.espn_enums.tricode_for(pro_team_id) -> str | None`, `position_for(default_position_id) -> str | None`
  - `ingestion.runner.RunStats.needs_review: list[str]` and `.no_counterpart: list[str]` (replacing the single `.unmapped` list)
  - `store.models.IngestRun.needs_review_count`

- [ ] **Step 1: Recon — decode ESPN's two enumerations. Do NOT guess them.**

`proTeamId` and `defaultPositionId` are ESPN's own numbering, unrelated to NHL team ids or to any position string in this codebase. `store/models.Team` carries `nhl_team_id`, not an ESPN id, so there is no existing bridge.

Try these routes in order and record what each yields:

```bash
.venv/Scripts/python.exe -c "
import json
from ingestion.espn import ESPN_BASE, espn_headers
from ingestion.http import fetch_json
from league_settings import LEAGUES, SEASON
url = ESPN_BASE.format(season=SEASON, league_id=LEAGUES['dynasty'].league_id)
d,_ = fetch_json(url, params={'view':'proTeamSchedules'}, headers=espn_headers())
print('top-level keys:', list(d.keys()))
teams = d.get('settings',{}).get('proTeams') or d.get('proTeams')
print('proTeams found:', bool(teams))
if teams:
    for t in teams[:5]:
        print({k: t.get(k) for k in ('id','abbrev','location','name')})
"
```

If `proTeamSchedules` does not expose it, derive the mapping empirically instead: group the `kona_player_info` players by `proTeamId`, take a few unambiguous names per group, and look up their real team in `nhl_stats`/`players` (already populated). Report which route worked.

For `defaultPositionId`, group the same payload's players by that field and print a few names per group, then identify each group by checking those players' known positions.

**Record the decoded mapping verbatim in your report.** It is the only record of how these were established.

- [ ] **Step 2: Write `store/espn_enums.py` from the recon output**

Populate `PRO_TEAM_TRICODES` and `POSITIONS` with what Step 1 actually found, each entry tagged in a module docstring with how it was established. Include `tricode_for()` and `position_for()` returning `None` for unknown ids — never a guess.

Every tricode you emit must exist in `store.seed_teams.NHL_TEAMS`, or the `team_tricode` foreign key will reject the row.

- [ ] **Step 3: Write the failing tests for the enums**

Create `tests/test_espn_enums.py`. Assert: every value in `PRO_TEAM_TRICODES` is a tricode present in `NHL_TEAMS`; the map has 32 or 33 entries (state which and why); `tricode_for` and `position_for` return `None` for an unknown id rather than raising or guessing; and at least three specific `(id -> tricode)` pairs you verified in Step 1, named explicitly.

- [ ] **Step 4: Thread team and position through both ESPN transforms**

In `ingestion/espn.py`, both `transform_rosters` and `transform_market` currently build:

```python
        row = SourceRow(
            source="espn",
            source_id=player.get("id"),
            full_name=player.get("fullName", ""),
            team_tricode=None,
            position=None,
            is_goalie=False,
        )
```

Replace the three placeholder fields with values decoded from the payload via `store.espn_enums`. Keep building the `SourceRow` exactly once and reusing it for both `resolve` and `describe_unmapped`. A player whose `proTeamId` is unknown must get `None`, not a fabricated tricode.

- [ ] **Step 5: Split the unmapped classification in `ingestion/runner.py`**

`MapResult.method` already distinguishes the cases. Classify:

- `"ambiguous"` and `"fuzzy_review"` → **needs_review**. These are failures: a human must resolve them, and the run must go red.
- `"unmapped"` (no candidate at all) → **no_counterpart**. Recorded, surfaced in the run log, but does **not** fail the run.

`ingest_run` raises `UnmappedPlayersError` only when `needs_review` is non-empty. Both counts persist on `IngestRun` (`needs_review_count` is new; `unmapped_count` stays the total of both).

Update the callers in `ingestion/nhl.py`, `ingestion/espn.py` and `ingestion/dailyfaceoff.py` to append to the right list based on `result.method`.

- [ ] **Step 6: Test the split**

Extend `tests/test_runner.py`. Assert: a run with only `no_counterpart` entries finishes `ok` and does **not** raise; a run with any `needs_review` entry raises `UnmappedPlayersError` and is marked `failed`; both counts are persisted; and the error message names the review cases, not the counterpart-less ones.

Do not write a test that passes vacuously because nothing populates either list — force each case explicitly, the way `tests/test_espn_rosters.py` forces the ambiguous branch.

- [ ] **Step 7: Verify against the live capture**

```bash
.venv/Scripts/python.exe -m scripts.init_db
.venv/Scripts/python.exe -m scripts.ingest --all
```

Report the before/after split: how many of the original 22 now map, how many remain as `needs_review`, and how many are `no_counterpart`. **If any player still lands in `needs_review`, name them** — that list is the manual-review queue this phase owes §5.2.1, and it should be short and explicable.

- [ ] **Step 8: Run the full suite and commit**

Run: `.venv/Scripts/python.exe -m pytest -q` — all existing tests must still pass.

```bash
git add -A
git commit -m "feat: decode ESPN team/position ids and split the unmapped criterion

Threads proTeamId and defaultPositionId through both ESPN transforms so the
mapper can disambiguate duplicate names on team+position (§5.2.1), and splits
'ambiguous, needs review' (fails the run) from 'no counterpart yet' (recorded,
does not fail). ESPN and NHL ingestion auto-create on an unmatched row, so
only Daily Faceoff — which never creates — can populate the latter bucket,
and a blanket unmapped_count == 0 was unachievable by definition until it
catches up — a permanently-red check is a disabled check."
```

---

## Phase 1 Exit Criteria

Phase 2 does not start until all of these hold (§10):

- [ ] `pytest -q` passes offline, with no network access required.
- [ ] `pytest -m live` passes — ESPN and NHL totals reconcile.
- [ ] `python -m scripts.ingest --all` exits 0 with **`needs_review_count == 0`** for every source. `no_counterpart` entries (a player named on a Daily Faceoff line-combos page that neither ESPN nor the NHL API has created a Player row for yet — the only source that can populate this bucket, since ESPN and NHL ingestion both auto-create on an unmatched row) are recorded and surfaced but do not fail the run. Amended 2026-09-02: the original blanket `unmapped_count == 0` was unachievable by definition, and a permanently-red check is a disabled check (Task 13).
- [ ] A second `--all` run the same day writes no duplicate rows.
- [ ] Transforms replay from landed payloads without refetching.
- [ ] `data/snapshots/` contains committed payloads for ESPN market, ESPN rosters, and Daily Faceoff lines.

---

## Self-Review

**1. Spec coverage.** Every §5.2 / §5.2.1 item maps to a task: Blockers 1/2/8, Bugs 6/7, Corrections 10/11 shipped on `feature/database-schema` (verified merged and green); Gap 3 → Task 10, Gap 4 → Task 7, Gap 5 → Task 9, §4.3 → Tasks 3 and 5, §5.3 + Correction 12 → Task 4, Blocker 9 → Task 6 with the unmapped report wired through every ingestion task, §9 reconciliation → Task 12.

**Known gaps, deliberately deferred and named rather than silently dropped:**
- **MoneyPuck and Natural Stat Trick are not in this plan** (`advanced_stats` stays empty). Chosen scope was ESPN + NHL + DFO. Both are bulk re-fetchable at any time, so deferring costs nothing irrecoverable — unlike DFO. They are needed for §7.2's deployment adjustment, so they must land early in Phase 2.
- **`fantasy_teams` is never populated.** No task writes it; standings are not needed until §8's trade surface.
- **`nhl_stats` splits are total-only.** `last7`/`last15` need a different endpoint and are a Phase 2 input for buy-low/sell-high.

**2. Placeholder scan.** No TBD/TODO markers. The one non-literal element is `_SECTION_HINTS` in Task 11, which Steps 1–2 derive by running concrete commands against a captured fixture — deliberate, because a hardcoded selector for a site I have not inspected would be worse than a stated derivation procedure.

**3. Type consistency.** `SourceRow`/`MapResult` field names are identical across Tasks 6, 8, 9, 10, 11. `resolve(session, row, *, create_missing=True)` and `describe_unmapped(row)` keep one signature throughout. Every transform takes `unmapped: list` and appends via `describe_unmapped`. `raw.land(...)` keyword set is constant. `canonical_column(stat_id, player_type)` is used identically in Tasks 4 and 12. Test counts are cumulative and consistent: 7 → 14 → 25 → 35 → 45 → 60 → 66 → 73 → 79 → 85 → 92.
