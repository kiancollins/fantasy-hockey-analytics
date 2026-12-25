"""Find-or-create on a uniqueness key — the one shape every transform needs.

`ingestion/nhl.py` grew a private `_upsert()` early; eight other sites then
hand-rolled the same six lines (`existing or Model(**keys)`, set the values,
`session.add` only when new). Lifting it here is the follow-ups doc's item, and
it puts the session's one genuine foot-gun in a single place rather than nine.

**On `flush`.** `store.db.SessionLocal` is `autoflush=False`, so a row this
function adds is NOT visible to the next call's SELECT until something flushes.
Where one payload — or two payloads handled before a commit — can reach the
same key twice, the second lookup misses the pending row and the commit dies on
the UNIQUE constraint. That has bitten this project three times already
(`transform_espn_stats`, `transform_market`, `transform_rosters`), so `flush` is
an explicit argument rather than a default: every site that needs it says so,
and the ones that do not keep the cheaper behaviour. See CLAUDE.md, "Session
semantics".
"""

from sqlalchemy import select


def upsert(session, model, keys: dict, values: dict | None = None, *,
           flush: bool = False):
    """Find-or-create `model` on `keys`, set `values`, return the row.

    Idempotent: re-running over the same payload updates in place rather than
    duplicating. `values` may be omitted when the caller sets fields on the
    returned row itself (the roster transform does, because it writes to the
    hub player in between).

    `flush=True` flushes a NEWLY created row immediately, so a later lookup in
    the same uncommitted session finds it.
    """
    existing = session.scalars(select(model).filter_by(**keys)).first()
    row = existing or model(**keys)
    for field, value in (values or {}).items():
        setattr(row, field, value)
    if existing is None:
        session.add(row)
        if flush:
            session.flush()
    return row
