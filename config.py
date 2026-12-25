"""Central config loader.

Combines two sources:
  - league_settings.py : shared, non-secret league IDs (committed to git).
  - .env               : personal auth cookies (gitignored, per-person).

Every later module should import from here rather than reading these directly.
"""

import os

from dotenv import load_dotenv

from league_settings import LEAGUES, SEASON, LeagueRef, league_by_id  # noqa: F401

# Load .env from this file's directory, regardless of the current working dir.
_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(_ENV_PATH)


def _require(name: str) -> str:
    """Fetch a required env var, or raise a clear error if it's missing/blank."""
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(
            f"Missing required config value: {name}. "
            f"Copy .env.example to .env and paste in your own ESPN cookies "
            f"(see README.md)."
        )
    return value


# Personal, per-person secrets — never committed.
#
# Resolved on FIRST ACCESS, not at import time. Importing `config` has to stay
# free of side effects: the offline test suite, `ingest --replay` and anything
# reading already-landed payloads need no cookies at all. An eager _require()
# here meant a fresh clone without a .env failed at COLLECTION in 12 test
# files, so `pytest` could not even start. The error text is unchanged -- it is
# just raised when a caller actually needs the value (PEP 562 module __getattr__).
_LAZY_SECRETS = ("ESPN_S2", "SWID")


def __getattr__(name: str) -> str:
    if name in _LAZY_SECRETS:
        return _require(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _optional_int(name: str) -> int | None:
    """Fetch an optional integer env var. Returns None when unset or blank."""
    value = os.getenv(name, "").strip()
    return int(value) if value else None


# Per-person: which fantasy team is MINE. Brandon and Kian are both in the
# dynasty league, so "my roster" and "trades that help me" differ per user.
# Never a committed constant (spec §6).
MY_TEAM_ID = _optional_int("MY_TEAM_ID")
