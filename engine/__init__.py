"""Phase 2: the recommendation engine.

Consumes what `store/` holds and `ingestion/` lands. The product is the DELTA
between our valuation and the league's (spec §7) — not a projection in
isolation, which is why every surface here reports a value AND what the market
is charging for it.
"""
