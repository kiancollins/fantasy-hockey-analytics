"""Emit the draft board as JSON, for the live board UI.

    python -m scripts.draft_board --season 2027 --out board.json

Reads the most recently landed kona_player_info + mSettings per league, so it
runs off captured payloads and needs no network. Re-run it to refresh ADP:
ADP moves in the hours before a draft, and once the draft starts it is gone.
"""

import argparse
import gzip
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from engine import draft
from league_settings import LEAGUES
from store import raw
from store.db import SessionLocal


def _latest(session, league_key: str, view: str) -> Path | None:
    payload = raw.latest(session, "espn", f"{league_key}/{view}")
    return (raw.DATA_ROOT / payload.file_path) if payload else None


def build(season: int) -> dict:
    session = SessionLocal()
    leagues = {}
    for tag, league in LEAGUES.items():
        kona = _latest(session, league.key, "kona_player_info")
        settings_path = _latest(session, league.key, "mSettings")
        roster_path = _latest(session, league.key, "mRoster")
        if not kona or not settings_path:
            print(f"  {tag}: no landed payload, skipping", file=sys.stderr)
            continue

        settings = json.loads(gzip.open(settings_path).read())
        cfg = settings.get("settings") or {}
        slots = (cfg.get("rosterSettings") or {}).get("lineupSlotCounts") or {}

        rosters = {}
        if roster_path:
            data = json.loads(gzip.open(roster_path).read())
            for team in data.get("teams", []):
                # Keep EMPTY rosters too. An expansion team with nothing on it
                # is still a team that drafts, and dropping it undercounts the
                # league -- which silently lowers replacement level for every
                # position, since replacement is the Nth best where N scales
                # with how many teams start someone there.
                rosters[str(team.get("id"))] = [
                    (e.get("playerPoolEntry") or {}).get("player", {}).get("id")
                    for e in (team.get("roster") or {}).get("entries") or []
                ]

        # ESPN's own `size` is authoritative. len(rosters) is not: mRoster can
        # omit teams entirely, and a league whose new franchises have not
        # drafted yet reports fewer rosters than it has teams.
        team_count = cfg.get("size") or len(rosters) or 10

        names = {}
        team_path = _latest(session, league.key, "mTeam")
        if team_path:
            tdata = json.loads(gzip.open(team_path).read())
            for team in tdata.get("teams", []):
                label = team.get("name") or " ".join(
                    x for x in (team.get("location"), team.get("nickname")) if x)
                names[str(team.get("id"))] = label or f"Team {team.get('id')}"
                rosters.setdefault(str(team.get("id")), [])

        board = draft.build_board(draft.load_payload(kona),
                                  lineup_slot_counts=slots,
                                  team_count=team_count, season=season)
        report = draft.replacement_report(draft.load_payload(kona),
                                          lineup_slot_counts=slots,
                                          team_count=team_count, season=season)
        leagues[tag] = {
            "name": cfg.get("name"),
            "league_id": league.league_id,
            "team_count": team_count,
            "draft_date": (cfg.get("draftSettings") or {}).get("date"),
            "lineup_slot_counts": slots,
            "replacement": {k: round(v, 1)
                            for k, v in report["replacement_value"].items()},
            "starters_per_team": {k: round(v, 2)
                                  for k, v in report["starters_per_team"].items()},
            "rosters": rosters,
            "team_names": names,
            "players": [p.as_dict() for p in board],
        }
        avail = sum(1 for p in board if p.available)
        print(f"  {tag}: {len(board)} players, {avail} available, "
              f"{team_count} teams", file=sys.stderr)
    return {"season": season, "leagues": leagues}


# Column order for the compact form the board UI reads. Array-of-arrays rather
# than one object per player: 1625 players x 2 leagues is 878KB of repeated key
# names, and the page ships the file to every viewer.
COMPACT_COLS = ["id", "n", "pos", "tm", "adp", "proj", "last", "gp",
                "val", "vor", "edge", "kept", "team", "inj"]


def compact(data: dict) -> dict:
    def r(v, n=1):
        return None if v is None else round(v, n)

    out = {"season": data["season"],
           "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
           "cols": COMPACT_COLS, "leagues": {}}
    for tag, lg in data["leagues"].items():
        out["leagues"][tag] = {
            "name": lg["name"], "leagueId": lg["league_id"],
            "teams": lg["team_count"], "draftDate": lg["draft_date"],
            "lineup_slot_counts": {k: v for k, v in
                                   (lg["lineup_slot_counts"] or {}).items() if v},
            "replacement": lg["replacement"], "starters": lg["starters_per_team"],
            "rosters": lg["rosters"], "team_names": lg.get("team_names", {}),
            "players": [
                [p["espn_id"], p["name"], p["position"], p["team"], r(p["adp"]),
                 r(p["projection"], 0), r(p["last_season"], 0), p["games_played"],
                 r(p["value"]), r(p["vor"]), p["edge"],
                 0 if p["available"] else 1, p["on_team_id"],
                 (p["injury_status"]
                  if p["injury_status"] not in (None, "ACTIVE") else None)]
                for p in lg["players"]
            ],
        }
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--season", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--compact", action="store_true",
                    help="emit the board UI's array-of-arrays form")
    args = ap.parse_args()

    data = build(args.season)
    if args.compact:
        data = compact(data)
    Path(args.out).write_text(json.dumps(data, separators=(",", ":")),
                              encoding="utf-8")
    size = Path(args.out).stat().st_size
    print(f"wrote {args.out} ({size:,} bytes)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
