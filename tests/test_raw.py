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


def test_same_day_rerun_of_two_windows_under_one_endpoint_writes_no_duplicates(
        Session, tmp_path, monkeypatch):
    """Reproduces ingestion.nhl._run_nhl's real shape: two different params
    (two schedule windows -- this week / next week) land under the SAME
    (source, endpoint). Comparing only against latest() breaks this: after
    both windows land once, latest() returns whichever was fetched most
    recently, so a same-day re-run of the OTHER (now-not-latest) window
    hash-mismatches against it and writes a duplicate row pointing at a file
    that already exists on disk -- doubling raw_payloads on every re-run
    without ever changing the actual data."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        window_a = {"date": "2026-09-01"}
        window_b = {"date": "2026-09-08"}
        body_a = b"window-a-body"
        body_b = b"window-b-body"

        # Run 1: both windows land under the same (source, endpoint).
        a1 = raw.land(s, source="nhl", endpoint="schedule", params=window_a, body=body_a)
        s.commit()
        b1 = raw.land(s, source="nhl", endpoint="schedule", params=window_b, body=body_b)
        s.commit()
        assert s.query(RawPayload).count() == 2

        # Run 2, same day: both windows re-fetched with UNCHANGED content.
        a2 = raw.land(s, source="nhl", endpoint="schedule", params=window_a, body=body_a)
        s.commit()
        b2 = raw.land(s, source="nhl", endpoint="schedule", params=window_b, body=body_b)
        s.commit()

        assert s.query(RawPayload).count() == 2, (
            "a same-day re-run of two windows sharing one endpoint must not "
            "write duplicate rows"
        )
        assert a2.id == a1.id and a2.file_path == a1.file_path
        assert b2.id == b1.id and b2.file_path == b1.file_path


def test_latest_returns_the_most_recent_payload(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    with Session() as s:
        raw.land(s, source="nhl", endpoint="e", params={}, body=b"old")
        s.commit()
        newest = raw.land(s, source="nhl", endpoint="e", params={}, body=b"new")
        s.commit()
        assert raw.latest(s, "nhl", "e").id == newest.id
        assert raw.latest(s, "nhl", "missing") is None


def test_latest_can_be_narrowed_to_one_season(Session, tmp_path, monkeypatch):
    """A season-2026 backfill lands the same endpoint AFTER today's 2027
    capture. Asking for the newest mTeam without a season returned last
    season's, and the dashboard reported matchup week 20 instead of week 1."""
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    live = raw.land(s, source="espn", endpoint="dynasty/mTeam",
                    params={"league_id": 1, "season": 2027, "view": "mTeam"},
                    body=b'{"status": {"currentMatchupPeriod": 1}}')
    backfill = raw.land(s, source="espn", endpoint="dynasty/mTeam",
                        params={"league_id": 1, "season": 2026, "view": "mTeam"},
                        body=b'{"status": {"currentMatchupPeriod": 20}}')
    s.commit()
    assert raw.latest(s, "espn", "dynasty/mTeam").id == backfill.id   # the trap
    assert raw.latest(s, "espn", "dynasty/mTeam", params={"season": 2027}).id == live.id
    assert raw.latest(s, "espn", "dynasty/mTeam", params={"season": 2025}) is None
