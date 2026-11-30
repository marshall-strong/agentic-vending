"""Reads that one dashboard snapshot shares between its panels (#250).

`vending.dashboard.snapshot` reads the whole page in one read-only, repeatable-read transaction. Inside
it, the same query with the same parameters returns the same rows every time. The panels read the
same few things many times over (a setting, the stored slot assignment, the ledger's opening, the
receipts, every poll's counters), and from a laptop each read is a round trip to Azure.

Inside `sharing(conn)`, `rows(conn, query, params)` runs each distinct query once and gives each
later caller a new list of the same rows. Anywhere else (the agent, the planner, the ledger's
writes, the submit path, every other page) and for any other connection, `rows` is
`conn.execute(query, params).fetchall()`, as before.
When the block ends the shared rows are dropped, also for any context copied inside it
(an asyncio task, `contextvars.copy_context`), which then reads the database like any other caller.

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


class _Shared:
    """One snapshot's shared rows, on its own connection. Closed when the snapshot ends: a context copied
    inside it (an asyncio task, `copy_context`) still holds this object, and from then on reads the database."""

    def __init__(self, conn: psycopg.Connection):
        self.conn: psycopg.Connection | None = conn
        self.rows: dict[tuple[str, str], list[tuple]] = {}

    def close(self) -> None:
        self.conn = None
        self.rows.clear()


# The snapshot under way in this context, or None.
_shared: ContextVar[_Shared | None] = ContextVar("snapshot_reads", default=None)


@contextmanager
def sharing(conn: psycopg.Connection) -> Iterator[None]:
    """Share reads on `conn` until the block ends. Only for a read-only, repeatable-read transaction
    that stays open for the whole block (`vending.dashboard.snapshot`)."""
    if not ENABLED:
        yield
        return
    shared = _Shared(conn)
    token = _shared.set(shared)
    try:
        yield
    finally:
        shared.close()
        _shared.reset(token)


def rows(conn: psycopg.Connection, query: str, params: Any = None) -> list[tuple]:
    """Every row of `query`, as `conn.execute(query, params).fetchall()`; read once per snapshot inside `sharing`."""
    shared = _shared.get()
    if shared is None or shared.conn is not conn:
        return conn.execute(query, params).fetchall()
    # The parameters are strings, numbers, times and lists of them, whose repr tells equal values apart.
    key = (query, repr(params))
    if key not in shared.rows:
        found = conn.execute(query, params).fetchall()
        if shared.conn is not conn:     # the snapshot ended during the read: keep nothing
            return found
        shared.rows[key] = found
    return list(shared.rows[key])
