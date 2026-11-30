"""Reads one dashboard snapshot shares between its panels (`vending.snapshot_reads`, #250).

The page must be the same with and without sharing, the snapshot must make fewer queries with it, and
nothing outside a snapshot (the agent, the planner, the ledger's writes, other pages) may share a read.
"""

from __future__ import annotations

import asyncio
import collections
import contextvars
from datetime import timedelta
from decimal import Decimal
from unittest import mock

import psycopg
import pytest

from tests.conftest import open_in
from tests.test_dashboard import read_only
from vending import dashboard, slots, snapshot_reads
from vending.demo import make

# Queries one public snapshot of the demo seed makes, with sharing. 189 when this was written, against 317
# without it (#250). A new panel may raise it; a read that stops being shared shows up here first.
QUERY_BUDGET = 200


class FakeConnection:
    """Counts each query and answers with a fresh list, so a shared answer is told from a new one."""

    def __init__(self, fail: bool = False):
        self.calls = collections.Counter()
        self.fail = fail

    def execute(self, query, params=None):
        self.calls[(query, repr(params))] += 1
        if self.fail:
            raise psycopg.errors.QueryCanceled("canceled")
        return mock.Mock(fetchall=lambda: [(query, self.calls[(query, repr(params))])])


def test_outside_a_snapshot_every_read_goes_to_the_database():
    conn = FakeConnection()
    assert snapshot_reads.rows(conn, "select 1") == [("select 1", 1)]
    assert snapshot_reads.rows(conn, "select 1") == [("select 1", 2)]


def test_inside_a_snapshot_each_read_runs_once_and_each_caller_gets_its_own_list():
    conn = FakeConnection()
    with snapshot_reads.sharing(conn):
        first = snapshot_reads.rows(conn, "select %s", (1,))
        first.append("changed by a caller")
        assert snapshot_reads.rows(conn, "select %s", (1,)) == [("select %s", 1)]
        assert snapshot_reads.rows(conn, "select %s", (2,)) == [("select %s", 1)]
    assert conn.calls == {("select %s", "(1,)"): 1, ("select %s", "(2,)"): 1}
    # Shared only while the snapshot lasts.
    assert snapshot_reads.rows(conn, "select %s", (1,)) == [("select %s", 2)]


def test_another_connection_never_gets_the_snapshots_rows():
    snapshot, other = FakeConnection(), FakeConnection()
    with snapshot_reads.sharing(snapshot):
        snapshot_reads.rows(snapshot, "select 1")
        snapshot_reads.rows(other, "select 1")
        snapshot_reads.rows(other, "select 1")
    assert snapshot.calls[("select 1", "None")] == 1 and other.calls[("select 1", "None")] == 2


def test_a_failed_read_is_read_again():
    conn = FakeConnection(fail=True)
    with snapshot_reads.sharing(conn):
        for _ in range(2):
            with pytest.raises(psycopg.errors.QueryCanceled):
                snapshot_reads.rows(conn, "select 1")
    assert conn.calls[("select 1", "None")] == 2


def test_a_context_copied_inside_a_snapshot_reads_the_database_once_it_ends():
    """An asyncio task or `copy_context()` made during the snapshot keeps the snapshot's context. Once the
    snapshot ends (its transaction is over, and a writer may have committed), it must not get the old rows."""
    conn = FakeConnection()
    with snapshot_reads.sharing(conn):
        snapshot_reads.rows(conn, "select 1")
        copied = contextvars.copy_context()
        assert copied.run(snapshot_reads.rows, conn, "select 1") == [("select 1", 1)]
    assert copied.run(snapshot_reads.rows, conn, "select 1") == [("select 1", 2)]
    assert copied.run(snapshot_reads.rows, conn, "select 1") == [("select 1", 3)]


def test_a_task_started_inside_a_snapshot_reads_the_database_once_it_ends():
    conn = FakeConnection()
    later = asyncio.Event()

    async def run():
        with snapshot_reads.sharing(conn):
            snapshot_reads.rows(conn, "select 1")
            task = asyncio.get_running_loop().create_task(wait_then_read())
            await asyncio.sleep(0)          # the task starts with the snapshot's context
        later.set()
        return await task

    async def wait_then_read():
        await later.wait()
        return snapshot_reads.rows(conn, "select 1")

    assert asyncio.run(run()) == [("select 1", 2)]


