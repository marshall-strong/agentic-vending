"""The agent may name a backup drink for a slot (Kevin, 30 Nov; #270): another drink the worker buys if the slot's
product can't be bought. It goes on the line as the alternate, with its own `sku`, bought as that drink's checked
primary sourcing row says, like the fill's substitutes. One that can't be used is dropped with a warning and the
line goes without it: a backup never refuses the order. Preview and submit send the same body."""

from dataclasses import replace
from datetime import timedelta

import pytest

from tests.test_planner import (
    CATALOG, COKE, CONFIG, EMPTY_17, FRIDAY_MIDNIGHT, PICKLE, SPRITE, THURSDAY_NOON, TUESDAY, codes, current, desired,
    line, pickle_17,
)
from vending.planner import (
    ALTERNATE_DROPPED, CatalogProduct, DesiredSlot, PurchaseOption, SlotState, Sourcing, plan_restock,
)

SPRITE_BACKUP = PurchaseOption("Walmart", 12, "6.00", expected_price_per_pack="5.00", sku=SPRITE)


def with_backup(slot: DesiredSlot, backup: PurchaseOption | None = SPRITE_BACKUP) -> DesiredSlot:
    return replace(slot, backup=backup)


def warned(p, slot, why) -> bool:
    return any(w.startswith(f"{ALTERNATE_DROPPED}: slot {slot}:") and why in w for w in p.warnings)


# --- The planner (pure) ----------------------------------------------------------------------------------------

def test_a_backup_drink_is_the_lines_alternate_with_its_own_sku():
    p = plan_restock(current(slots=EMPTY_17), desired(with_backup(pickle_17())), CONFIG, TUESDAY)
    assert p.ok, p.refusals
    body = line(p, "17").to_api()
    assert body["primary"]["sku"] == PICKLE and body["alternate"]["sku"] == SPRITE
    assert body["alternate"]["store"] == "Walmart" and body["alternate"]["max_price_per_pack"] == "6.00"
    assert body["alternate"]["change_product"] is True


def test_the_plan_hash_covers_the_backup():
    without = plan_restock(current(slots=EMPTY_17), desired(pickle_17()), CONFIG, TUESDAY)
    with_it = plan_restock(current(slots=EMPTY_17), desired(with_backup(pickle_17())), CONFIG, TUESDAY)
    assert without.plan_hash and with_it.plan_hash and without.plan_hash != with_it.plan_hash


def test_the_worst_case_counts_the_dearer_of_primary_and_backup():
    dear = PurchaseOption("Walmart", 4, "20.00", expected_price_per_pack="15.00", sku=SPRITE)   # 2 x $20.00
    p = plan_restock(current(slots=EMPTY_17), desired(with_backup(pickle_17(price="6.00"), dear)), CONFIG, TUESDAY)
    assert p.ok, p.refusals
    assert p.cost.max_cents == 4000 and p.cost.expected_cents == 2799


def test_one_drink_backs_at_most_two_lines():
    empty = {s: SlotState(s, None, None, 0, None) for s in ("17", "18", "25")}
    slots = [with_backup(DesiredSlot(s, product=PICKLE, sale_price="3.00", fill_to=6)) for s in ("17", "18", "25")]
    p = plan_restock(current(slots=empty), desired(*slots), CONFIG, TUESDAY)
    assert p.ok, p.refusals
    assert [line(p, s).purchase.alternate is not None for s in ("17", "18", "25")] == [True, True, False]
    assert warned(p, "25", "already backs 2 other lines")


@pytest.mark.parametrize("case, slots, backup, why", [
    ("same product", EMPTY_17, replace(SPRITE_BACKUP, sku=PICKLE), "same product as the primary"),
    ("not in the catalog", EMPTY_17, replace(SPRITE_BACKUP, sku="NOT-A-DRINK"), "not active in the catalog"),
    ("inactive", EMPTY_17, replace(SPRITE_BACKUP, sku="OLD-SODA"), "not active in the catalog"),
    ("slot holds units", {}, SPRITE_BACKUP, "only into an empty slot"),
    ("over its max", EMPTY_17, replace(SPRITE_BACKUP, expected_price_per_pack="7.00"), "over its max"),
    ("below the floor", EMPTY_17, replace(SPRITE_BACKUP, max_price_per_pack="40.00"), "would need a price"),
])
def test_a_backup_that_cant_be_used_is_dropped_not_refused(case, slots, backup, why):
    p = plan_restock(current(slots=slots), desired(with_backup(pickle_17(), backup)), CONFIG, TUESDAY)
    assert codes(p) == [], p.refusals
    assert line(p, "17").purchase.alternate is None
    assert any("slot 17:" in w and why in w for w in p.warnings), p.warnings


# --- Second review of #273 -------------------------------------------------------------------------------------

