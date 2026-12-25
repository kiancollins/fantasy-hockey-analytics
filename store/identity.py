"""Identity + time helpers shared by the models and (later) the mapper.

Keeps two spec decisions in one place:
  - Correction 10: a STABLE natural_key for players, assigned once and treated as
    immutable. The mapper merges rows rather than mutating this value.
  - Correction 11: `as_of_date` is the US/Eastern "hockey day", not a UTC date.
"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

_EASTERN = ZoneInfo("America/New_York")


def utcnow() -> datetime:
    """Timezone-aware UTC now (replaces the deprecated datetime.utcnow)."""
    return datetime.now(timezone.utc)


_pinned_day: ContextVar[date | None] = ContextVar("pinned_day", default=None)


@contextmanager
def pinned_day(day: date):
    """Make hockey_day() return `day` for the duration.

    For replay (scripts.ingest --replay) and nothing else. Every transform
    stamps as_of_date = hockey_day(), so replaying an older capture under
    today's clock would write TODAY's rows from a payload captured days ago --
    inventing a capture that never happened, in the one set of tables whose
    whole purpose is to record what was true on a given day. Pinning the clock
    to the payload's own capture day keeps a replay a re-derivation rather than
    a fabrication.
    """
    token = _pinned_day.set(day)
    try:
        yield day
    finally:
        _pinned_day.reset(token)


def hockey_day() -> date:
    """Today's date in US/Eastern, or the pinned day during a replay.

    A capture at 11pm Pacific is already 'tomorrow' in UTC; anchoring to Eastern
    keeps snapshots aligned with the NHL's own day (Correction 11).
    """
    return _pinned_day.get() or datetime.now(_EASTERN).date()


def player_natural_key(
    *,
    nhl_id: int | None = None,
    espn_id: int | None = None,
    normalized_name: str | None = None,
    team_tricode: str | None = None,
    position: str | None = None,
) -> str:
    """Stable identity string, assigned ONCE at player creation (Correction 10).

    Priority: nhl_id > espn_id > name|team|position. The source prefix guarantees
    an nhl-based key never collides with an espn-based one.

    IMPORTANT: this is immutable after creation. When the mapper later learns a
    player's nhl_id, it MERGES the espn-keyed row into the nhl-keyed row — it does
    NOT recompute this value, or persisted derived artifacts would dangle.
    """
    if nhl_id is not None:
        return f"nhl:{nhl_id}"
    if espn_id is not None:
        return f"espn:{espn_id}"
    name = normalized_name or ""
    team = team_tricode or "?"
    pos = position or "?"
    return f"name:{name}|{team}|{pos}"