def test_a_shared_setting_is_a_copy_the_caller_may_change():
    from vending import config

    class Settings(FakeConnection):
        def execute(self, query, params=None):
            super().execute(query, params)
            return mock.Mock(fetchall=lambda: [({"x": 9},)])

    conn = Settings()
    with snapshot_reads.sharing(conn):
        config.get_value(conn, "capacity_overrides")["x"] = 1
        assert config.get_value(conn, "capacity_overrides") == {"x": 9}
    assert sum(conn.calls.values()) == 1


@pytest.fixture
def seeded(schema_url):
    """(writer, reader) on the demo's made-up week (`vending.demo.make.seed`), our slots read at its fixed moment."""
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo("America/New_York")
    except Exception:
        pytest.skip("no IANA time zone data (pip install tzdata)")
    url, schema = schema_url
    with open_in(url, schema) as writer, read_only(url, schema) as reader, \
            mock.patch.object(slots, "clock", lambda conn: make.AS_OF):
        writer.execute("delete from slot_assignment")             # the fixture's stored assignment isn't the demo's
        make.seed(writer)
        yield writer, reader


def _snapshot(reader, public: bool) -> dict:
    return dashboard.snapshot(reader, make.AS_OF, public=public, syncs=make.sync_round())


def _assert_healthy(snap: dict) -> None:
    """The panels the shared reads feed each drew something, so two snapshots can't agree by both losing one."""
    def data(name: str):
        assert snap[name]["ok"], (name, snap[name].get("why"))
        return snap[name]["data"]

    assert data("money")["balance"] is not None and data("money")["capital"] is not None
    assert data("plan")["slots"]
    assert data("runs")
    assert data("report_cards")["weeks"]
    assert data("stock")["slots"] and data("stock")["closet"]
    assert data("price_checks")["drinks"]
    assert data("development_spend")["total"] is not None
    assert data("leaderboards")["since_opening"]
    assert data("sales")["slots"]


@pytest.mark.parametrize("public", [True, False])
def test_the_page_is_the_same_with_and_without_sharing(seeded, monkeypatch, public):
    _, reader = seeded
    shared = _snapshot(reader, public)
    monkeypatch.setattr(snapshot_reads, "ENABLED", False)
    alone = _snapshot(reader, public)
    _assert_healthy(shared)
    _assert_healthy(alone)
    assert dashboard.to_json(shared) == dashboard.to_json(alone)
    assert dashboard.render(shared) == dashboard.render(alone)


def test_the_next_snapshot_on_the_same_connection_sees_a_committed_change(seeded):
    """Nothing shared outlives its snapshot: a ledger entry committed between two snapshots on one reader
    connection is in the second."""
    from vending import ledger

    writer, reader = seeded
    before = _snapshot(reader, True)["money"]["data"]
    ledger.record(writer, "capital", 1000, "test capital", "test", at=make.AS_OF - timedelta(hours=1))
    after = _snapshot(reader, True)["money"]["data"]
    # The panel's money is dollars as exact text.
    assert Decimal(after["capital"]) - Decimal(before["capital"]) == Decimal("10.00")
    assert Decimal(after["balance"]) - Decimal(before["balance"]) == Decimal("10.00")


def _queries(reader, public: bool = True) -> collections.Counter:
    """Each (query, parameters) one snapshot sends on `reader`, and how often."""
    sent: collections.Counter = collections.Counter()
    execute = psycopg.Cursor.execute

    def counted(cursor, query, params=None, **kwargs):
        if cursor.connection is reader:
            sent[(str(query), repr(params))] += 1
        return execute(cursor, query, params, **kwargs)

    with mock.patch.object(psycopg.Cursor, "execute", counted):
        _snapshot(reader, public)
    return sent


def test_sharing_cuts_the_snapshots_queries(seeded, monkeypatch):
    _, reader = seeded
    shared = _queries(reader)
    monkeypatch.setattr(snapshot_reads, "ENABLED", False)
    alone = _queries(reader)
    assert sum(shared.values()) <= QUERY_BUDGET, sum(shared.values())
    assert sum(alone.values()) - sum(shared.values()) >= 100, (sum(alone.values()), sum(shared.values()))
    # The reads that were repeated most: each runs once per snapshot now.
    for marker in ("from slot_assignment", "from config where key = %s", "from ledger_entries",
                   "from purchase_lines l join purchase_requests", "from poll_selections s"):
        repeated = {query: n for (query, _), n in shared.items() if marker in query and n > 1}
        assert not repeated, repeated
