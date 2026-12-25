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
               headers: dict | None = None, timeout: int = 30) -> dict:
    """GET and parse JSON.

    For the one caller that needs the PARSED form at fetch time: nhl
    .fetch_report pages through the API and re-serialises the collected rows
    into the body it lands, so it has to read `total` and `data` before landing
    anything.

    Everything else lands the bytes verbatim and parses later from the landed
    payload, so it calls fetch_bytes(). This used to return (parsed, bytes) and
    three sites took `_, body =` -- parsing a payload only to discard it. The
    ELT contract is that we store what the server actually said, so the bytes
    are the product and the parse belongs with the transform.
    """
    return json.loads(
        fetch_bytes(url, params=params, headers=headers, timeout=timeout))
