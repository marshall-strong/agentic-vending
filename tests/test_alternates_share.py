"""`python -m vending.alternates`: one substitute drink backs at most `SUBSTITUTE_SHARE_MAX` lines. On plan #9 (28 Nov)
the cheapest drink backed four lines from one listing, so if that listing ran out all four lines went empty."""

from datetime import timedelta

import pytest

psycopg = pytest.importorskip("psycopg")

from psycopg.types.json import Jsonb  # noqa: E402

from tests.conftest import TEST_SLOTS, open_in  # noqa: E402
from tests.test_alternates import lookup  # noqa: E402
from tests.test_desired_state import CATALOG, fake  # noqa: E402,F401  (a fixture)
from tests.test_fill import NOW, OPENED  # noqa: E402
from tests.test_server import db  # noqa: E402,F401  (a fixture)
from vending import alternates, fill, ledger, sourcing  # noqa: E402
from vending.config import set_halted  # noqa: E402
from vending.sync_catalog import sync as catalog_sync  # noqa: E402

# Five drinks in one slot each, cheapest per unit first; a sixth pooled over the other 15 slots, its price too old to
# be a substitute.
LONE = ("CHEAP", "LINE1", "LINE2", "LINE3", "LINE4")
PRICE = {"CHEAP": 900, "LINE1": 1000, "LINE2": 1010, "LINE3": 1020, "LINE4": 1030}
POOL_SLOTS = TEST_SLOTS[len(LONE):]


def row(sku, expected, *, units=12, most=1300, at=NOW - timedelta(hours=1), store="Walmart") -> sourcing.Option:
    return sourcing.Option(sku=sku, rank="primary", store=store, units_per_pack=units, expected_cents=expected,
                           max_cents=most, url=None, pack_description=None, checked_at=at, checked_by="Test Checker")


def seed(conn, fake) -> int:  # noqa: F811
    fake.catalog_body = {"products": CATALOG + [{"sku": s, "name": s.title(), "size": "12 oz can"}
                                                for s in (*LONE, "POOL")]}
    ledger.record(conn, "opening", 60000, "opening capital", "Test Treasurer", OPENED)
    set_halted(conn, False, "test")
    catalog_sync(conn, fake.client(), now=NOW, log=lambda _: None)
    for sku in LONE:
        sourcing.set_option(conn, row(sku, PRICE[sku]), NOW)
    sourcing.set_option(conn, row("POOL", 1800, units=24, most=2100, at=NOW - timedelta(hours=30)), NOW)
    plan = {"day_one": [{"slot": s, "sku": sku, "units": 7, "price_cents": 250} for s, sku in zip(TEST_SLOTS, LONE)]
            + [{"slot": s, "sku": "POOL", "units": 7, "price_cents": 250} for s in POOL_SLOTS]}
    projection = {"packs": [{"sku": sku, "units_per_pack": 12, "expected_cents": PRICE[sku], "max_cents": 1300}
                            for sku in LONE]
                  + [{"sku": "POOL", "units_per_pack": 24, "expected_cents": 1800, "max_cents": 2100}]}
    return conn.execute(
        "insert into first_fill_plans (loaded_by, label, source_note, plan, projection, slots, picked)"
        " values ('Test Loader', '9', 'round9/plan9.json', %s, %s, %s, true) returning id",
        (Jsonb(plan), Jsonb(projection), list(TEST_SLOTS))).fetchone()[0]


def store(conn, plan_id, **subs):
    for sku, sub in subs.items():
        conn.execute("insert into fill_substitutes (plan_id, sku, substitute_sku, max_cents, set_by)"
                     " values (%s, %s, %s, 1300, 'Test Runner')", (plan_id, sku, sub))


def stored(conn) -> dict[str, str]:
    return dict(conn.execute("select sku, substitute_sku from fill_substitutes order by sku").fetchall())


def run(schema_url, fake, *argv) -> int:  # noqa: F811
    return alternates.main(list(argv), bridge=fake.client, connect=lambda: open_in(*schema_url), now=NOW)


