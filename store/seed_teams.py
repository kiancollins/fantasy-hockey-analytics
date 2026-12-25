"""Seed the `teams` reference table with NHL clubs.

`espn_name` holds the exact string ESPN's API returns so roster ingestion can
match ESPN -> tricode directly. It usually equals `full_name`, but ESPN lags on
rebrands (Bug 6): it still returns 'Utah Hockey Club' for the club now called the
'Utah Mammoth'. Arizona is included for pre-relocation backfill.
"""

from store.db import SessionLocal
from store.models import Team

# (tricode, full_name). ESPN's current active teams; espn_name defaults to
# full_name and is overridden below only where ESPN disagrees.
NHL_TEAMS = [
    ("ANA", "Anaheim Ducks"),
    ("BOS", "Boston Bruins"),
    ("BUF", "Buffalo Sabres"),
    ("CGY", "Calgary Flames"),
    ("CAR", "Carolina Hurricanes"),
    ("CHI", "Chicago Blackhawks"),
    ("COL", "Colorado Avalanche"),
    ("CBJ", "Columbus Blue Jackets"),
    ("DAL", "Dallas Stars"),
    ("DET", "Detroit Red Wings"),
    ("EDM", "Edmonton Oilers"),
    ("FLA", "Florida Panthers"),
    ("LAK", "Los Angeles Kings"),
    ("MIN", "Minnesota Wild"),
    ("MTL", "Montréal Canadiens"),
    ("NSH", "Nashville Predators"),
    ("NJD", "New Jersey Devils"),
    ("NYI", "New York Islanders"),
    ("NYR", "New York Rangers"),
    ("OTT", "Ottawa Senators"),
    ("PHI", "Philadelphia Flyers"),
    ("PIT", "Pittsburgh Penguins"),
    ("SJS", "San Jose Sharks"),
    ("SEA", "Seattle Kraken"),
    ("STL", "St. Louis Blues"),
    ("TBL", "Tampa Bay Lightning"),
    ("TOR", "Toronto Maple Leafs"),
    ("UTA", "Utah Mammoth"),
    ("VAN", "Vancouver Canucks"),
    ("VGK", "Vegas Golden Knights"),
    ("WSH", "Washington Capitals"),
    ("WPG", "Winnipeg Jets"),
    # Legacy — kept so pre-relocation seasons still map. ESPN pre-2024 returns this.
    ("ARI", "Arizona Coyotes"),
]

# Where ESPN's API string differs from our full_name.
ESPN_NAME_OVERRIDES = {
    "UTA": "Utah Hockey Club",  # ESPN has not adopted the 'Mammoth' rebrand.
}


def seed_teams() -> int:
    """Upsert all teams. Returns the count written. Idempotent."""
    with SessionLocal() as session:
        for tricode, full_name in NHL_TEAMS:
            espn_name = ESPN_NAME_OVERRIDES.get(tricode, full_name)
            existing = session.get(Team, tricode)
            if existing:
                existing.full_name = full_name
                existing.espn_name = espn_name
            else:
                session.add(
                    Team(tricode=tricode, full_name=full_name, espn_name=espn_name)
                )
        session.commit()
    return len(NHL_TEAMS)


if __name__ == "__main__":
    n = seed_teams()
    print(f"Seeded {n} teams.")
