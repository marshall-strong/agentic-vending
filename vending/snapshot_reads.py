"""Reads that one dashboard snapshot shares between its panels (#250).

`vending.dashboard.snapshot` reads the whole page in one read-only, repeatable-read transaction. Inside
it, the same query with the same parameters returns the same rows every time. The panels read the
same few things many times over (a setting, the stored slot assignment, the ledger's opening, the
receipts, every poll's counters), and from a laptop each read is a round trip to Azure.

Inside `sharing(conn)`, `rows(conn, query, params)` runs each distinct query once and gives each
later caller a new list of the same rows. Anywhere else (the agent, the planner, the ledger's
writes, the submit path, every other page) and for any other connection, `rows` is
`conn.execute(query, params).fetchall()`, as before.

Only a read whose rows the transaction's snapshot fixes belongs here: never `clock_timestamp()`,
never a write. The rows are shared, so a caller must not change them in place: they are tuples of
values that can't be changed, except a JSON value, which the caller copies (`vending.config.get_value`).
A read that fails stores nothing, so the next caller reads again.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import psycopg

# Off, every read goes to the database: the test that the page is the same either way sets this.
ENABLED = True

# (connection, shared rows by query and parameters) for the snapshot under way in this context, or None.
_shared: ContextVar[tuple[psycopg.Connection, dict[tuple[str, str], list[tuple]]] | None] = ContextVar(
    "snapshot_reads", default=None)


@contextmanager
def sharing(conn: psycopg.Connection) -> Iterator[None]:
    """Share reads on `conn` until the block ends. Only for a read-only, repeatable-read transaction
    that stays open for the whole block (`vending.dashboard.snapshot`)."""
    if not ENABLED:
        yield
        return
    token = _shared.set((conn, {}))
    try:
        yield
    finally:
        _shared.reset(token)


def rows(conn: psycopg.Connection, query: str, params: Any = None) -> list[tuple]:
    """Every row of `query`, as `conn.execute(query, params).fetchall()`; read once per snapshot inside `sharing`."""
    active = _shared.get()
    if active is None or active[0] is not conn:
        return conn.execute(query, params).fetchall()
    # The parameters are strings, numbers, times and lists of them, whose repr tells equal values apart.
    key = (query, repr(params))
    shared = active[1]
    if key not in shared:
        shared[key] = conn.execute(query, params).fetchall()
    return list(shared[key])
