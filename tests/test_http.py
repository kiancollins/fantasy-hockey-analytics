"""ingestion.http — the one place the browser User-Agent and the fetch
primitives live.

fetch_json used to return (parsed, bytes), and three of its four callers wrote
`_, body =`: they parsed a payload purely to throw it away, then parsed it
again in the transform from the landed file. Those callers now use
fetch_bytes(), which is what the ELT contract actually wants -- land what the
server said, parse it with the transform.
"""

import json

import pytest

from ingestion import http


class _FakeResponse:
    def __init__(self, body):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def captured(monkeypatch):
    """Record the Request urllib would have sent, and reply with `body`."""
    seen = {}

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        seen["headers"] = request.headers
        seen["timeout"] = timeout
        return _FakeResponse(seen.get("body", b"{}"))

    monkeypatch.setattr(http.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_fetch_bytes_returns_the_body_verbatim(captured):
    """Verbatim matters: the bytes are what gets landed, and data/snapshots is
    the part of this project that cannot be re-fetched."""
    captured["body"] = b'{"a": 1}\n   trailing whitespace and all   '
    assert http.fetch_bytes("https://example.test/x") == captured["body"]


def test_fetch_json_returns_the_parsed_object_not_a_tuple(captured):
    """nhl.fetch_report is the only caller, and it needs `total` and `data`
    before it can land anything, so it gets the parsed form -- just the parsed
    form. A tuple here is what made three other callers write `_, body =`.
    """
    captured["body"] = b'{"total": 2, "data": [1, 2]}'
    got = http.fetch_json("https://example.test/x")
    assert got == {"total": 2, "data": [1, 2]}
    assert isinstance(got, dict)


def test_every_request_carries_the_browser_user_agent(captured):
    """The NHL API answers a default Python UA with HTTP 403 (verified
    2026-09-01), so this is load-bearing rather than cosmetic."""
    http.fetch_bytes("https://example.test/x")
    assert "Chrome/" in captured["headers"]["User-agent"]


def test_a_caller_can_override_a_header_without_losing_the_rest(captured):
    """espn_injuries overrides exactly one header: its host 403s the Chrome UA
    the other hosts require."""
    http.fetch_bytes("https://example.test/x", headers={"User-Agent": "custom/1"})
    assert captured["headers"]["User-agent"] == "custom/1"
    assert captured["headers"]["Accept"] == "application/json"


def test_params_are_urlencoded_onto_the_url(captured):
    http.fetch_bytes("https://example.test/x", params={"view": "mRoster", "n": 2})
    assert captured["url"] == "https://example.test/x?view=mRoster&n=2"


def test_bad_json_raises_rather_than_returning_a_half_value(captured):
    captured["body"] = b"<!DOCTYPE html><html>not json</html>"
    with pytest.raises(json.JSONDecodeError):
        http.fetch_json("https://example.test/x")