def test_a_backup_off_the_bridges_schema_is_dropped():
    """A checked row's link over the bridge's 2,083 characters, or a 65-character SKU, passed the planner and failed
    the bridge's schema (`PurchaseChoice`)."""
    long_url = replace(SPRITE_BACKUP, url="https://www.walmart.com/ip/" + "a" * 2100)
    p = plan_restock(current(slots=EMPTY_17), desired(with_backup(pickle_17(), long_url)), CONFIG, TUESDAY)
    assert codes(p) == [] and line(p, "17").purchase.alternate is None
    assert warned(p, "17", "url isn't a link the bridge takes") and warned(p, "17", "2083")
    long_sku = "X" * 65
    state = replace(current(slots=EMPTY_17), catalog=(*CATALOG, CatalogProduct(long_sku)))
    config = replace(CONFIG, capacity_overrides={**CONFIG.capacity_overrides, long_sku: 10})
    p = plan_restock(state, desired(with_backup(pickle_17(), replace(SPRITE_BACKUP, sku=long_sku))), config, TUESDAY)
    assert codes(p) == [] and line(p, "17").purchase.alternate is None and warned(p, "17", "sku isn't text")


CHEAP = Sourcing(PICKLE, PurchaseOption("BJs", 12, "15.00", expected_price_per_pack="14.00"))
DEAR = PurchaseOption("Walmart", 12, "30.00", expected_price_per_pack="25.00", sku=SPRITE)


def test_a_backup_never_turns_an_affordable_order_into_a_refusal():
    """$70.00 spendable and the $53.00 floor: a $15.00 primary fits, and a $30.00 backup would leave $40.00. The
    backup is dropped, the order goes, and the hash is the primary-only plan's."""
    alone = plan_restock(current(slots=EMPTY_17, balance=7000), desired(pickle_17(), sourcing=[CHEAP]), CONFIG,
                         TUESDAY)
    p = plan_restock(current(slots=EMPTY_17, balance=7000), desired(with_backup(pickle_17(), DEAR), sourcing=[CHEAP]),
                     CONFIG, TUESDAY)
    assert alone.ok and p.ok, p.refusals
    assert line(p, "17").purchase.alternate is None and warned(p, "17", "worst case over what it may spend")
    assert p.plan_hash == alone.plan_hash and p.cost.max_cents == 1500
    # With room for it, it stays.
    p = plan_restock(current(slots=EMPTY_17, balance=9000), desired(with_backup(pickle_17(), DEAR), sourcing=[CHEAP]),
                     CONFIG, TUESDAY)
    assert p.ok and line(p, "17").purchase.alternate.sku == SPRITE and p.cost.max_cents == 3000


def test_backups_are_kept_in_slot_order_while_they_fit_and_a_cap_drops_them_too():
    empty = {s: SlotState(s, None, None, 0, None) for s in ("17", "18")}
    slots = [with_backup(DesiredSlot(s, product=PICKLE, sale_price="3.00", fill_to=6), DEAR) for s in ("17", "18")]
    # $30.00 + $15.00 = $45.00 leaves $55.00 of $100.00; both backups ($60.00) would leave $40.00.
    p = plan_restock(current(slots=empty, balance=10000), desired(*slots, sourcing=[CHEAP]), CONFIG, TUESDAY)
    assert p.ok and [line(p, s).purchase.alternate is not None for s in ("17", "18")] == [True, False]
    # The fill's own cap on the purchases (`max_purchases_cents`) drops a backup the same way.
    capped = replace(CONFIG, max_purchases_cents=4000)
    p = plan_restock(current(slots=empty), desired(*slots, sourcing=[CHEAP]), capped, TUESDAY)
    assert p.ok and p.cost.max_cents == 3000 and warned(p, "18", "over what it may spend")
    assert line(p, "17").purchase.alternate is None and warned(p, "17", "over what it may spend")


def test_the_wildcards_backup_is_in_no_other_slot():
    """Second review: two empty slots could name the same backup when one is the wildcard."""
    empty = {s: SlotState(s, None, None, 0, None) for s in ("17", "18")}
    slots = [with_backup(DesiredSlot("17", product=PICKLE, sale_price="3.00", fill_to=6)),
             with_backup(DesiredSlot("18", product=COKE, sale_price="3.00", fill_to=6))]
    p = plan_restock(current(slots=empty), desired(*slots), replace(CONFIG, wildcard_slot="17"), TUESDAY)
    assert codes(p) == [], p.refusals
    assert line(p, "17").purchase.alternate.sku == SPRITE and line(p, "18").purchase.alternate is None
    assert warned(p, "18", "the wildcard's backup (slot 17)")


def test_a_backup_follows_the_primaries_cutoff_policy():
    """Past the Amazon cutoff a primary only warns, so an Amazon backup is kept (with the warning); past an in-store
    cutoff a primary is refused, so an in-store backup is dropped."""
    amazon = PurchaseOption("Amazon", 12, "6.00", url="https://www.amazon.com/dp/SPRITE", sku=SPRITE)
    p = plan_restock(current(slots=EMPTY_17), desired(with_backup(pickle_17(), amazon)), CONFIG, THURSDAY_NOON)
    assert p.ok and line(p, "17").purchase.alternate.sku == SPRITE
    assert any("Amazon cutoff" in w for w in p.warnings)
    bjs = replace(SPRITE_BACKUP, store="BJs")
    p = plan_restock(current(slots=EMPTY_17), desired(with_backup(pickle_17(), bjs)), CONFIG, FRIDAY_MIDNIGHT)
    assert line(p, "17").purchase.alternate is None and warned(p, "17", "BJs cutoff")