def shares(subs: dict[str, str]) -> dict[str, int]:
    count: dict[str, int] = {}
    for sub in subs.values():
        count[sub] = count.get(sub, 0) + 1
    return count


def test_four_lines_with_the_same_cheapest_substitute_spread_over_other_drinks(db, fake, schema_url, capsys):  # noqa: F811
    seed(db, fake)
    assert run(schema_url, fake, "--write", "--by", "Test Runner") == 0, capsys.readouterr().err
    subs = stored(db)
    assert set(subs) == set(LONE)                       # every lone line has a backup
    assert max(shares(subs).values()) <= alternates.SUBSTITUTE_SHARE_MAX
    assert len({subs[sku] for sku in LONE[1:]}) >= 2     # the four lines don't all lean on one drink
    with open_in(*schema_url) as conn:
        p = fill.preview(conn, fake.client(), NOW)
    assert p.ok and p.deviations == ()


def test_a_stored_substitute_shared_past_the_limit_is_replaced_on_a_rerun(db, fake, schema_url, capsys):  # noqa: F811
    """Plan #9's pile-up: four lines stored on the cheapest drink. A re-run keeps the first two (SKU order) and moves
    the others to the drink backing the fewest lines."""
    plan_id = seed(db, fake)
    store(db, plan_id, LINE1="CHEAP", LINE2="CHEAP", LINE3="CHEAP", LINE4="CHEAP")
    assert run(schema_url, fake, "--write", "--by", "Test Runner") == 0, capsys.readouterr().err
    out = capsys.readouterr().out
    subs = stored(db)
    assert shares(subs)["CHEAP"] == alternates.SUBSTITUTE_SHARE_MAX
    assert max(shares(subs).values()) <= alternates.SUBSTITUTE_SHARE_MAX
    assert subs == {"CHEAP": "LINE1", "LINE1": "CHEAP", "LINE2": "CHEAP", "LINE3": "LINE2", "LINE4": "LINE3"}
    assert out.count("CHEAP already backs 2 other lines") >= 2
    # A second run keeps them all.
    assert run(schema_url, fake, "--write", "--by", "Test Runner") == 0
    assert stored(db) == subs and "Changes" not in capsys.readouterr().out


def test_a_drink_at_the_limit_is_not_picked_even_when_cheapest(db, fake, schema_url, capsys):  # noqa: F811
    plan_id = seed(db, fake)
    store(db, plan_id, LINE1="CHEAP", LINE2="CHEAP")
    assert run(schema_url, fake) == 0, capsys.readouterr().err
    out = capsys.readouterr().out
    line3 = next(ln for ln in out.splitlines() if ln.startswith("- LINE3:"))
    assert "substitute" in line3 and "CHEAP Walmart" not in line3
    assert "CHEAP already backs 2 other lines" in line3
    with open_in(*schema_url) as conn:
        result = alternates.backups(conn, fake.client(), NOW)
    after = {ln.sku: ln.after.sku for ln in result.lines if ln.substitutes}
    assert "CHEAP" not in (after["LINE3"], after["LINE4"])
    assert max(shares(after).values()) <= alternates.SUBSTITUTE_SHARE_MAX


def test_a_stored_substitute_released_later_in_the_run_does_not_block_an_earlier_line(
        db, fake, schema_url, capsys):  # noqa: F811
    """Sol, #268: LINE2 and LINE3 have CHEAP stored, and LINE3 then gets a same-drink backup, so CHEAP backs one
    line. LINE1, judged before them, still gets CHEAP: only lines already judged in the run count."""
    plan_id = seed(db, fake)
    sourcing.set_option(db, row("LINE3", PRICE["LINE3"], store="Costco"), NOW)
    lookup(db, "LINE3", "Walmart", 12, 1050)
    store(db, plan_id, LINE2="CHEAP", LINE3="CHEAP")
    assert run(schema_url, fake, "--write", "--by", "Test Runner") == 0, capsys.readouterr().err
    subs = stored(db)
    assert subs["LINE1"] == "CHEAP" and subs["LINE2"] == "CHEAP" and "LINE3" not in subs
    assert sourcing.options_for(db, ["LINE3"])[-1].store == "Walmart"
