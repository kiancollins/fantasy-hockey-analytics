"""Player faces for the dashboard, as one file the page loads beside its data.

    python -m scripts.faces            # after scripts.dashboard

The published page cannot load images from ESPN's CDN (the artifact sandbox
blocks every other host), but it can fetch a file published next to it. So this
fetches ESPN's headshot for every player the dashboards show, shrinks it, and
writes build/faces.json: {player_id: "data:image/webp;base64,..."}.

Originals are cached in data/raw/headshots/ (gitignored: re-fetchable at will),
so a daily run only fetches players it has not seen. ESPN answers a player with
no headshot with a plain 404 -- verified 2026-09-28 against a bogus id, while
real players return a 600x436 RGBA PNG -- and that is remembered too, so a
player without a face is not re-asked every day. A player with no face is
simply absent from the file and the page keeps drawing its silhouette.
"""

import base64
import io
import json
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from PIL import Image

from ingestion.http import USER_AGENT
from store import raw

URL = "https://a.espncdn.com/i/headshots/nhl/players/full/{espn_id}.png"
# ESPN's frame is 600x436. Twice the card's 76px width keeps it sharp on a
# high-density screen without the file growing past a few MB.
WIDTH = 152
QUALITY = 70
# A 404 is re-asked after this long, in case ESPN adds the face later.
RETRY_MISSING_DAYS = 7


def cache_dir() -> Path:
    return raw.DATA_ROOT / "raw" / "headshots"


def players(dashboards: list[dict]) -> dict[int, int]:
    """player_id -> espn_id for every card any dashboard can show."""
    out: dict[int, int] = {}
    for d in dashboards:
        cards = [c for t in (d.get("teams") or {}).values()
                 for g in t["groups"].values() for c in g]
        cards += d.get("free_agents") or []
        cards += (d.get("matchup") or {}).get("extra_cards") or []
        for c in cards:
            if c.get("espn_id"):
                out[c["player_id"]] = c["espn_id"]
    return out


def _fetch(espn_id: int) -> bytes | None:
    """The PNG, or None when ESPN has no headshot (404). Other errors raise."""
    req = urllib.request.Request(URL.format(espn_id=espn_id),
                                 headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def cached(espn_id: int, fetch=_fetch, now: float | None = None) -> bytes | None:
    """The original PNG from the cache, fetching it first if needed."""
    d = cache_dir()
    png, missing = d / f"{espn_id}.png", d / f"{espn_id}.missing"
    if png.exists():
        return png.read_bytes()
    now = time.time() if now is None else now
    if missing.exists() and now - missing.stat().st_mtime < RETRY_MISSING_DAYS * 86400:
        return None
    body = fetch(espn_id)
    d.mkdir(parents=True, exist_ok=True)
    if body is None:
        missing.touch()
        return None
    png.write_bytes(body)
    missing.unlink(missing_ok=True)
    return body


def encode(png: bytes) -> str:
    """Shrink to WIDTH, keep the transparency, and return a data URI."""
    img = Image.open(io.BytesIO(png)).convert("RGBA")
    img = img.resize((WIDTH, round(img.height * WIDTH / img.width)), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "WEBP", quality=QUALITY, method=6)
    return "data:image/webp;base64," + base64.b64encode(out.getvalue()).decode()


def build(dashboards: list[dict], fetch=_fetch) -> dict[str, str]:
    ids = players(dashboards)
    with ThreadPoolExecutor(max_workers=8) as pool:
        pngs = dict(zip(ids, pool.map(lambda e: cached(e, fetch), ids.values())))
    return {str(pid): encode(png) for pid, png in sorted(pngs.items()) if png}


def main() -> int:
    paths = sorted(Path("build").glob("dashboard-*.json"))
    if not paths:
        print("  ERROR: no build/dashboard-*.json. Run: python -m scripts.dashboard",
              file=sys.stderr)
        return 1
    dashboards = [json.loads(p.read_text(encoding="utf-8")) for p in paths]
    faces = build(dashboards)
    out = Path("build") / "faces.json"
    out.write_text(json.dumps(faces, separators=(",", ":")), encoding="utf-8")
    total = len(players(dashboards))
    print(f"wrote {out} ({out.stat().st_size:,} bytes): {len(faces)} of {total} "
          f"players have a face", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
