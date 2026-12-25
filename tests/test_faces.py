"""scripts/faces.py -- player headshots for the dashboard page."""

import base64
import io
import os

import pytest
from PIL import Image

from scripts import faces
from store import raw


def _png(w=600, h=436):
    # Like ESPN's: a figure on a transparent ground (colour type 6, RGBA).
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    img.paste((200, 30, 30, 255), (w // 4, h // 4, 3 * w // 4, h))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(raw, "DATA_ROOT", tmp_path)
    return tmp_path / "raw" / "headshots"


def _dash(team_cards=(), fas=(), extra=()):
    return {"teams": {"1": {"groups": {"forwards": list(team_cards)}}},
            "free_agents": list(fas), "matchup": {"extra_cards": list(extra)}}


def test_every_card_on_every_surface_is_collected_once():
    a = _dash([{"player_id": 1, "espn_id": 11}], [{"player_id": 2, "espn_id": 22}],
              [{"player_id": 3, "espn_id": 33}])
    b = _dash([{"player_id": 1, "espn_id": 11}])          # the same player, other league
    assert faces.players([a, b]) == {1: 11, 2: 22, 3: 33}


def test_a_card_without_an_espn_id_is_skipped_not_guessed():
    assert faces.players([_dash([{"player_id": 1, "espn_id": None}])]) == {}


def test_a_cached_face_is_not_fetched_again(cache):
    calls = []
    fetch = lambda e: calls.append(e) or _png()
    faces.cached(7, fetch)
    faces.cached(7, fetch)
    assert calls == [7]


def test_a_404_is_remembered_then_retried_after_the_window(cache):
    calls = []
    fetch = lambda e: calls.append(e) or None
    assert faces.cached(7, fetch) is None
    assert faces.cached(7, fetch) is None                  # inside the window
    assert calls == [7]
    later = os.path.getmtime(cache / "7.missing") + faces.RETRY_MISSING_DAYS * 86400 + 1
    faces.cached(7, fetch, now=later)
    assert calls == [7, 7]


def test_a_face_found_later_clears_the_missing_marker(cache):
    faces.cached(7, lambda e: None)
    later = os.path.getmtime(cache / "7.missing") + faces.RETRY_MISSING_DAYS * 86400 + 1
    assert faces.cached(7, lambda e: _png(), now=later) is not None
    assert not (cache / "7.missing").exists()


def test_faces_are_shrunk_webp_with_transparency_kept(cache):
    out = faces.build([_dash([{"player_id": 1, "espn_id": 11}],
                             [{"player_id": 2, "espn_id": 22}])],
                      fetch=lambda e: _png() if e == 11 else None)
    assert list(out) == ["1"]                              # no face -> absent, not blank
    head, b64 = out["1"].split(",", 1)
    assert head == "data:image/webp;base64"
    img = Image.open(io.BytesIO(base64.b64decode(b64)))
    assert img.size == (faces.WIDTH, round(436 * faces.WIDTH / 600))
    assert img.mode == "RGBA"