# --- The agent's tools, through the MCP server and the fake bridge (database) ----------------------------------

psycopg = pytest.importorskip("psycopg")

from tests.conftest import store_poll  # noqa: E402
from tests.test_desired_state import (NOW, desired as agent_desired, fake, ready, restock_15,  # noqa: E402,F401
                                      stocked, table_row)
from tests.test_server import call, db  # noqa: E402,F401  (db is a fixture)
from vending import ledger, sourcing  # noqa: E402


@pytest.fixture(autouse=True)
def monday(monkeypatch):
    monkeypatch.setattr(ledger, "db_now", lambda conn: NOW)


def sold_out(conn, fake):  # noqa: F811
    """Slot 15's 8 Coca-Cola all sold, a fresh Costco row for it, and Pickle Potion's own checked Walmart row."""
    ready(conn, capacity=8)
    stocked(conn)
    store_poll(conn, "sold", "2026-11-09T10:00:00+00:00", {"15": (250, 108)})
    table_row(conn, fake)
    pickle_row(conn)


def pickle_row(conn, checked=NOW - timedelta(days=1), **over):
    sourcing.set_option(conn, sourcing.Option(**{**dict(
        sku="PICKLE", rank="primary", store="Walmart", units_per_pack=12, expected_cents=900, max_cents=1000,
        url=None, pack_description="12 x 12 oz cans", checked_at=checked, checked_by="test"), **over}), NOW)


def backed(backup: str | None) -> dict:
    slot = restock_15(fill_to=8)
    if backup is not None:
        slot["backup"] = backup
    return agent_desired(slot).model_dump()


def preview_and_submit(desired: dict) -> tuple[dict, dict]:
    previewed = call("preview_desired_state", {"desired": desired}).structuredContent
    reply = call("submit_desired_state", {"desired": desired, "expected_plan_hash": previewed["plan_hash"]}
                 ).structuredContent
    return previewed, reply


def test_the_agent_names_a_backup_drink_and_the_bridge_takes_it(db, fake):  # noqa: F811
    sold_out(db, fake)
    previewed, reply = preview_and_submit(backed("PICKLE"))
    assert previewed["success"] and previewed["plan_hash"], previewed
    assert reply["success"], reply
    [posted] = fake.posts
    assert posted["lines"] == [ln["api"] for ln in previewed["lines"]]
    [body] = posted["lines"]
    assert body["primary"]["sku"] == "COKE20" and body["alternate"]["sku"] == "PICKLE"
    assert (body["alternate"]["store"], body["alternate"]["units_per_pack"], body["alternate"]["max_price_per_pack"]) \
        == ("Walmart", 12, "10.00")
    assert reply["warnings"] == previewed["warnings"]


def test_without_a_backup_the_request_is_as_before(db, fake):  # noqa: F811
    sold_out(db, fake)
    _, reply = preview_and_submit(backed(None))
    assert reply["success"] and "alternate" not in fake.posts[0]["lines"][0]


@pytest.mark.parametrize("backup, code, why", [
    ("COKE20", "alternate_same_sku_dropped", "same product as the primary"),
    ("NOT-A-DRINK", "alternate_dropped", "no checked primary price"),
])
def test_a_backup_the_bridge_or_the_table_cant_take_is_dropped(db, fake, backup, code, why):  # noqa: F811
    sold_out(db, fake)
    previewed, reply = preview_and_submit(backed(backup))
    assert reply["success"], reply
    assert "alternate" not in fake.posts[0]["lines"][0]
    assert any(w.startswith(f"{code}: slot 15:") and why in w for w in reply["warnings"]), reply["warnings"]
    assert reply["warnings"] == previewed["warnings"]


def test_a_sourcing_row_whose_link_the_bridge_would_refuse_is_dropped_and_the_order_goes(db, fake):  # noqa: F811
    """Second review: a checked row with a 2,100-character link went out as the backup and failed the schema."""
    sold_out(db, fake)
    pickle_row(db, url="https://www.walmart.com/ip/" + "a" * 2100)
    previewed, reply = preview_and_submit(backed("PICKLE"))
    assert reply["success"], reply
    [posted] = fake.posts
    assert posted["lines"] == [ln["api"] for ln in previewed["lines"]] and "alternate" not in posted["lines"][0]
    assert any(w.startswith("alternate_dropped: slot 15:") and "isn't a link the bridge takes" in w
               for w in reply["warnings"])


def test_a_backup_with_an_old_or_missing_price_is_dropped(db, fake):  # noqa: F811
    sold_out(db, fake)
    pickle_row(db, checked=NOW - timedelta(days=9))
    previewed = call("preview_desired_state", {"desired": backed("PICKLE")}).structuredContent
    assert previewed["success"] and "alternate" not in previewed["lines"][0]["api"]
    assert any(w.startswith("alternate_dropped: slot 15:") and "over a week ago" in w for w in previewed["warnings"])
