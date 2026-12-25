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
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date
from pathlib import Path

from sqlalchemy import select

from store.identity import hockey_day
from store.models import RawPayload

_REPO_ROOT = Path(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DATA_ROOT = _REPO_ROOT / "data"


def _safe(text: str) -> str:
    """Make an endpoint string safe for a filename."""
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in text).strip("-")


class ReplayMiss(LookupError):
    """A replay asked for an endpoint nothing has ever landed.

    Loud on purpose. Silently skipping would make `--replay` report success
    while re-deriving only part of the DB, which is worse than not having it.
    """


_replaying: ContextVar[bool] = ContextVar("replaying", default=False)


@contextmanager
def replaying():
    """Serve land_or_replay() from the newest landed payload, fetch nothing."""
    token = _replaying.set(True)
    try:
        yield
    finally:
        _replaying.reset(token)


def is_replaying() -> bool:
    """True inside replaying(). For the one source that cannot express itself
    as a land_or_replay() call -- see ingestion/nhl_edge.py."""
    return _replaying.get()


def land_or_replay(session, *, source: str, endpoint: str, params: dict,
                   fetch, snapshot: bool = False) -> RawPayload:
    """Fetch and land, or during a replay return what was landed before.

    The indirection sits here, at the one boundary every source crosses, rather
    than in a parallel set of replay-only transform drivers. That is what makes
    `--replay` total: a source replays through exactly the code path it
    ingests through, so the two cannot drift. `fetch` is a zero-argument
    callable so the network work is not even built during a replay.
    """
    if _replaying.get():
        payload = latest(session, source, endpoint, params)
        if payload is None:
            raise ReplayMiss(
                f"nothing landed for {source}/{endpoint} {params} -- "
                f"run an ingest before replaying it")
        return payload
    return land(session, source=source, endpoint=endpoint, params=params,
                body=fetch(), snapshot=snapshot)


def payload_day(payload: RawPayload) -> date:
    """The hockey day a payload was captured on -- what a replay pins the
    clock to, so re-derived rows carry the capture's date and not today's."""
    return payload.fetched_at.date()


def land(session, *, source: str, endpoint: str, params: dict,
         body: bytes, snapshot: bool = False) -> RawPayload:
    """Write a payload to disk and index it. Idempotent on content.

    Dedupes on (source, endpoint, params, content_hash) across ALL prior rows
    for this (source, endpoint) — not just the newest one (`latest()`).
    `ingestion.nhl._run_nhl` lands two schedule windows under the SAME
    endpoint "schedule" with different params (this week / next week): with a
    latest()-only comparison, a same-day re-run of window A hash-matches
    against A's own last row only if A's row happens to still BE the newest
    — but window B's re-run landed in between, so `latest()` returns B's row,
    A's re-fetch mismatches its hash, and a duplicate row gets written
    pointing at a file that's already on disk. Comparing against every row
    for this (source, endpoint) — scoped further by params, since two
    different params could coincidentally produce identical bytes — finds
    the one that actually matches regardless of what ran most recently.
    Caller still commits.
    """
    digest = hashlib.sha256(body).hexdigest()
    params_json = json.dumps(params, sort_keys=True)

    existing = session.scalars(
        select(RawPayload)
        .where(
            RawPayload.source == source,
            RawPayload.endpoint == endpoint,
            RawPayload.params_json == params_json,
            RawPayload.content_hash == digest,
        )
        .order_by(RawPayload.fetched_at.desc(), RawPayload.id.desc())
        .limit(1)
    ).first()
    if existing is not None:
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
        params_json=params_json,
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


def latest(session, source: str, endpoint: str,
           params: dict | None = None) -> RawPayload | None:
    """The most recently fetched payload for this source/endpoint, or None.

    `params` narrows it to payloads fetched with those parameters. The endpoint
    alone is not enough once a backfill runs: `ingest --season 2026` lands the
    SAME endpoint for last season after today's capture, so "newest" silently
    became last season's -- which is how the dashboard came to report matchup
    week 20 (2025-26's last) instead of week 1.
    """
    query = (select(RawPayload)
             .where(RawPayload.source == source, RawPayload.endpoint == endpoint)
             .order_by(RawPayload.fetched_at.desc(), RawPayload.id.desc()))
    if not params:
        return session.scalars(query.limit(1)).first()
    for payload in session.scalars(query):
        stored = json.loads(payload.params_json or "{}")
        if all(stored.get(k) == v for k, v in params.items()):
            return payload
    return None
