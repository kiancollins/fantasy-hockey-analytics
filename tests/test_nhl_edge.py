"""ingestion/nhl_edge.py -- NHL Edge tracking stats, parsed from REAL payloads
captured 2026-10-02 (McDavid and Shesterkin, 2025-26; McDavid 2026-27)."""

import io
import json
import urllib.error
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select

from ingestion import nhl_edge
from store import raw
from store.models import EdgeStat, EspnRoster, Player, Team
from store.seed_teams import NHL_TEAMS

FIX = Path(__file__).parent / "fixtures"
SKATER = json.loads((FIX / "edge_skater_mcdavid_20252026.json").read_text("utf-8"))
SKATER_NOW = json.loads((FIX / "edge_skater_mcdavid_20262027.json").read_text("utf-8"))
GOALIE = json.loads((FIX / "edge_goalie_shesterkin_20252026.json").read_text("utf-8"))
ZONE = json.loads((FIX / "edge_zone_mcdavid_20252026.json").read_text("utf-8"))
G5V5 = json.loads((FIX / "edge_5v5_shesterkin_20252026.json").read_text("utf-8"))
G5V5_NOW = json.loads((FIX / "edge_5v5_shesterkin_20262027.json").read_text("utf-8"))
BODY = {("skater", "detail"): SKATER, ("skater", "zone-time"): ZONE,
        ("goalie", "detail"): GOALIE, ("goalie", "5v5-detail"): G5V5}
DAY = date(2026, 10, 2)


def test_the_season_id_is_the_nhls_eight_digit_form():
    assert nhl_edge.season_id(2026) == "20252026"


def test_skater_metrics_come_from_the_real_payload():
    m = nhl_edge.skater_metrics(SKATER)
    assert m["speed_max"] == (24.6119, 0.9967, 22.1684)          # mph, not km/h
    assert m["bursts_over_20"] == (681, 1.0, 75.2)
    assert m["distance_total"][0] == pytest.approx(330.2671)    # miles
    assert m["shot_speed_max"][:2] == (82.05, 0.3098)
    assert m["oz_pct"] == (0.47687929, 0.9788235294118, 0.43087924)
    assert (m["shots_all"][0], m["goals_all"][0]) == (306, 48)
    assert m["shots_high"][0] == 120 and m["goals_high"][0] == 26


def test_goalie_metrics_come_from_the_real_payload():
    m = nhl_edge.goalie_metrics(GOALIE)
    assert m["gaa"] == (2.49982, 0.8983, 2.9917)
    assert m["games_above_900"][:2] == (0.6275, 0.8983)
    assert m["save_pct_all"] == (0.911579, 0.9322, 0.89585)
    assert m["save_pct_high"][0] == pytest.approx(0.843, abs=1e-3)
    assert "speed_max" not in m


def test_zone_starts_and_zone_time_by_strength_come_from_the_real_payload():
    m = nhl_edge.zone_metrics(ZONE)
    assert m["oz_start_pct"] == (0.4407, 0.9537, None)        # no league avg sent
    assert m["dz_start_pct"][:2] == (0.2476, 0.9383)
    assert m["oz_pct_pp"] == (0.63524141, 0.95625, 0.55503782)
    # Defensive-zone percentiles arrive already flipped (less is better) and
    # are stored as sent: 22.8% PP defensive-zone time is the 97th.
    assert m["dz_pct_pp"][:2] == (0.22844573, 0.965625)
    assert {"oz_pct_all", "oz_pct_es", "oz_pct_pk"} <= set(m)


def test_goalie_5v5_save_pct_comes_from_the_real_payload():
    m = nhl_edge.goalie_5v5_metrics(G5V5)
    assert m["save_pct_5v5"] == (0.9261, 0.9492, 0.904969)
    assert m["save_pct_5v5_close"] == (0.9323, 0.9831, 0.909512)
    assert m["shots_per60_5v5"][0] == pytest.approx(26.4978)
    assert nhl_edge.goalie_5v5_metrics(G5V5_NOW)["save_pct_5v5"][0] is not None


def test_a_metric_the_payload_lacks_is_absent_not_zero():
    data = json.loads(json.dumps(SKATER))
    del data["topShotSpeed"]
    data["sogSummary"] = [loc for loc in data["sogSummary"] if loc["locationCode"] != "high"]
    m = nhl_edge.skater_metrics(data)
    assert "shot_speed_max" not in m and "shots_high" not in m
    assert m["speed_max"][0] == 24.6119


# ------------------------------------------------------------------- fetch

def _http_error(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO())


def test_no_edge_data_is_none_but_other_errors_raise(monkeypatch):
    monkeypatch.setattr(nhl_edge, "fetch_bytes", lambda url: (_ for _ in ()).throw(_http_error(404)))
    assert nhl_edge.fetch(1, 2026, goalie=False) is None
    monkeypatch.setattr(nhl_edge, "fetch_bytes", lambda url: (_ for _ in ()).throw(_http_error(500)))
    with pytest.raises(urllib.error.HTTPError):
        nhl_edge.fetch(1, 2026, goalie=False)


