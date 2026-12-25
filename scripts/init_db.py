"""Create all tables and seed reference data. Safe to re-run (idempotent).

    python -m scripts.init_db
"""

from store.db import engine, DATABASE_URL
from store.manual_mappings import seed_manual_mappings
from store.models import Base
from store.seed_teams import seed_teams


def main() -> None:
    print(f"Using database: {DATABASE_URL}")
    Base.metadata.create_all(engine)
    print("Tables created:")
    for table in Base.metadata.sorted_tables:
        print(f"  - {table.name}")
    n = seed_teams()
    print(f"Seeded {n} NHL teams into `teams`.")
    m = seed_manual_mappings()
    print(f"Seeded {m} manual mappings into `manual_mappings`.")
    print("Done.")


if __name__ == "__main__":
    main()
