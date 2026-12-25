"""ESPN's public NHL injury report -> `injuries`, one snapshot per day.

    https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries

The fantasy API only says a player is OUT. This feed says what the injury is and
when he is expected back, which is what the matchup page needs to count the
games he will actually play.

Established against the real payload (2026-09-24, 89 entries):
  - an entry carries NO athlete id field; ESPN's athlete id is only in the
    player-card link (".../player/_/id/3904173"). It is the same id the fantasy
    API uses: 79 of 90 matched our players.espn_id with no name conflicts.
  - `details` is missing on some entries (1 of 89), and `detail` / `side` are
    present on only about a quarter -- all optional, none defaulted.
  - `details.returnDate` is a plain date ("2026-09-26"); `date` is when ESPN
    last updated the entry ("2026-09-22T17:45Z").
"""

from __future__ import annotations

import re
from datetime import date, datetime

from sqlalchemy import select

from ingestion.http import fetch_bytes
from store import raw
from store.identity import hockey_day
from store.models import Injury, Player

INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries"
# This host returns 403 to the full Chrome User-Agent every other source sends
# (ingestion/http.py), and 200 to a bare "Mozilla/5.0". Verified 2026-09-24 by
# varying only the header. Overridden here alone: the NHL API needs the
# browser-looking one.
HEADERS = {"User-Agent": "Mozilla/5.0"}

_ATHLETE_ID = re.compile(r"/id/(\d+)")


def fetch_injuries(session):
    """Fetch today's report and land it. Snapshot: it cannot be re-fetched."""
    return raw.land_or_replay(
        session, source="espn", endpoint="injuries", params={}, snapshot=True,
        fetch=lambda: fetch_bytes(INJURIES_URL, headers=HEADERS))


def athlete_id(entry: dict) -> int | None:
    for link in (entry.get("athlete") or {}).get("links") or []:
        m = _ATHLETE_ID.search(link.get("href") or "")
        if m:
            return int(m.group(1))
    return None


def _date(value: str | None) -> date | None:
    return date.fromisoformat(value[:10]) if value else None


def _datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def transform_injuries(session, payload, *, as_of: date | None = None,
                       no_counterpart: list) -> int:
    """Landed report -> one `injuries` row per matched player for `as_of`.

    Matched by ESPN id, which this feed shares with the fantasy API, so there is
    no fuzzy step and nothing can be ambiguous. A player we have never seen (a
    fringe prospect outside every ESPN list we capture) is recorded as having no
    counterpart and skipped -- he cannot be on any roster or in the market.
    """
    as_of = as_of or hockey_day()
    data = raw.load_json(payload)
    by_espn = {p.espn_id: p.player_id for p in session.scalars(
        select(Player).where(Player.espn_id.is_not(None)))}
    written = 0

    for team in data.get("injuries") or []:
        for entry in team.get("injuries") or []:
            espn_id = athlete_id(entry)
            player_id = by_espn.get(espn_id)
            if player_id is None:
                name = (entry.get("athlete") or {}).get("displayName") or "?"
                no_counterpart.append(f"espn-injury:{espn_id} {name}")
                continue

            row = session.scalars(select(Injury).filter_by(
                player_id=player_id, as_of_date=as_of)).first()
            if row is None:
                row = Injury(player_id=player_id, as_of_date=as_of)
                session.add(row)
            details = entry.get("details") or {}
            row.status = entry.get("status")
            row.fantasy_status = (details.get("fantasyStatus") or {}).get("abbreviation")
            row.injury_type = details.get("type")
            row.detail = details.get("detail")
            row.side = details.get("side")
            row.return_date = _date(details.get("returnDate"))
            row.short_comment = entry.get("shortComment")
            row.reported_at = _datetime(entry.get("date"))
            row.espn_injury_id = entry.get("id")
            written += 1
    session.flush()
    return written


def ingest_injuries(session, *, no_counterpart: list) -> int:
    payload = fetch_injuries(session)
    return transform_injuries(session, payload, no_counterpart=no_counterpart)
