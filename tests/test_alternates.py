"""`python -m vending.alternates`: a substitute (another drink of the plan) for every line of the picked plan, such
that the fill's own checks still pass (no `pick_deviation`, the $400 cap, the spendable floor). Never the same drink
at another store: the bridge refuses that (`alternate_same_as_primary`, #270). Uses the plan from
`tests/test_substitutes.py`: Coca-Cola in one slot, Pickle Potion pooled over the other 19."""

from datetime import timedelta
from decimal import Decimal

import pytest

psycopg = pytest.importorskip("psycopg")

from tests.conftest import open_in  # noqa: E402
from tests.test_desired_state import fake  # noqa: E402,F401  (a fixture)
from tests.test_fill import NOW, option  # noqa: E402
from tests.test_server import db  # noqa: E402,F401  (a fixture)
from vending import alternates, fill, price_search, sourcing  # noqa: E402

LOOKED = NOW - timedelta(hours=3)          # Sun 29 Nov 17:00 Eastern: in-store cutoffs not passed, Amazon's has
SONNET, HAIKU = "claude-sonnet-5-5", "claude-haiku-5-5"
URLS = {"Walmart": "https://www.walmart.com/ip/test-coke/123", "BJs": "https://www.bjs.com/product/test/1",
        "Costco": "https://www.costco.com/test.product.1.html", "Amazon": "https://www.amazon.com/dp/B000ALT1"}


def lookup(conn, sku, store, units, price, *, at=LOOKED, model=SONNET, kind="search", outcome="found",
           stock="in_stock", asked=None, url=None):
    price_search.remember(conn, sku=sku, store=store, kind=kind, asked=asked or (units, units), outcome=outcome,
                          model=model, cost=Decimal(0), by="Test Runner", no_store=False, at=at,
                          seen={"units": units, "price": price, "url": url or URLS[store], "stock": stock})


def run(schema_url, fake, *argv) -> int:  # noqa: F811
    return alternates.main(list(argv), bridge=fake.client, connect=lambda: open_in(*schema_url), now=NOW)


def rows(conn) -> dict:
    return {(o.sku, o.rank): o for o in sourcing.options(conn)}


def stored(conn) -> list[tuple]:
    return conn.execute("select sku, substitute_sku, max_cents from fill_substitutes order by sku").fetchall()


def preview(schema_url, fake):  # noqa: F811
    with open_in(*schema_url) as conn:
        return fill.preview(conn, fake.client(), NOW)


def seeded(db, fake):  # noqa: F811
    from tests.test_substitutes import seed
    return seed(db, fake)


PICKLE12 = dict(store="Walmart", units_per_pack=12, url=None)


def test_a_dry_run_writes_nothing_and_says_backups_are_other_drinks(db, fake, schema_url, capsys):  # noqa: F811
    seeded(db, fake)
    lookup(db, "COKE20", "Walmart", 12, 1150)          # a fresh price at another store is no backup (#270)
    before = rows(db)
    assert run(schema_url, fake) == 0
    out = capsys.readouterr().out
    assert "dry run" in out.lower() and "substitute: PICKLE Walmart 12-pack" in out
    assert "the bridge refuses the same drink at another store" in out
    assert "Lines with a backup: 0 of 2 now, 1 of 2 after" in out
    assert rows(db) == before and stored(db) == []
    assert db.execute("select count(*) from action_log where tool = %s", (alternates.TOOL,)).fetchone() == (0,)


def test_a_substitute_above_what_the_pick_allows_leaves_the_line_without_one(db, fake, schema_url, capsys):  # noqa: F811
    seeded(db, fake)
    sourcing.set_option(db, option("PICKLE", **PICKLE12, expected_cents=1350, max_cents=1400,
                                   checked_at=NOW - timedelta(hours=1)), NOW)
    assert run(schema_url, fake, "--write", "--by", "Test Runner") == 0
    out = capsys.readouterr().out
    assert stored(db) == []
    assert "PICKLE $13.50 a pack, above the $13.00 the pick allows" in out


def test_a_substitute_that_would_pass_the_cap_is_not_set(db, fake, schema_url, capsys, monkeypatch):  # noqa: F811
    """The fill counts each line at its dearer choice. With the primary under the pick's max, a substitute at the
    pick's max raises the fill's most-we-pay: $12.50 + 13 x $10.00 = $142.50 becomes $143.00."""
    seeded(db, fake)
    sourcing.set_option(db, option("COKE20", max_cents=1250), NOW)
    sourcing.set_option(db, option("PICKLE", **PICKLE12, expected_cents=900, max_cents=1300,
                                   checked_at=NOW - timedelta(hours=1)), NOW)
    monkeypatch.setattr(alternates, "FILL_CAP_CENTS", 14250)
    assert run(schema_url, fake, "--write", "--by", "Test Runner") == 0
    out = capsys.readouterr().out
    assert stored(db) == [] and "over the $142.50 cap" in out


def test_nothing_is_written_while_the_fill_is_over_the_cap(db, fake, schema_url, capsys, monkeypatch):  # noqa: F811
    """A change that lowers the most-we-pay is still found, but nothing is written while the fill is over the
    cap after it: the cap is a hard limit (Sol, #255)."""
    plan_id = seeded(db, fake)
    sourcing.set_option(db, option("PICKLE", **PICKLE12, expected_cents=900, max_cents=1400,
                                   checked_at=NOW - timedelta(hours=1)), NOW)
    db.execute("insert into fill_substitutes (plan_id, sku, substitute_sku, max_cents, set_by)"
               " values (%s, 'COKE20', 'PICKLE', 1400, 'Test Runner')", (plan_id,))
    monkeypatch.setattr(alternates, "FILL_CAP_CENTS", 14000)
    before = stored(db)
    assert run(schema_url, fake, "--write", "--by", "Test Runner") == 1
    assert "over_limit" in capsys.readouterr().err and stored(db) == before


def test_writing_needs_a_name(db, fake, schema_url, capsys):  # noqa: F811
    seeded(db, fake)
    with pytest.raises(SystemExit):
        run(schema_url, fake, "--write")


def test_a_plan_row_changed_after_the_trials_refuses_the_write(db, fake, schema_url):  # noqa: F811
    seeded(db, fake)
    with open_in(*schema_url) as conn:
        result = alternates.backups(conn, fake.client(), NOW)
    assert [ln.action for ln in result.lines if ln.sku == "COKE20"] == ["substitute"]
    sourcing.set_option(db, option("PICKLE", **PICKLE12, expected_cents=950, max_cents=1000,
                                   checked_at=NOW - timedelta(hours=1)), NOW)
    with open_in(*schema_url) as conn, pytest.raises(alternates.Refused) as refused:
        alternates.write(conn, result, "Test Runner", NOW)
    assert refused.value.refusals[0].code == alternates.CHANGED
    assert stored(db) == []