def test_the_url_picks_the_endpoint_by_position(monkeypatch):
    urls = []
    monkeypatch.setattr(nhl_edge, "fetch_bytes", lambda url: urls.append(url) or b"{}")
    nhl_edge.fetch(8478048, 2026, goalie=True)
    nhl_edge.fetch(8478402, 2027, goalie=False)
    nhl_edge.fetch(8478048, 2026, goalie=True, endpoint="5v5-detail")
    nhl_edge.fetch(8478402, 2026, goalie=False, endpoint="zone-time")
    assert urls == [
        "https://api-web.nhle.com/v1/edge/goalie-detail/8478048/20252026/2",
        "https://api-web.nhle.com/v1/edge/skater-detail/8478402/20262027/2",
        "https://api-web.nhle.com/v1/edge/goalie-5v5-detail/8478048/20252026/2",
        "https://api-web.nhle.com/v1/edge/skater-zone-time/8478402/20252026/2"]


# --------------------------------------------------------------- transform

@pytest.fixture
def env(Session, tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    s = Session()
    for tricode, full_name in NHL_TEAMS:
        s.add(Team(tricode=tricode, full_name=full_name))
    s.commit()
    return s


def _player(s, name, *, nhl_id, goalie=False, league=1, as_of=DAY, fa=False):
    p = Player(natural_key=f"k:{name}", full_name=name, normalized_name=name.lower(),
               team_tricode="EDM", primary_position="G" if goalie else "C",
               is_goalie=goalie, nhl_id=nhl_id)
    s.add(p)
    s.flush()
    s.add(EspnRoster(league_id=league, player_id=p.player_id, season=2027,
                     as_of_date=as_of, espn_team_id=None if fa else 3,
                     is_free_agent=fa, lineup_slot="3"))
    s.flush()
    return p


def _land(s, body):
    return raw.land(s, source="nhl_edge", endpoint="skater-detail", params={},
                    body=json.dumps(body).encode())


def test_a_day_is_written_once_and_a_new_day_adds_a_new_snapshot(env):
    s = env
    p = _player(s, "McDavid", nhl_id=8478402)
    payload = _land(s, SKATER_NOW)
    n = nhl_edge.transform(s, payload, player_id=p.player_id, season=2027,
                           goalie=False, as_of=DAY)
    assert n > 0
    nhl_edge.transform(s, payload, player_id=p.player_id, season=2027,
                       goalie=False, as_of=DAY)                          # re-run same day
    s.flush()
    assert len(s.scalars(select(EdgeStat)).all()) == n
    nhl_edge.transform(s, payload, player_id=p.player_id, season=2027,
                       goalie=False, as_of=date(2026, 10, 3))
    s.flush()
    assert len(s.scalars(select(EdgeStat)).all()) == 2 * n


# ----------------------------------------------------------------- ingest

def _fake_fetch(monkeypatch, calls, *, missing=()):
    def fetch(nhl_id, season, *, goalie, endpoint="detail"):
        calls.append((nhl_id, season, goalie, endpoint))
        if nhl_id in missing:
            return None
        return json.dumps(BODY[("goalie" if goalie else "skater", endpoint)]).encode()
    monkeypatch.setattr(nhl_edge, "fetch", fetch)


def test_who_is_asked_about(env, monkeypatch):
    """Everyone on a roster or the free-agent list in the NEWEST capture of
    each league, with an NHL id -- goalies on the goalie endpoint."""
    s = env
    _player(s, "Skater", nhl_id=1)
    _player(s, "Goalie", nhl_id=2, goalie=True)
    _player(s, "Free agent", nhl_id=3, fa=True, league=2)
    _player(s, "No NHL id", nhl_id=None)
    _player(s, "Dropped", nhl_id=5, as_of=date(2026, 9, 28))              # older capture
    s.commit()
    calls = []
    _fake_fetch(monkeypatch, calls)
    nhl_edge.ingest_edge(s, [(2027, True)], as_of=DAY, workers=1)
    assert sorted(calls) == [(1, 2027, False, "detail"), (1, 2027, False, "zone-time"),
                             (2, 2027, True, "5v5-detail"), (2, 2027, True, "detail"),
                             (3, 2027, False, "detail"), (3, 2027, False, "zone-time")]


def test_a_finished_season_is_fetched_once_the_live_one_every_day(env, monkeypatch):
    s = env
    _player(s, "Skater", nhl_id=1)
    s.commit()
    calls = []
    _fake_fetch(monkeypatch, calls)
    nhl_edge.ingest_edge(s, [(2026, False), (2027, True)], as_of=DAY, workers=1)
    s.commit()
    nhl_edge.ingest_edge(s, [(2026, False), (2027, True)], as_of=date(2026, 10, 3),
                         workers=1)
    once = [(1, 2026, False, "detail"), (1, 2026, False, "zone-time")]
    daily = [(1, 2027, False, "detail"), (1, 2027, False, "zone-time")]
    assert sorted(calls) == sorted(once + daily + daily)


def test_a_new_endpoint_is_backfilled_for_a_finished_season(env, monkeypatch):
    """A player who already has 2025-26 detail rows (fetched before zone starts
    existed) still gets his zone starts -- "fetched once" is per endpoint."""
    s = env
    p = _player(s, "Skater", nhl_id=1)
    s.add(EdgeStat(player_id=p.player_id, season=2026, metric="speed_max", value=24.0,
                   as_of_date=date(2026, 10, 1)))
    s.commit()
    calls = []
    _fake_fetch(monkeypatch, calls)
    nhl_edge.ingest_edge(s, [(2026, False)], as_of=DAY, workers=1)
    assert calls == [(1, 2026, False, "zone-time")]


def test_a_404_writes_nothing(env, monkeypatch):
    s = env
    _player(s, "Rookie", nhl_id=9)
    s.commit()
    _fake_fetch(monkeypatch, [], missing={9})
    assert nhl_edge.ingest_edge(s, [(2026, False)], as_of=DAY, workers=1) == 0
    assert s.scalars(select(EdgeStat)).first() is None


# ------------------------------------------------------------------ retries

def _flaky(monkeypatch, outcomes):
    """fetch_bytes that plays back `outcomes`: an exception to raise or bytes."""
    calls = []
    def fake(url):
        calls.append(url)
        out = outcomes[len(calls) - 1]
        if isinstance(out, BaseException):
            raise out
        return out
    monkeypatch.setattr(nhl_edge, "fetch_bytes", fake)
    return calls


def test_a_timeout_is_retried_then_succeeds(monkeypatch):
    calls = _flaky(monkeypatch, [TimeoutError("slow"), b"{}"])
    sleeps = []
    assert nhl_edge.fetch(1, 2026, goalie=False, sleep=sleeps.append) == b"{}"
    assert len(calls) == 2 and sleeps == [1]


def test_a_request_that_keeps_timing_out_raises_after_the_last_try(monkeypatch):
    calls = _flaky(monkeypatch, [TimeoutError("slow")] * nhl_edge.ATTEMPTS)
    with pytest.raises(TimeoutError):
        nhl_edge.fetch(1, 2026, goalie=False, sleep=lambda s: None)
    assert len(calls) == nhl_edge.ATTEMPTS


def test_a_404_is_an_answer_and_is_not_retried(monkeypatch):
    calls = _flaky(monkeypatch, [_http_error(404)])
    assert nhl_edge.fetch(1, 2026, goalie=False, sleep=lambda s: None) is None
    assert len(calls) == 1


def test_one_failing_player_is_skipped_not_fatal(env, monkeypatch):
    s = env
    for i in range(1, 31):
        _player(s, f"P{i}", nhl_id=i)
    s.commit()
    def fetch(nhl_id, season, *, goalie, endpoint="detail"):
        if nhl_id == 7:
            raise TimeoutError("slow")
        return json.dumps(BODY[("skater", endpoint)]).encode()
    monkeypatch.setattr(nhl_edge, "fetch", fetch)
    assert nhl_edge.ingest_edge(s, [(2026, False)], as_of=DAY, workers=1) > 0
    s.flush()
    assert len(s.scalars(select(EdgeStat.player_id).distinct()).all()) == 29


def test_many_failures_fail_the_run(env, monkeypatch):
    s = env
    for i in range(1, 11):
        _player(s, f"P{i}", nhl_id=i)
    s.commit()
    def fetch(nhl_id, season, *, goalie, endpoint="detail"):
        if nhl_id <= 2:                                  # 2 of 10 > 5%
            raise TimeoutError("slow")
        return json.dumps(BODY[("skater", endpoint)]).encode()
    monkeypatch.setattr(nhl_edge, "fetch", fetch)
    with pytest.raises(nhl_edge.EdgeFetchFailed):
        nhl_edge.ingest_edge(s, [(2026, False)], as_of=DAY, workers=1)


def test_a_client_error_is_not_retried(monkeypatch):
    """A 403 is how these APIs say "blocked" (the NHL API does it to a Python
    User-Agent); asking twice more cannot change the answer."""
    calls = _flaky(monkeypatch, [_http_error(403)])
    with pytest.raises(urllib.error.HTTPError):
        nhl_edge.fetch(1, 2026, goalie=False, sleep=lambda s: None)
    assert len(calls) == 1


def test_a_server_error_is_retried(monkeypatch):
    calls = _flaky(monkeypatch, [_http_error(503), b"{}"])
    assert nhl_edge.fetch(1, 2026, goalie=False, sleep=lambda s: None) == b"{}"
    assert len(calls) == 2
