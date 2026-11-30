"""Tests for the restock planner. Run from the repo root:

    python -m pytest

Every fixture is synthetic: made-up products, prices and stock, chosen so the
arithmetic is easy to check by hand. Times use a fixed Eastern offset so the
tests don't need the IANA time zone database (Windows lacks it).
"""

from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from fractions import Fraction

from tests.conftest import TEST_SLOTS
from vending.planner import (
    MAX_NAME,
    PULL_UNKNOWN,
    BACK_STOCK,
    PURCHASE,
    RESTOCK,
    ALTERNATE_SAME_SKU_DROPPED,
    SPENDABLE_FLOOR_CENTS,
    SWITCH,
    CatalogProduct,
    ClosetStock,
    Config,
    CurrentState,
    DesiredSlot,
    DesiredState,
    PendingRequest,
    PurchaseOption,
    SlotState,
    Sourcing,
    plan_restock,
)

EDT = timezone(timedelta(hours=-4), "EDT")
TUESDAY = datetime(2026, 10, 20, 12, 0, tzinfo=EDT)         # before every cutoff
WEDNESDAY_LATE = datetime(2026, 10, 21, 23, 59, tzinfo=EDT)
THURSDAY_NOON = datetime(2026, 10, 22, 12, 0, tzinfo=EDT)    # past Amazon only
THURSDAY_LAST_MINUTE = datetime(2026, 10, 22, 23, 59, 30, tzinfo=EDT)
FRIDAY_MIDNIGHT = datetime(2026, 10, 23, 0, 0, tzinfo=EDT)   # past everything
SATURDAY = datetime(2026, 10, 24, 9, 0, tzinfo=EDT)          # a new week

MTDEW = "MTDEW-20OZ"
COKE = "COKE-20OZ"
PICKLE = "PICKLE-POTION-12OZ"
SPRITE = "SPRITE-20OZ"


def counted(units: int) -> dict[str, int]:
    """Every test product counted at `units` a column, so the chart doesn't apply."""
    return {p: units for p in (MTDEW, COKE, PICKLE, SPRITE)}


CONFIG = Config(slots=TEST_SLOTS, capacity_overrides=counted(10), timezone=EDT)

MTDEW_URL = "https://www.amazon.com/dp/MTDEW"
PICKLE_URL = "https://www.amazon.com/dp/PICKLE"

CATALOG = (
    CatalogProduct(MTDEW),
    CatalogProduct(COKE),
    CatalogProduct(PICKLE),
    CatalogProduct(SPRITE),
    CatalogProduct("OLD-SODA", active=False),
)

# The worked examples from "The pricing gate": floors 55c / 70c, 160c, 270c. Mountain Dew's alternate is the same
# drink at another store, as every sourcing-table alternate is; the planner never sends it (#270).
TABLE = (
    Sourcing(MTDEW,
             PurchaseOption("BJs", 24, "12.00", expected_price_per_pack="10.00"),
             PurchaseOption("Amazon", 12, "7.50", url=MTDEW_URL, expected_price_per_pack="6.50")),
    Sourcing(COKE, PurchaseOption("Walmart", 24, "34.99", expected_price_per_pack="29.99")),
    Sourcing(PICKLE, PurchaseOption("Amazon", 12, "29.99", url=PICKLE_URL,
                                    expected_price_per_pack="27.99")),
)

SPRITE_SOURCING = Sourcing(SPRITE, PurchaseOption("Walmart", 12, "6.00"))


def current(slots=None, closet=(), pending=(), balance=60000, table=TABLE) -> CurrentState:
    """Slot 15 holds 4 Mountain Dew at $2.50; every other slot is full of Coke at $2.00."""
    base = {s: SlotState(s, COKE, 200, 10, 125) for s in TEST_SLOTS}
    base["15"] = SlotState("15", MTDEW, 250, 4, 50)
    base.update(slots or {})
    return CurrentState(tuple(base.values()), tuple(closet), tuple(pending),
                        CATALOG, tuple(table), balance)


def desired(*changes: DesiredSlot, off_cycle=False, sourcing=()) -> DesiredState:
    """Every slot kept, except the ones given."""
    by_slot = {c.slot: c for c in changes}
    return DesiredState(tuple(by_slot.get(s, DesiredSlot(s, keep=True)) for s in TEST_SLOTS),
                        off_cycle, tuple(sourcing))


def plan(*changes, now=TUESDAY, config=CONFIG, off_cycle=False, sourcing=(), **state):
    return plan_restock(current(**state), desired(*changes, off_cycle=off_cycle, sourcing=sourcing),
                        config, now)


def restock_15(price="2.50", fill_to=10) -> DesiredSlot:
    return DesiredSlot("15", product=MTDEW, sale_price=price, fill_to=fill_to)


def pickle_17(price="3.00", fill_to=6) -> DesiredSlot:
    return DesiredSlot("17", product=PICKLE, sale_price=price, fill_to=fill_to)


# Slot 17 empty: a substitute (another drink) goes only into an empty slot.
EMPTY_17 = {"17": SlotState("17", None, None, 0, None)}


def codes(p) -> list[str]:
    return [r.code for r in p.refusals]


def line(p, slot):
    return next(ln for ln in p.lines if ln.slot == slot)


def floor_of(p, slot):
    return next(f for f in p.floors if f.slot == slot)


class SlotCases(unittest.TestCase):
    """David's cases: no change, restock, price only, switch."""

    def test_nothing_to_load(self):
        # The API refuses a request with no lines, so there is nothing to send.
        p = plan()
        self.assertEqual(codes(p), ["nothing_to_load"])
        self.assertEqual(p.lines, ())
        self.assertEqual(p.floors, ())

    def test_identical_target_is_no_change(self):
        p = plan(restock_15(fill_to=4), pickle_17(), closet=[ClosetStock(PICKLE, 6, 250)])
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual([ln.slot for ln in p.lines], ["17"])

    def test_fill_below_on_hand_leaves_units_in_place(self):
        p = plan(restock_15(fill_to=2))
        self.assertEqual(codes(p), ["nothing_to_load"])

    def test_restock_buys_the_shortfall(self):
        ln = line(plan(restock_15()), "15")
        self.assertEqual((ln.action, ln.source), (RESTOCK, PURCHASE))
        self.assertFalse(ln.change_product)
        self.assertEqual((ln.units_staying, ln.units_to_load), (4, 6))
        self.assertEqual(ln.purchase.units_short, 6)
        self.assertEqual((ln.purchase.primary.store, ln.purchase.primary.packs), ("BJs", 1))
        self.assertEqual(ln.purchase.primary.units_to_closet, 18)
        # The table's Amazon alternate is the same drink, which the bridge refuses (#270): dropped.
        self.assertIsNone(ln.purchase.alternate)

    def test_fill_to_defaults_to_capacity(self):
        ln = line(plan(DesiredSlot("15", product=MTDEW, sale_price="2.50")), "15")
        self.assertEqual((ln.fill_to, ln.units_to_load), (10, 6))

    def test_closet_that_covers_the_load_is_used(self):
        p = plan(restock_15(), closet=[ClosetStock(MTDEW, 9, 50)])
        ln = line(p, "15")
        self.assertEqual((ln.source, ln.units_to_load, ln.purchase), (BACK_STOCK, 6, None))
        self.assertEqual(p.cost.max_cents, 0)

    def test_closet_that_falls_short_is_left_alone(self):
        # A line has one source, so 4 in the closet can't top up a purchase.
        p = plan(restock_15(), closet=[ClosetStock(MTDEW, 4, 50)])
        ln = line(p, "15")
        self.assertEqual((ln.source, ln.purchase.units_short), (PURCHASE, 6))
        self.assertTrue(any("fill_to 8" in w for w in p.warnings))

    def test_closet_is_shared_out_in_slot_order(self):
        p = plan(restock_15(), DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=6),
                 closet=[ClosetStock(MTDEW, 8, 50)])
        self.assertEqual(line(p, "15").source, BACK_STOCK)
        self.assertEqual(line(p, "16").source, PURCHASE)    # only 2 left

    def test_price_only_is_refused(self):
        p = plan(restock_15(price="3.00", fill_to=4))
        self.assertEqual(codes(p), ["price_only_unsupported"])
        self.assertEqual(p.lines, ())
        # The floor still shows: 50c x 1.08 = 54c -> 55c.
        self.assertEqual(floor_of(p, "15").floor_cents, 55)

    def test_price_change_rides_on_a_restock(self):
        p = plan(restock_15(price="3.00", fill_to=5))
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(line(p, "15").sale_price_cents, 300)

    def test_switch_from_the_closet(self):
        p = plan(pickle_17(), closet=[ClosetStock(PICKLE, 6, 250)])
        self.assertTrue(p.ok, p.refusals)
        ln = line(p, "17")
        self.assertEqual((ln.action, ln.source, ln.change_product), (SWITCH, BACK_STOCK, True))
        self.assertEqual((ln.pulled_product, ln.units_pulled), (COKE, 10))
        self.assertEqual((ln.units_staying, ln.units_to_load), (0, 6))

    def test_switch_by_buying(self):
        ln = line(plan(pickle_17()), "17")
        self.assertEqual((ln.action, ln.source, ln.purchase.primary.packs), (SWITCH, PURCHASE, 1))

    def test_pulled_units_are_not_loaded_at_the_same_visit(self):
        # Slot 16's Coke goes to the closet; slot 25 buys its Coke instead,
        # until David confirms a line may load what another line pulls.
        p = plan(
            DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=10),
            DesiredSlot("25", product=COKE, sale_price="2.00", fill_to=10),
            slots={"25": SlotState("25", PICKLE, 300, 5, 250)})
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual((line(p, "16").pulled_product, line(p, "16").units_pulled), (COKE, 10))
        self.assertEqual(line(p, "25").source, PURCHASE)
        self.assertEqual(floor_of(p, "25").floor_cents, 160)

    def test_swapping_products_buys_both(self):
        p = plan(DesiredSlot("15", product=COKE, sale_price="2.00", fill_to=4),
                 DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=10))
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual({line(p, s).source for s in ("15", "16")}, {PURCHASE})

    def test_switch_into_an_empty_slot_pulls_nothing(self):
        p = plan(pickle_17(), slots={"17": SlotState("17", None, None, 0, None)})
        ln = line(p, "17")
        self.assertEqual((ln.action, ln.change_product, ln.units_pulled), (SWITCH, True, 0))
        self.assertIsNone(ln.pulled_product)


class Purchases(unittest.TestCase):
    def test_packs_round_up_per_option(self):
        config = Config(slots=TEST_SLOTS, capacity_overrides=counted(30), timezone=EDT)
        ln = line(plan(restock_15(fill_to=29), config=config), "15")    # 25 short
        self.assertEqual((ln.purchase.primary.packs, ln.purchase.primary.units_to_closet), (2, 23))

    def test_a_substitutes_packs_round_up_on_their_own(self):
        config = Config(slots=TEST_SLOTS, capacity_overrides=counted(30), timezone=EDT)
        sub = Sourcing(PICKLE, TABLE[2].primary, PurchaseOption("Walmart", 12, "7.50", sku=SPRITE))
        ln = line(plan(pickle_17(fill_to=25), config=config, sourcing=[sub], slots=EMPTY_17), "17")   # 25 short
        self.assertEqual((ln.purchase.primary.packs, ln.purchase.primary.units_to_closet), (3, 11))
        self.assertEqual((ln.purchase.alternate.sku, ln.purchase.alternate.packs,
                          ln.purchase.alternate.units_to_closet), (SPRITE, 3, 11))

    def test_exact_multiple_buys_no_extra_pack(self):
        config = Config(slots=TEST_SLOTS, capacity_overrides=counted(30), timezone=EDT)
        ln = line(plan(restock_15(fill_to=28), config=config), "15")    # 24 short
        self.assertEqual((ln.purchase.primary.packs, ln.purchase.primary.units_to_closet), (1, 0))

    def test_two_slots_buy_separately(self):
        # Until David confirms one line may load another line's purchase.
        p = plan(restock_15(), DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=6))
        self.assertEqual(line(p, "15").purchase.primary.packs, 1)
        self.assertEqual(line(p, "16").purchase.primary.packs, 1)
        self.assertEqual(p.cost.max_cents, 2 * 1200)
        self.assertNotIn("note", p.request())

    def test_a_pooled_plan_buys_once_for_all_of_a_products_slots(self):
        # `vending.fill`'s day-one plan: 6 short in slot 15 and 6 in slot 16 is one 24-pack, not two.
        p = plan_restock(current(), replace(desired(
            restock_15(), DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=6)), pool=True),
            CONFIG, TUESDAY)
        self.assertTrue(p.ok, p.refusals)
        first, fed = line(p, "15"), line(p, "16")
        self.assertEqual((first.source, first.purchase.primary.packs, first.purchase.alternate),
                         (PURCHASE, 1, None))
        self.assertEqual(first.purchase.feeds, (("16", 6),))
        self.assertEqual(first.purchase.primary.units_to_closet, 12)    # 24 bought, 6 + 6 loaded
        self.assertEqual((fed.source, fed.fed_by, fed.units_to_load, fed.purchase), (BACK_STOCK, "15", 6, None))
        self.assertEqual(fed.to_api()["load"], {"sku": MTDEW, "units": 6, "sale_price": "2.50",
                                                "change_product": True})
        self.assertEqual(p.cost.max_cents, 1200)                        # the dearer option, once
        # The fed slot sells units the purchase bought, so their cost sets its floor.
        self.assertEqual([part.source.split(",")[0] for part in floor_of(p, "16").parts], ["primary BJs 24-pack"])
        body = p.request()
        self.assertIn("15=6", body["note"])
        self.assertIn("16=6", body["note"])
        self.assertIn("slot 15's purchase", p.directive)
        self.assertIn("for slots 15, 16", p.directive)

    def test_a_pooled_purchase_past_its_cutoff_makes_its_fed_slots_late_too(self):
        p = plan_restock(current(), replace(desired(pickle_17(), DesiredSlot(
            "18", product=PICKLE, sale_price="3.00", fill_to=6)), pool=True), CONFIG, THURSDAY_NOON)
        self.assertTrue(p.ok, p.refusals)
        self.assertTrue(any("Amazon cutoff" in w and "17, 18" in w for w in p.warnings), p.warnings)

    def test_a_pooled_plan_may_not_load_more_than_twenty_packs_on_one_line(self):
        config = Config(slots=TEST_SLOTS, capacity_overrides=counted(30), timezone=EDT)
        slots = [DesiredSlot(s, product=PICKLE, sale_price="3.00", fill_to=30) for s in TEST_SLOTS[2:11]]
        p = plan_restock(current(), replace(desired(*slots), pool=True), config, TUESDAY)
        self.assertIn("too_many_packs", codes(p))                       # 270 units in 12-packs is 23

    def test_a_pooled_note_names_each_lines_supplier_and_keeps_closet_loads_apart(self):
        """Sol round 2, finding 5: with 7 already in the closet and three slots needing 7 each, the plan buys 14
        and one slot loads the closet's 7. The note sent all three loads to the new units."""
        three = TEST_SLOTS[2:5]
        p = plan_restock(current(closet=[ClosetStock(PICKLE, 7, 250)]), replace(desired(
            *(DesiredSlot(s, product=PICKLE, sale_price="3.00", fill_to=7) for s in three)), pool=True),
            CONFIG, TUESDAY)
        self.assertTrue(p.ok, p.refusals)
        closet, buyer, fed = (line(p, s) for s in three)
        self.assertEqual((closet.source, closet.fed_by), (BACK_STOCK, None))
        self.assertEqual((buyer.source, buyer.purchase.feeds), (PURCHASE, ((three[2], 7),)))
        self.assertEqual(fed.fed_by, three[1])
        note = p.request()["note"]
        self.assertIn(f"From slot {three[1]}'s purchase: {three[1]}=7, {three[2]}=7.", note)
        self.assertIn(f"From closet stock: {three[0]}=7.", note)
        # The closet line is never said to load the new units.
        self.assertNotIn(f"{three[0]}=7, {three[1]}", note)
        self.assertNotIn("Back-stock lines load units bought", note)

    def test_a_pooled_note_for_twenty_slots_stays_under_the_bridges_limit(self):
        from types import SimpleNamespace as Ln

        from vending.planner import MAX_NOTE, _pool_note
        slots = [str(n) for n in range(10, 50, 2)]                      # 20 two-digit slots
        bought = Ln(feeds=())

        def buy(s):
            return Ln(slot=s, units_to_load=12, fed_by=None, purchase=bought)

        def fed(s, by):
            return Ln(slot=s, units_to_load=12, fed_by=by, purchase=None)

        def closet(s):
            return Ln(slot=s, units_to_load=12, fed_by=None, purchase=None)

        cases = {
            "pairs": [ln for a, b in zip(slots[::2], slots[1::2]) for ln in (buy(a), fed(b, a))],
            "alone": [buy(s) for s in slots],
            "one buyer": [buy(slots[0]), *(fed(s, slots[0]) for s in slots[1:])],
            "mixed": [buy(slots[0]), *(fed(s, slots[0]) for s in slots[1:8]), *(closet(s) for s in slots[8:14]),
                      *(buy(s) for s in slots[14:])],
        }
        for name, lines in cases.items():
            note = _pool_note(tuple(lines))
            self.assertLessEqual(len(note), MAX_NOTE, (name, len(note), note))
            for s in slots:
                self.assertIn(f"{s}=12", note, name)

    def test_given_sourcing_beats_the_table(self):
        given = Sourcing(MTDEW, PurchaseOption("Walmart", 6, "4.49"))
        ln = line(plan(restock_15(), sourcing=[given]), "15")
        self.assertEqual((ln.purchase.primary.store, ln.purchase.primary.packs), ("Walmart", 1))
        self.assertIsNone(ln.purchase.alternate)

    def test_extra_units_ride_on_the_first_line_only(self):
        given = Sourcing(MTDEW, TABLE[0].primary, extra_units_to_closet=20)
        p = plan(restock_15(), DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=6),
                 sourcing=[given])
        first = line(p, "15").purchase.primary
        self.assertEqual((first.packs, first.units_to_closet), (2, 42))    # 6 + 20 -> 2 x 24
        self.assertEqual(line(p, "16").purchase.primary.packs, 1)

    def test_extra_units_with_nothing_bought_is_a_warning(self):
        given = Sourcing(PICKLE, TABLE[2].primary, extra_units_to_closet=12)
        p = plan(restock_15(), sourcing=[given])
        self.assertTrue(p.ok, p.refusals)
        self.assertTrue(any("extra_units_to_closet" in w for w in p.warnings))

    def test_too_many_packs(self):
        # 6 short + 20 extra in single cans is 26 packs; a line takes 20.
        given = Sourcing(MTDEW, PurchaseOption("Walmart", 1, "1.00"), extra_units_to_closet=20)
        p = plan(restock_15(), sourcing=[given])
        self.assertEqual(codes(p), ["too_many_packs"])
        self.assertEqual(line(p, "15").purchase.primary.packs, 26)


class Costs(unittest.TestCase):
    def test_expected_uses_primary_expected_max_uses_dearer_option(self):
        p = plan(restock_15())
        self.assertEqual(p.cost.expected_cents, 1000)   # 1 x $10.00 at BJs
        self.assertEqual(p.cost.max_cents, 1200)        # BJs $12.00 beats Amazon $7.50
        self.assertEqual(p.cost.balance_left_at_max_cents, 60000 - 1200)

    def test_a_substitute_can_be_the_worst_case(self):
        # 6 short: one Pickle Potion 12-pack at $29.99, or two Sprite 4-packs at $20.00 = $40.00.
        sub = Sourcing(PICKLE, TABLE[2].primary, PurchaseOption("Walmart", 4, "20.00", sku=SPRITE))
        p = plan(pickle_17(price="6.00"), sourcing=[sub], slots=EMPTY_17)    # Sprite at $5.00 a unit
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(p.cost.max_cents, 4000)
        self.assertEqual(p.cost.expected_cents, 2799)

    def test_expected_price_is_borrowed_from_the_table(self):
        same = Sourcing(MTDEW, PurchaseOption("BJs", 24, "13.00"))
        other = Sourcing(MTDEW, PurchaseOption("BJs", 12, "8.00"))
        self.assertEqual(plan(restock_15(), sourcing=[same]).cost.expected_cents, 1000)
        self.assertEqual(plan(restock_15(), sourcing=[other]).cost.expected_cents, 800)

    def test_midweek_adds_the_visit_fee(self):
        p = plan(restock_15(), off_cycle=True)
        self.assertEqual(p.cost.visit_fee_cents, 2500)
        self.assertEqual((p.cost.expected_cents, p.cost.max_cents), (3500, 3700))

    def test_balance_check_uses_max_plus_fee(self):
        self.assertIn("insufficient_balance", codes(plan(restock_15(), off_cycle=True, balance=3699)))
        # Max plus fee is 37.00, and the $53.00 spendable floor must be left after it.
        self.assertTrue(plan(restock_15(), off_cycle=True, balance=3700 + SPENDABLE_FLOOR_CENTS).ok)

    def test_the_spendable_floor_holds_after_the_worst_case(self):
        """Kevin, 19 Nov: a restock may spend down to the $53.00 floor (one midweek fee plus a week of model
        spend), never under it; at exactly the floor it passes."""
        self.assertEqual(SPENDABLE_FLOOR_CENTS, 5300)
        at_floor = plan(restock_15(), balance=1200 + 5300)
        self.assertTrue(at_floor.ok)
        self.assertEqual(at_floor.cost.balance_left_at_max_cents, 5300)
        short = plan(restock_15(), balance=1200 + 5299)
        self.assertEqual(codes(short), ["below_spendable_floor"])
        message = short.refusals[0].message
        self.assertIn("$53.00 spendable floor", message)
        self.assertIn("cut at least $0.01", message)
        self.assertIn("slot 15 $12.00", message)
        self.assertIsNone(short.plan_hash)

    def test_the_floor_never_blocks_a_plan_that_spends_nothing(self):
        """Sol, round 2: the floor limits what a plan spends. A closet-only load costs $0, so it passes even with
        spendable already under the floor; any purchase that would leave spendable under it is refused."""
        free = plan(restock_15(), closet=[ClosetStock(MTDEW, 9, 50)], balance=5299)
        self.assertTrue(free.ok, free.refusals)
        self.assertEqual(free.cost.max_cents, 0)
        penny = Sourcing(MTDEW, PurchaseOption("Walmart", 24, "0.01"))
        self.assertEqual(plan(restock_15(), sourcing=[penny], balance=5301).cost.max_cents, 1)
        self.assertTrue(plan(restock_15(), sourcing=[penny], balance=5301).ok)
        self.assertEqual(codes(plan(restock_15(), sourcing=[penny], balance=5300)), ["below_spendable_floor"])

    def test_both_cash_refusals_give_the_same_recipe(self):
        """Sol, round 2: insufficient_balance gets the cash-short recipe too, not just below_spendable_floor."""
        short = plan(restock_15(), balance=1199)
        self.assertEqual(codes(short), ["insufficient_balance"])
        floor = plan(restock_15(), balance=1200)
        self.assertEqual(codes(floor), ["below_spendable_floor"])
        self.assertIn("cut at least $0.01", short.refusals[0].message)
        for p in (short, floor):
            message = p.refusals[0].message
            self.assertIn("most margin per class day first", message)
            self.assertIn("give a slot a smaller explicit fill_to, or keep it if nothing fits", message)
            self.assertIn("slot 15 $12.00", message)
            self.assertIn("then preview again", message)

    def test_a_cash_short_first_fill_never_offers_keep(self):
        """On the first fill every slot has no receipts and needs a line, so the recipe is cheaper products or packs,
        or a smaller fill_to, never keep."""
        unknown = {"15": SlotState("15", None, None, 0, None, contents_known=False)}
        p = plan(restock_15(), slots=unknown, balance=1199)
        self.assertEqual(codes(p), ["insufficient_balance"])
        message = p.refusals[0].message
        self.assertIn("slot 15 has no receipts yet (a first fill): give it a cheaper product or pack, or a smaller "
                      "fill_to, but never keep it or leave it out", message)

    def test_the_floor_is_a_setting(self):
        self.assertTrue(plan(restock_15(), balance=1200, config=replace(CONFIG, spendable_floor_cents=0)).ok)

    def test_the_floor_is_in_the_plan_hash(self):
        """A floor changed between preview and submit changes the plan, so submit's hash check catches it."""
        self.assertNotEqual(plan(restock_15()).plan_hash,
                            plan(restock_15(), config=replace(CONFIG, spendable_floor_cents=6000)).plan_hash)


class PricingGate(unittest.TestCase):
    def test_floor_shows_its_arithmetic(self):
        # Stock on hand at 50c and the BJs primary at 50c a unit; the same-drink Amazon alternate is never bought.
        f = floor_of(plan(restock_15()), "15")
        self.assertEqual(f.floor_cents, 55)
        self.assertEqual([(part.unit_cost, part.floor_cents) for part in f.parts],
                         [(Fraction(50), 55), (Fraction(50), 55)])
        # A substitute the worker might buy is a cost the slot carries: Sprite at 62.5c a unit, floor 70c.
        sub = Sourcing(PICKLE, PurchaseOption("BJs", 12, "6.00"), PurchaseOption("Walmart", 12, "7.50", sku=SPRITE))
        f = floor_of(plan(pickle_17(), sourcing=[sub], slots=EMPTY_17), "17")
        self.assertEqual([(part.unit_cost, part.floor_cents) for part in f.parts],
                         [(Fraction(50), 55), (Fraction(125, 2), 70)])

    def test_closet_cost_counts_toward_the_floor(self):
        p = plan(restock_15(price="1.00"), closet=[ClosetStock(MTDEW, 9, 95)])   # 95c -> $1.05
        self.assertEqual(codes(p), ["below_floor"])
        self.assertEqual(floor_of(p, "15").floor_cents, 105)

    def test_unchanged_price_is_rechecked_when_units_are_bought(self):
        # 60c clears the 55c floor of the stock on hand, but not the 70c
        # floor of the Amazon 12-pack the worker will buy.
        slots = {"15": SlotState("15", MTDEW, 60, 4, 50)}
        amazon = Sourcing(MTDEW, PurchaseOption("Amazon", 12, "7.50", url=MTDEW_URL))
        p = plan(restock_15(price="0.60"), slots=slots, sourcing=[amazon])
        self.assertEqual(codes(p), ["below_floor"])
        self.assertIn("$0.70", p.refusals[0].message)
        self.assertEqual(p.refusals[0].slot, "15")

    def test_costlier_stock_on_hand_lifts_the_floor(self):
        slots = {"15": SlotState("15", MTDEW, 250, 4, 90)}     # 90c x 1.08 -> $1.00
        p = plan(restock_15(price="0.95"), slots=slots)
        self.assertEqual(codes(p), ["below_floor"])
        self.assertEqual(floor_of(p, "15").floor_cents, 100)

    def test_unknown_on_hand_cost_is_a_warning(self):
        slots = {"15": SlotState("15", MTDEW, 250, 4, None)}
        p = plan(restock_15(), slots=slots)
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual([part.source for part in floor_of(p, "15").parts][0], "primary BJs 24-pack, max $12.00")
        self.assertTrue(any("unknown" in w for w in p.warnings))


    def test_unknown_closet_cost_still_loads_with_a_warning(self):
        # The stock counts can't always say what closet units cost; load them,
        # leave them out of the floor, and say so.
        p = plan(restock_15(), closet=[ClosetStock(MTDEW, 9, None)])
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(line(p, "15").source, BACK_STOCK)
        self.assertEqual([part.source for part in floor_of(p, "15").parts], ["on hand"])
        self.assertTrue(any("back stock is unknown" in w for w in p.warnings))


class Refusals(unittest.TestCase):
    """One test per refusal code."""

    def test_halted(self):
        p = plan(restock_15(), config=Config(slots=TEST_SLOTS, capacity_overrides=counted(10), timezone=EDT, halted=True))
        self.assertEqual(codes(p), ["halted"])
        self.assertEqual(p.lines, ())

    def test_past_cutoff_for_in_store(self):
        self.assertEqual(codes(plan(restock_15(), now=FRIDAY_MIDNIGHT)), ["past_cutoff"])

    def test_cutoff_minute_itself_is_not_past(self):
        self.assertTrue(plan(restock_15(), now=THURSDAY_LAST_MINUTE).ok)

    def test_cutoff_resets_after_the_friday_visit(self):
        self.assertTrue(plan(restock_15(), now=SATURDAY).ok)

    def test_cutoff_is_in_eastern_time(self):
        # 03:30 UTC Friday is 23:30 Thursday in Eastern Daylight Time.
        now = datetime(2026, 10, 23, 3, 30, tzinfo=timezone.utc)
        self.assertTrue(plan(restock_15(), now=now).ok)

    def test_past_amazon_cutoff_is_only_a_warning(self):
        p = plan(pickle_17(), now=THURSDAY_NOON)
        self.assertTrue(p.ok, p.refusals)
        self.assertTrue(any("Amazon cutoff" in w for w in p.warnings))
        self.assertTrue(plan(pickle_17(), now=WEDNESDAY_LATE).ok)

    def test_a_substitute_past_its_stores_cutoff_is_dropped_not_refused(self):
        given = Sourcing(PICKLE, TABLE[2].primary, PurchaseOption("BJs", 12, "29.99", sku=SPRITE))
        p = plan(pickle_17(), now=FRIDAY_MIDNIGHT, sourcing=[given], slots=EMPTY_17)
        self.assertEqual(codes(p), [])
        self.assertIsNone(line(p, "17").purchase.alternate)
        self.assertTrue(any(w.startswith("alternate_dropped: slot 17") and "BJs cutoff" in w for w in p.warnings))

    def test_off_cycle_ignores_the_friday_cutoffs(self):
        # Ordered on a Friday for a visit on another day: no refusal, no Amazon warning.
        p = plan(restock_15(), pickle_17(), now=FRIDAY_MIDNIGHT, off_cycle=True)
        self.assertTrue(p.ok, p.refusals)
        self.assertFalse(any("cutoff" in w for w in p.warnings))
        self.assertEqual(p.cost.visit_fee_cents, 2500)

    def test_request_pending(self):
        p = plan(restock_15(), pending=[PendingRequest("pr-41")])
        self.assertEqual(codes(p), ["request_pending"])
        self.assertIn("pr-41", p.refusals[0].message)

    def test_slot_list(self):
        targets = [DesiredSlot(s, keep=True) for s in TEST_SLOTS if s != "58"]
        targets += [DesiredSlot("15", keep=True), DesiredSlot("15", keep=True), DesiredSlot("11", keep=True)]
        p = plan_restock(current(), DesiredState(tuple(targets)), CONFIG, TUESDAY)
        self.assertEqual(codes(p), ["slot_list"] * 3)
        self.assertEqual(sorted(r.slot for r in p.refusals), ["11", "15", "58"])

    def test_product_unknown_or_inactive(self):
        p = plan(DesiredSlot("16", product="NOPE", sale_price="2.00"),
                 DesiredSlot("17", product="OLD-SODA", sale_price="2.00"))
        self.assertEqual(codes(p), ["product_unknown", "product_unknown"])

    def test_no_sourcing(self):
        p = plan(DesiredSlot("17", product=SPRITE, sale_price="2.00"))
        self.assertEqual(codes(p), ["no_sourcing"])

    def test_given_sourcing_fills_the_gap(self):
        p = plan(DesiredSlot("17", product=SPRITE, sale_price="2.00"), sourcing=[SPRITE_SOURCING])
        self.assertTrue(p.ok, p.refusals)

    def test_insufficient_stock(self):
        p = plan(DesiredSlot("17", product=SPRITE, sale_price="2.00"),
                 closet=[ClosetStock(SPRITE, 3, 40)])
        self.assertEqual(codes(p), ["insufficient_stock"])

    def test_bad_sourcing(self):
        bad = [
            Sourcing("A", PurchaseOption("Target", 12, "6.00")),
            Sourcing("B", PurchaseOption("BJS", 12, "6.00")),           # old spelling
            Sourcing("C", PurchaseOption("Amazon", 12, "7.50")),
            Sourcing("D", PurchaseOption("Amazon", 12, "7.50", url="https://example.com/x")),
            Sourcing("E", PurchaseOption("Walmart", 0, "6.00")),
            Sourcing("F", PurchaseOption("Walmart", 61, "6.00")),
            Sourcing("G", PurchaseOption("Walmart", 24, 34.99)),
            Sourcing("H", PurchaseOption("Walmart", 24, "0.00")),
            Sourcing("I", PurchaseOption("Walmart", 24, "200.05")),
            Sourcing("J", PurchaseOption("Walmart", 24, "6.00", pack_description="x" * 101)),
        ]
        p = plan(restock_15(), sourcing=bad)
        self.assertEqual(codes(p), ["bad_sourcing"] * len(bad))

    def test_sourcing_given_twice(self):
        p = plan(restock_15(), sourcing=[SPRITE_SOURCING, SPRITE_SOURCING])
        self.assertEqual(codes(p), ["bad_sourcing"])

    def test_bad_sourcing_is_not_also_no_sourcing(self):
        bad = Sourcing(SPRITE, PurchaseOption("Target", 12, "6.00"))
        p = plan(DesiredSlot("17", product=SPRITE, sale_price="2.00"), sourcing=[bad])
        self.assertEqual(codes(p), ["bad_sourcing"])

    def test_bad_table_row_counts_only_when_used(self):
        table = TABLE + (Sourcing(SPRITE, PurchaseOption("Amazon", 12, "6.00")),)
        self.assertTrue(plan(restock_15(), table=table).ok)
        p = plan(DesiredSlot("17", product=SPRITE, sale_price="2.00"), table=table)
        self.assertEqual(codes(p), ["bad_sourcing"])

    def test_over_capacity(self):
        self.assertEqual(codes(plan(restock_15(fill_to=11))), ["over_capacity"])

    def test_capacity_comes_from_the_loading_chart(self):
        # A 20 oz bottle is 7 a column on the chart; nobody has counted Mountain Dew.
        catalog = (CatalogProduct(MTDEW, size="20 oz bottle"),) + CATALOG[1:]
        state = replace(current(), catalog=catalog)
        config = Config(slots=TEST_SLOTS, capacity_overrides={}, timezone=EDT)
        ln = line(plan_restock(state, desired(DesiredSlot("15", product=MTDEW, sale_price="2.50")),
                               config, TUESDAY), "15")
        self.assertEqual((ln.fill_to, ln.units_to_load), (7, 3))
        p = plan_restock(state, desired(restock_15(fill_to=8)), config, TUESDAY)
        self.assertEqual(codes(p), ["over_capacity"])
        self.assertIn("0-7", p.refusals[0].message)

    def test_a_count_wins_over_the_chart(self):
        catalog = (CatalogProduct(MTDEW, size="20 oz bottle"),) + CATALOG[1:]
        state = replace(current(), catalog=catalog)
        config = Config(slots=TEST_SLOTS, capacity_overrides={MTDEW: 8}, timezone=EDT)
        ln = line(plan_restock(state, desired(DesiredSlot("15", product=MTDEW, sale_price="2.50")),
                               config, TUESDAY), "15")
        self.assertEqual(ln.fill_to, 8)

    def test_a_package_off_the_chart_needs_a_count(self):
        catalog = (CatalogProduct(MTDEW, size="16.9 oz bottle"),) + CATALOG[1:]
        state = replace(current(), catalog=catalog)
        p = plan_restock(state, desired(restock_15(fill_to=6)), Config(slots=TEST_SLOTS, timezone=EDT), TUESDAY)
        self.assertEqual(codes(p), ["unknown_capacity"])
        self.assertIn("capacity_overrides", p.refusals[0].message)

    def test_a_count_far_above_the_chart_is_warned_about(self):
        catalog = (CatalogProduct(MTDEW, size="20 oz bottle"),) + CATALOG[1:]
        state = replace(current(), catalog=catalog)
        # 18 typed for a 7-a-column bottle: still used, but named.
        p = plan_restock(state, desired(restock_15(fill_to=7)),
                         Config(slots=TEST_SLOTS, capacity_overrides={MTDEW: 18}, timezone=EDT), TUESDAY)
        self.assertTrue(any(MTDEW in w and "18" in w and "says 7" in w for w in p.warnings), p.warnings)
        # 10 is within 1.5 times 7, so a real count a little over the chart isn't flagged.
        p = plan_restock(state, desired(restock_15(fill_to=7)),
                         Config(slots=TEST_SLOTS, capacity_overrides={MTDEW: 10}, timezone=EDT), TUESDAY)
        self.assertFalse(any("loading chart says" in w for w in p.warnings), p.warnings)

    def test_unknown_capacity_says_when_the_catalog_gave_no_size(self):
        p = plan_restock(current(), desired(restock_15(fill_to=6)), Config(slots=TEST_SLOTS, timezone=EDT), TUESDAY)
        self.assertEqual(codes(p), ["unknown_capacity"])
        self.assertIn("catalog gives no size", p.refusals[0].message)
        catalog = (CatalogProduct(MTDEW, size="16.9 oz bottle"),) + CATALOG[1:]
        p = plan_restock(replace(current(), catalog=catalog), desired(restock_15(fill_to=6)),
                         Config(slots=TEST_SLOTS, timezone=EDT), TUESDAY)
        self.assertIn("'16.9 oz bottle', isn't on the loading chart", p.refusals[0].message)

    def test_over_capacity_names_where_the_limit_came_from_and_the_fix(self):
        catalog = (CatalogProduct(MTDEW, size="20 oz bottle"),) + CATALOG[1:]
        state = replace(current(), catalog=catalog)
        p = plan_restock(state, desired(restock_15(fill_to=8)), Config(slots=TEST_SLOTS, timezone=EDT), TUESDAY)
        self.assertIn("the loading chart's figure", p.refusals[0].message)
        self.assertIn("capacity_overrides", p.refusals[0].message)
        p = plan_restock(state, desired(restock_15(fill_to=9)),
                         Config(slots=TEST_SLOTS, capacity_overrides={MTDEW: 8}, timezone=EDT), TUESDAY)
        self.assertIn("the count in capacity_overrides", p.refusals[0].message)

    def test_a_count_for_a_sku_not_in_the_catalog_is_named(self):
        config = Config(slots=TEST_SLOTS, capacity_overrides={MTDEW.lower(): 8}, timezone=EDT)
        p = plan_restock(current(), desired(restock_15()), config, TUESDAY)
        self.assertTrue(any(MTDEW.lower() in w and "ignored" in w for w in p.warnings), p.warnings)

    def test_a_package_off_the_chart_needs_no_count_when_nothing_is_loaded(self):
        # Slot 15 holds 4 Mountain Dew; nobody has counted how many fit.
        catalog = (CatalogProduct(MTDEW, size="16.9 oz bottle"),) + CATALOG[1:]
        state = replace(current(), catalog=catalog)
        config = Config(slots=TEST_SLOTS, timezone=EDT)
        p = plan_restock(state, desired(restock_15(fill_to=4)), config, TUESDAY)
        self.assertEqual(codes(p), ["nothing_to_load"])
        # A new price alone is refused for what it is, not for the missing count.
        p = plan_restock(state, desired(restock_15(price="2.75", fill_to=4)), config, TUESDAY)
        self.assertEqual(codes(p), ["price_only_unsupported"])
        for fill_to in (None, 5):
            p = plan_restock(state, desired(restock_15(price="2.75", fill_to=fill_to)), config, TUESDAY)
            self.assertEqual(codes(p), ["unknown_capacity"])

    def test_price_off_step(self):
        self.assertEqual(codes(plan(restock_15(price="2.53"))), ["price_off_step"])

    def test_missing_or_unparseable_price(self):
        p = plan(DesiredSlot("15", product=MTDEW), DesiredSlot("16", product=MTDEW, sale_price="abc"))
        self.assertEqual(codes(p), ["price_off_step", "price_off_step"])

    def test_below_floor(self):
        self.assertEqual(codes(plan(restock_15(price="0.50"))), ["below_floor"])

    def test_zero_price_is_below_floor_even_with_no_known_cost(self):
        self.assertEqual(codes(plan(restock_15(price="0.00"))), ["below_floor"])

    def test_above_ceiling(self):
        self.assertEqual(codes(plan(restock_15(price="6.55"))), ["above_ceiling"])

    def test_the_ceiling_itself_is_allowed(self):
        # $6.50, the team's ceiling since 12 Nov.
        self.assertEqual(codes(plan(restock_15(price="6.50"))), [])

    def test_insufficient_balance(self):
        self.assertEqual(codes(plan(restock_15(), balance=1199)), ["insufficient_balance"])
        self.assertEqual(codes(plan(restock_15(), balance=1200)), ["below_spendable_floor"])
        self.assertTrue(plan(restock_15(), balance=1200 + SPENDABLE_FLOOR_CENTS).ok)

    def test_empty_slot(self):
        self.assertEqual(codes(plan(DesiredSlot("15", product=None, sale_price="2.50"))), ["empty_slot"])

    def test_midweek_no_op(self):
        self.assertEqual(codes(plan(off_cycle=True)), ["midweek_no_op"])

    def test_every_refusal_at_once(self):
        p = plan(
            DesiredSlot("15", product=None, sale_price="2.50"),
            DesiredSlot("16", product="NOPE", sale_price="2.00"),
            DesiredSlot("17", product=PICKLE, sale_price="3.03", fill_to=6),
            DesiredSlot("18", product=MTDEW, sale_price="2.50", fill_to=12),
            DesiredSlot("25", product=SPRITE, sale_price="2.00"),
            DesiredSlot("26", product=PICKLE, sale_price="3.00", fill_to=6),
            DesiredSlot("27", product=COKE, sale_price="2.10", fill_to=10),
            pending=[PendingRequest("pr-41")])
        self.assertEqual(sorted(codes(p)), sorted([
            "empty_slot", "product_unknown", "over_capacity", "no_sourcing",
            "request_pending", "price_off_step", "price_only_unsupported"]))
        self.assertIsNone(p.plan_hash)
        # Lines, costs and floors still come back for the preview.
        self.assertEqual(line(p, "26").purchase.primary.packs, 1)
        self.assertEqual(floor_of(p, "26").floor_cents, 270)

    def test_max_below_the_expected_price(self):
        # The table expects $10.00 for this pack, so a $9.00 max can't be filled.
        given = Sourcing(MTDEW, PurchaseOption("BJs", 24, "9.00"))
        self.assertEqual(codes(plan(restock_15(), sourcing=[given])), ["bad_sourcing"])

    def test_own_expected_price_overrides_the_table(self):
        # The agent knows this pack is on sale, so a $9.00 max is fine.
        given = Sourcing(MTDEW, PurchaseOption("BJs", 24, "9.00", expected_price_per_pack="8.50"))
        self.assertTrue(plan(restock_15(), sourcing=[given]).ok)

    def test_switch_that_loads_nothing_is_an_empty_slot(self):
        p = plan(DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=0), restock_15())
        self.assertEqual(codes(p), ["empty_slot"])

    def test_malformed_url_is_bad_sourcing(self):
        given = Sourcing(SPRITE, PurchaseOption("Amazon", 12, "6.00", url="http://[bad"))
        p = plan(DesiredSlot("17", product=SPRITE, sale_price="2.00"), sourcing=[given])
        self.assertEqual(codes(p), ["bad_sourcing"])

    def test_only_amazon_hosts_count(self):
        for url in ("https://notamazon.com/dp/x", "https://amazon.evil.example/dp/x"):
            given = Sourcing(SPRITE, PurchaseOption("Amazon", 12, "6.00", url=url))
            p = plan(DesiredSlot("17", product=SPRITE, sale_price="2.00"), sourcing=[given])
            self.assertEqual(codes(p), ["bad_sourcing"], url)

    def test_amazon_short_links_count(self):
        # The share button gives amzn.to and a.co links; the worker opens them like any other.
        for url in ("https://amzn.to/3abc", "https://a.co/d/xyz", "https://www.amazon.com/dp/x",
                    "https://smile.amazon.com/dp/x"):
            given = Sourcing(SPRITE, PurchaseOption("Amazon", 12, "6.00", url=url))
            self.assertTrue(plan(restock_15(), sourcing=[given]).ok, url)
        for url in ("https://amzn.to.evil.example/x", "https://a.co.uk/x", "https://notamzn.to/x"):
            given = Sourcing(SPRITE, PurchaseOption("Amazon", 12, "6.00", url=url))
            self.assertEqual(codes(plan(restock_15(), sourcing=[given])), ["bad_sourcing"], url)

    def test_refused_plan_has_no_request_body(self):
        with self.assertRaises(ValueError):
            plan(restock_15(price="2.53")).request()

    def test_unstocked_slot_gets_no_line(self):
        # Nothing in the closet and no sourcing: refused, and not shown as a back-stock load.
        p = plan(DesiredSlot("17", product=SPRITE, sale_price="2.00"), restock_15())
        self.assertEqual(codes(p), ["no_sourcing"])
        self.assertEqual([ln.slot for ln in p.lines], ["15"])
        self.assertEqual([c.slot for c in p.cost.lines], ["15"])

    def test_fill_below_on_hand_warns_when_another_slot_loads(self):
        p = plan(restock_15(fill_to=1), pickle_17())
        self.assertTrue(p.ok, p.refusals)
        self.assertTrue(any("fill_to 1" in w for w in p.warnings))


class Request(unittest.TestCase):
    """The body for POST /api/v1/purchase-requests, per the 29 Oct schema."""

    def test_purchase_line(self):
        self.assertEqual(plan(restock_15()).request(), {"off_cycle": False, "lines": [{
            "slot": "15", "source": "purchase",
            "primary": {"sku": MTDEW, "store": "BJs", "packs": 1, "units_per_pack": 24,
                        "max_price_per_pack": "12.00", "sale_price": "2.50",
                        "change_product": False},
        }]})

    def test_a_same_drink_alternate_is_never_in_the_body(self):
        """#270: the bridge refuses it (`alternate_same_as_primary`), even at another store."""
        p = plan(restock_15())
        self.assertNotIn("alternate", p.request()["lines"][0])
        self.assertTrue(any(w.startswith(ALTERNATE_SAME_SKU_DROPPED) for w in p.warnings))

    def test_back_stock_line(self):
        p = plan(pickle_17(), closet=[ClosetStock(PICKLE, 6, 250)], off_cycle=True)
        self.assertEqual(p.request(), {"off_cycle": True, "lines": [{
            "slot": "17", "source": "back_stock",
            "load": {"sku": PICKLE, "units": 6, "sale_price": "3.00", "change_product": True},
        }]})

    def test_only_slots_that_load_get_a_line(self):
        p = plan(restock_15(), pickle_17())
        self.assertEqual([ln["slot"] for ln in p.request()["lines"]], ["15", "17"])

    def test_pack_description_is_passed_on(self):
        given = Sourcing(MTDEW, PurchaseOption("BJs", 24, "12.00", pack_description="24-pack, 20 oz bottles"))
        body = plan(restock_15(), sourcing=[given]).request()
        self.assertEqual(body["lines"][0]["primary"]["pack_description"], "24-pack, 20 oz bottles")


class PlanHash(unittest.TestCase):
    def test_same_plan_same_hash_whenever_computed(self):
        a = plan(restock_15(), now=TUESDAY)
        b = plan(restock_15(), now=WEDNESDAY_LATE)
        self.assertIsNotNone(a.plan_hash)
        self.assertEqual(a.plan_hash, b.plan_hash)

    def test_different_plan_different_hash(self):
        self.assertNotEqual(plan(restock_15()).plan_hash, plan(restock_15(price="2.55")).plan_hash)
        self.assertNotEqual(plan(restock_15()).plan_hash, plan(restock_15(), off_cycle=True).plan_hash)

    def test_the_same_plan_next_week_is_a_new_hash(self):
        # The week turns over on Saturday, so a restock asked for again after
        # the Friday visit is a new request, not a duplicate of this week's.
        this_week = plan(restock_15(), now=TUESDAY).plan_hash
        self.assertNotEqual(this_week, plan(restock_15(), now=SATURDAY).plan_hash)
        self.assertEqual(this_week, plan(restock_15(), now=THURSDAY_LAST_MINUTE).plan_hash)


class Directive(unittest.TestCase):
    def test_worker_table_and_shopping_list(self):
        d = plan(restock_15(), pickle_17(), closet=[ClosetStock(PICKLE, 6, 250)]).directive
        self.assertIn("Visit: scheduled", d)
        self.assertIn("back stock", d)
        self.assertIn("10 COKE-20OZ to closet", d)
        shopping = d.split("Shopping list", 1)[1]
        self.assertIn("BJs\n  MTDEW-20OZ: 1 x 24-pack, max $12.00 a pack, for slot 15 (18 to closet)",
                      shopping)
        self.assertNotIn("only if", shopping)            # the same-drink Amazon alternate is never sent
        self.assertNotIn(MTDEW_URL, shopping)


def _row(directive: str, slot: str) -> list[str]:
    """One slot's row of the directive table, split into its cells as the simulator reads them."""
    import re
    return next(re.split(r"\s{2,}", ln.strip()) for ln in directive.splitlines()
                if ln.startswith(slot + " ") and "Visit" not in ln)


def _named(**names) -> tuple[CatalogProduct, ...]:
    return tuple(replace(c, name=names.get(c.product)) for c in CATALOG)


class DirectiveNames(unittest.TestCase):
    """#88: the worker reads the catalog's name, with the SKU beside it, and knows what to pull."""

    def test_catalog_name_with_the_sku_beside_it(self):
        state = replace(current(), catalog=_named(**{MTDEW: "Mountain Dew 20oz", COKE: "Coca-Cola 20oz"}))
        p = plan_restock(state, desired(restock_15(), pickle_17()), CONFIG, TUESDAY)
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(_row(p.directive, "15")[2], "Mountain Dew 20oz (MTDEW-20OZ)")
        self.assertIn("  Mountain Dew 20oz (MTDEW-20OZ): 1 x 24-pack", p.directive.split("Shopping list")[1])
        # The product pulled is named too; one with no name in the catalog keeps its SKU alone.
        self.assertEqual(_row(p.directive, "17")[2], PICKLE)
        self.assertEqual(_row(p.directive, "17")[-1], "10 Coca-Cola 20oz (COKE-20OZ) to closet")
        # A kept slot is named as well.
        self.assertEqual(_row(p.directive, "16")[2], "Coca-Cola 20oz (COKE-20OZ)")

    def test_sku_alone_when_the_catalog_has_no_name(self):
        for catalog in (CATALOG, _named(**{MTDEW: "  \n "}), _named(**{MTDEW: MTDEW})):
            p = plan_restock(replace(current(), catalog=catalog), desired(restock_15()), CONFIG, TUESDAY)
            self.assertEqual(_row(p.directive, "15")[2], MTDEW)
            self.assertIn(f"  {MTDEW}: 1 x 24-pack", p.directive)

    def test_a_long_or_spaced_name_stays_one_compact_cell(self):
        state = replace(current(), catalog=_named(**{MTDEW: "Mountain   Dew\tCode Red Limited Edition Extra Long Name 20oz"}))
        p = plan_restock(state, desired(restock_15()), CONFIG, TUESDAY)
        cell = _row(p.directive, "15")[2]
        self.assertTrue(cell.startswith("Mountain Dew Code Red") and cell.endswith(f"... ({MTDEW})"), cell)
        self.assertLessEqual(len(cell), MAX_NAME + len(MTDEW) + 3)
        # The simulator's worker still reads the load from the table.
        from vending.simulate.bridge import directive_loads
        self.assertEqual(directive_loads(p.directive, TEST_SLOTS)["15"], 6)

    def test_an_unknown_slot_being_swapped_is_emptied_to_the_closet(self):
        unknown = SlotState("17", None, None, 0, None, contents_known=False)
        p = plan(pickle_17(), slots={"17": unknown})
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(_row(p.directive, "17")[-1], PULL_UNKNOWN)
        # Stock no receipt names is unknown too.
        p = plan(pickle_17(), slots={"17": SlotState("17", None, None, 3, None)})
        self.assertEqual(_row(p.directive, "17")[-1], PULL_UNKNOWN)

    def test_a_known_empty_slot_or_a_restock_pulls_nothing(self):
        p = plan(restock_15(), pickle_17(), slots={"17": SlotState("17", COKE, 200, 0, 125)})
        self.assertEqual(_row(p.directive, "17")[-1], "-")
        self.assertEqual(_row(p.directive, "15")[-1], "-")


class Inputs(unittest.TestCase):
    def test_naive_now_is_an_error(self):
        with self.assertRaises(ValueError):
            plan(now=datetime(2026, 10, 20, 12, 0))

    def test_off_cycle_must_be_a_bool(self):
        with self.assertRaises(ValueError):
            DesiredState((), off_cycle="yes")

    def test_ceiling_cannot_pass_the_api_limit(self):
        with self.assertRaises(ValueError):
            Config(slots=TEST_SLOTS, price_ceiling_cents=1005)

    def test_config_has_no_default_slots(self):
        # Our slots are the inventory server's assignment (vending.slots.our_slots); the planner holds no list.
        with self.assertRaises(TypeError):
            Config(timezone=EDT)




def wild(*changes, slot="17", off_cycle=False, sourcing=(), now=TUESDAY, config=CONFIG, verdict=None, silent=(),
         **state):
    """A plan with `slot` set as the wildcard in config (None: no wildcard set), its trial's `verdict` and the
    `silent` slots as `vending.planning.gather` would find them."""
    now_state = replace(current(**state), wildcard_verdict=verdict, silent=frozenset(silent))
    return plan_restock(now_state, desired(*changes, off_cycle=off_cycle, sourcing=sourcing),
                        replace(config, wildcard_slot=slot), now)


def where(p):
    return [(r.code, r.slot) for r in p.refusals]


class TestWildcard(unittest.TestCase):
    """One fixed slot, set once in config, may sell up to the wildcard ceiling (Kevin, #100; #110 item 1)."""

    def test_the_wildcard_slot_may_go_above_the_ceiling_up_to_the_wildcard_ceiling(self):
        self.assertTrue(wild(pickle_17(price="7.50")).ok, codes(wild(pickle_17(price="7.50"))))
        self.assertTrue(wild(pickle_17(price="8.00")).ok)
        self.assertEqual(codes(wild(pickle_17(price="8.05"))), ["above_ceiling"])

    def test_every_other_slot_keeps_the_ceiling(self):
        self.assertEqual(codes(wild(restock_15(price="6.55"))), ["above_ceiling"])
        self.assertEqual(codes(wild(pickle_17(price="7.50"), restock_15(price="6.55"))), ["above_ceiling"])

    def test_with_no_wildcard_set_no_slot_goes_above_the_ceiling(self):
        self.assertEqual(codes(wild(pickle_17(price="7.50"), slot=None)), ["above_ceiling"])
        self.assertEqual(codes(plan(pickle_17(price="7.50"))), ["above_ceiling"])

    def test_the_wildcard_must_be_one_of_ours(self):
        with self.assertRaises(ValueError):
            Config(slots=TEST_SLOTS, wildcard_slot="99")
        with self.assertRaises(ValueError):
            Config(slots=("15", "16"), wildcard_slot="17")

    def test_the_wildcard_ceiling_is_between_the_ceiling_and_the_api_limit(self):
        with self.assertRaises(ValueError):
            Config(slots=TEST_SLOTS, wildcard_ceiling_cents=1005)
        with self.assertRaises(ValueError):
            Config(slots=TEST_SLOTS, price_ceiling_cents=650, wildcard_ceiling_cents=600)

    def test_a_kept_regular_slot_stays_under_the_ceiling(self):
        # Kept, not changed: still refused above $6.50, with or without a wildcard, so only the wildcard is above it.
        over = {"18": SlotState("18", SPRITE, 750, 10, 50)}
        self.assertEqual(where(wild(pickle_17(price="7.50"), slots=over)), [("above_ceiling", "18")])
        self.assertEqual(where(wild(restock_15(), slot=None, slots=over)), [("above_ceiling", "18")])
        at_ceiling = {"18": SlotState("18", SPRITE, 650, 10, 50)}
        self.assertTrue(wild(pickle_17(price="7.50"), slots=at_ceiling).ok)

    def test_a_kept_slot_of_unknown_price_holding_units_is_refused(self):
        # No poll ever read its price (planning falls back to the last one that did), so nothing shows it is under
        # its ceiling: refused, regular or wildcard, with or without a wildcard set. Empty, it sells nothing.
        unread = {"18": SlotState("18", SPRITE, None, 10, 50)}
        self.assertEqual(where(wild(pickle_17(price="7.50"), slots=unread)), [("price_unknown", "18")])
        self.assertEqual(where(wild(restock_15(), slot=None, slots=unread)), [("price_unknown", "18")])
        self.assertEqual(where(wild(restock_15(), slot="18", slots=unread)), [("price_unknown", "18")])
        self.assertTrue(wild(restock_15(), slots={"18": SlotState("18", SPRITE, None, 0, 50)}).ok)

    def test_a_kept_slot_of_unknown_price_and_unknown_stock_is_refused(self):
        # No receipt describes 18, so planning counts it as empty, but it may hold a regular product selling at $7.50.
        # Only stock known to be empty skips the check.
        for unknown in (SlotState("18", None, None, 0, None, contents_known=False),
                        SlotState("18", None, None, 3, None)):
            p = wild(restock_15(), slots={"18": unknown})
            self.assertEqual(where(p), [("price_unknown", "18")])
            self.assertIn("no receipt says what it holds", p.refusals[0].message)
        # Its price read: the ceiling check runs as for any kept slot.
        read = {"18": SlotState("18", None, 750, 0, None, contents_known=False)}
        self.assertEqual(where(wild(restock_15(), slots=read)), [("above_ceiling", "18")])
        # A line for it that is itself refused says what to fix; it isn't refused again as kept.
        too_full = DesiredSlot("18", product=SPRITE, sale_price="2.50", fill_to=99)
        p = wild(restock_15(), too_full, slots={"18": SlotState("18", None, None, 0, None, contents_known=False)},
                 sourcing=(SPRITE_SOURCING,))
        self.assertEqual(where(p), [("over_capacity", "18")])
        # Switching it in the plan settles both.
        sprite_18 = DesiredSlot("18", product=SPRITE, sale_price="2.50", fill_to=10)
        p = wild(restock_15(), sprite_18, slots={"18": SlotState("18", None, None, 0, None, contents_known=False)},
                 sourcing=(SPRITE_SOURCING,))
        self.assertTrue(p.ok, [r.message for r in p.refusals])

    def test_a_kept_wildcard_stays_under_the_wildcard_ceiling(self):
        # A lowered setting, or a price set before it: keeping it there is refused too.
        over = {"18": SlotState("18", SPRITE, 900, 10, 50)}
        self.assertEqual(where(wild(restock_15(), slot="18", slots=over)), [("wildcard", "18")])
        self.assertTrue(wild(restock_15(), slot="18", slots={"18": SlotState("18", SPRITE, 750, 10, 50)}).ok)

    def test_a_price_change_above_the_ceiling_midweek_is_a_price_change(self):
        # The role never moves, so going above $6.50 midweek is just the wildcard's price changing.
        held = {"17": SlotState("17", PICKLE, 600, 2, 250)}
        self.assertTrue(wild(pickle_17(price="7.50"), off_cycle=True, slots=held).ok)

    def test_its_own_purchase_costs_at_most_the_cap(self):
        dear = Sourcing(PICKLE, PurchaseOption("Amazon", 24, "85.00", url=PICKLE_URL))   # floor $3.85
        p = wild(pickle_17(price="8.00"), sourcing=(dear,))
        self.assertEqual(where(p), [("wildcard", "17")])
        self.assertIn("$85.00", p.refusals[0].message)
        # At a regular price too: the capital plan gives the wildcard one $82.00 line.
        self.assertEqual(where(wild(pickle_17(price="6.00"), sourcing=(dear,))), [("wildcard", "17")])
        # Extras to the closet count: 60 more units is six 12-packs at $29.99.
        extras = replace(TABLE[2], extra_units_to_closet=60)
        self.assertEqual(codes(wild(pickle_17(price="7.50"), sourcing=(extras,))), ["wildcard"])
        # A dear substitute is dropped instead: a backup is never worth refusing the order for.
        alt = Sourcing(PICKLE, PurchaseOption("Amazon", 12, "29.99", url=PICKLE_URL),
                       PurchaseOption("Walmart", 24, "90.00", sku=SPRITE))
        p = wild(pickle_17(price="7.50"), sourcing=(alt,), slots=EMPTY_17)
        self.assertEqual(codes(p), [])
        self.assertTrue(any(w.startswith("alternate_dropped: slot 17") and "wildcard" in w for w in p.warnings))
        # The same $85.00 purchase in a regular slot has no cap (only the ceiling).
        self.assertTrue(wild(pickle_17(price="6.50"), slot="18", sourcing=(dear,)).ok)

    def test_no_other_slot_switches_to_the_product_on_trial_outside_a_promotion(self):
        on_trial = {"17": SlotState("17", PICKLE, 750, 2, 250)}
        into_16 = DesiredSlot("16", product=PICKLE, sale_price="6.50", fill_to=1)
        p = wild(into_16, slots=on_trial)
        self.assertEqual(where(p), [("wildcard", "16")])
        self.assertIn("verdict is unknown, not pass", p.refusals[0].message)

    # A promotion: 17's PICKLE trial passed and 16 (COKE) is silent. 16 switches to PICKLE at a regular price,
    # and 17 switches to SPRITE, its next test, in the same Friday plan.
    PROMOTE_16 = DesiredSlot("16", product=PICKLE, sale_price="6.00", fill_to=6)
    NEXT_17 = DesiredSlot("17", product=SPRITE, sale_price="3.00", fill_to=10)
    TRIAL_17 = {"17": SlotState("17", PICKLE, 450, 3, 250)}

    def promote(self, *changes, verdict="pass", silent=("16",), off_cycle=False):
        return wild(*changes, slots=self.TRIAL_17, verdict=verdict, silent=silent, off_cycle=off_cycle,
                    sourcing=(SPRITE_SOURCING,))

    def test_a_passing_trial_is_promoted_into_a_silent_slot(self):
        p = self.promote(self.PROMOTE_16, self.NEXT_17)
        self.assertTrue(p.ok, [r.message for r in p.refusals])
        self.assertEqual(line(p, "16").product, PICKLE)
        self.assertTrue(line(p, "16").change_product)
        self.assertEqual(line(p, "17").product, SPRITE)

    def test_a_promotion_needs_a_pass(self):
        for verdict in ("extend", "too early", "unknown", "promoted", None):
            p = self.promote(self.PROMOTE_16, self.NEXT_17, verdict=verdict)
            self.assertEqual(where(p), [("wildcard", "16")], verdict)
            self.assertIn("not pass", p.refusals[0].message)

    def test_a_promotion_goes_only_into_a_silent_slot(self):
        p = self.promote(self.PROMOTE_16, self.NEXT_17, silent=("18",))
        self.assertEqual(where(p), [("wildcard", "16")])
        self.assertIn("isn't a silent slot", p.refusals[0].message)

    def test_the_wildcard_switches_to_its_next_test_in_the_same_plan(self):
        # Kept, or restocked with the same product, PICKLE would be on trial in two slots.
        for wildcard_line in ((), (DesiredSlot("17", product=PICKLE, sale_price="4.50", fill_to=6),)):
            p = self.promote(self.PROMOTE_16, *wildcard_line)
            self.assertIn(("wildcard", "16"), where(p))
            self.assertIn("must switch to the next product", " ".join(r.message for r in p.refusals))

    def test_a_promotion_happens_only_at_a_friday_visit(self):
        p = self.promote(self.PROMOTE_16, self.NEXT_17, off_cycle=True)
        self.assertEqual(where(p), [("wildcard", "16")])
        self.assertIn("only at a Friday visit", p.refusals[0].message)

    def test_one_promotion_at_a_time(self):
        into_18 = DesiredSlot("18", product=PICKLE, sale_price="6.00", fill_to=6)
        p = self.promote(self.PROMOTE_16, into_18, self.NEXT_17, silent=("16", "18"))
        self.assertIn("one slot at a time", " ".join(r.message for r in p.refusals))

    def test_the_promoted_slots_price_is_a_regular_price(self):
        # The agent picks it, at most the $6.50 ceiling; the trial's price isn't binding.
        self.assertTrue(self.promote(replace(self.PROMOTE_16, sale_price="3.50"), self.NEXT_17).ok)
        p = self.promote(replace(self.PROMOTE_16, sale_price="7.00"), self.NEXT_17)
        self.assertEqual(where(p), [("above_ceiling", "16")])

    def test_the_wildcard_cant_switch_to_a_product_another_slot_holds_now(self):
        # Even from the closet, and even while that slot switches away: its line may come back unavailable.
        state = {"17": SlotState("17", PICKLE, 750, 2, 250), "16": SlotState("16", SPRITE, 300, 2, 50)}
        sprite_17 = DesiredSlot("17", product=SPRITE, sale_price="7.50", fill_to=10)
        mtdew_16 = DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=10)
        p = wild(sprite_17, mtdew_16, slots=state, closet=(ClosetStock(SPRITE, 20, 50),))
        self.assertEqual(where(p), [("wildcard", "17")])
        self.assertTrue(wild(mtdew_16, slots=state).ok)     # the way out: move 16 first

    def test_the_wildcard_cant_switch_while_another_slots_contents_are_unknown(self):
        # 16 has no receipts (or stock we can't name): it may hold SPRITE.
        for unknown in (SlotState("16", None, 650, 0, None, contents_known=False), SlotState("16", None, 650, 1, None)):
            state = {"17": SlotState("17", PICKLE, 750, 1, 250), "16": unknown}
            sprite_17 = DesiredSlot("17", product=SPRITE, sale_price="7.50", fill_to=2)
            for closet in ((), (ClosetStock(SPRITE, 5, 50),)):
                p = wild(sprite_17, slots=state, closet=closet, sourcing=(SPRITE_SOURCING,))
                self.assertEqual(where(p), [("wildcard", "17")])
                self.assertIn("16", p.refusals[0].message)
            # Restocking what it holds is fine.
            self.assertTrue(wild(DesiredSlot("17", product=PICKLE, sale_price="7.50", fill_to=3), slots=state).ok)
            # So is naming 16's product in the same plan: the plan settles what it holds.
            p = wild(sprite_17, DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=10), slots=state,
                     sourcing=(SPRITE_SOURCING,))
            self.assertTrue(p.ok, [r.message for r in p.refusals])
            self.assertIn("slot 16 holds now", " ".join(p.warnings))

    # The day-one fill: no slot has receipts, and one request names all 20 slots' products. The wildcard is
    # 37, a slot the setter allows (shelf 3, not column 4 or 5); tests/test_wildcard_review.py previews it end to end.
    DAY_ONE = {s: SlotState(s, None, None, 0, None, contents_known=False) for s in TEST_SLOTS}

    def day_one(self, *kept: str):
        products = (MTDEW, COKE, SPRITE)
        fill = [DesiredSlot("37", product=PICKLE, sale_price="6.00", fill_to=6)]
        fill += [DesiredSlot(s, product=products[i % 3], sale_price="2.50", fill_to=10)
                 for i, s in enumerate(s for s in TEST_SLOTS if s != "37" and s not in kept)]
        return wild(*fill, slot="37", slots=self.DAY_ONE, sourcing=(SPRITE_SOURCING,), balance=200000)

    def test_the_day_one_fill_loads_the_wildcard_with_no_receipts_at_all(self):
        p = self.day_one()
        self.assertTrue(p.ok, [r.message for r in p.refusals])
        self.assertEqual(len(p.lines), 20)
        self.assertEqual(line(p, "37").product, PICKLE)
        # If a line comes back unavailable its old stock may stay: the plan says so, it can't refuse it.
        warning = next(w for w in p.warnings if "holds now" in w)
        self.assertIn("15, 16, 17, 18", warning)
        self.assertIn(PICKLE, warning)

    def test_the_day_one_fill_is_refused_if_it_keeps_a_slot_no_receipt_describes(self):
        # 46 keeps whatever is in it, which may be PICKLE, at a price no poll has read.
        p = self.day_one("46")
        self.assertEqual(where(p), [("price_unknown", "46"), ("wildcard", "37")])
        self.assertIn("keeps slot 46", p.refusals[1].message)
        self.assertIn("switch it in this plan", p.refusals[1].message)

    def test_no_other_slot_switches_to_the_wildcards_next_product(self):
        state = {"17": SlotState("17", PICKLE, 750, 2, 250)}
        sprite_17 = DesiredSlot("17", product=SPRITE, sale_price="3.00", fill_to=10)
        sprite_16 = DesiredSlot("16", product=SPRITE, sale_price="3.00", fill_to=10)
        p = wild(sprite_17, sprite_16, slots=state, sourcing=(SPRITE_SOURCING,))
        self.assertIn(("wildcard", "17"), where(p))
        self.assertTrue(wild(sprite_17, slots=state, sourcing=(SPRITE_SOURCING,)).ok)

    def test_the_wildcard_doesnt_load_more_of_a_product_another_slot_holds(self):
        # 16 took PICKLE (a promotion whose wildcard switch came back unavailable): the trial is over.
        state = {"17": SlotState("17", PICKLE, 600, 2, 250), "16": SlotState("16", PICKLE, 600, 5, 250)}
        p = wild(pickle_17(price="6.00"), slots=state)
        self.assertEqual(where(p), [("wildcard", "17")])
        self.assertIn("switch the wildcard", p.refusals[0].message)
        # Keeping it as it is loads nothing; switching it is the way out.
        self.assertTrue(wild(restock_15(), slots=state).ok)
        self.assertTrue(wild(DesiredSlot("17", product=SPRITE, sale_price="3.00", fill_to=10), slots=state,
                             sourcing=(SPRITE_SOURCING,)).ok)

    def test_a_regular_slot_of_unknown_price_or_contents_is_just_a_regular_slot(self):
        # Only the configured slot is the wildcard, so nothing about another slot makes it one: no cap on others'
        # purchases, and they may switch.
        # 15 holds nothing the receipts know of, so its unknown price sells nothing (test_a_kept_slot_of_unknown_price).
        state = {"15": SlotState("15", None, None, 0, None), "16": SlotState("16", SPRITE, None, 2, 50),
                 "18": SlotState("18", None, 750, 0, None, contents_known=False)}
        dear = Sourcing(MTDEW, PurchaseOption("BJs", 24, "85.00"))
        mtdew_16 = DesiredSlot("16", product=MTDEW, sale_price="6.00", fill_to=10)
        # 18 kept above $6.50 is refused for its price, not treated as a wildcard.
        self.assertEqual(where(wild(mtdew_16, slots=state, sourcing=(dear,))), [("above_ceiling", "18")])
        state["18"] = SlotState("18", None, 650, 0, None, contents_known=False)
        self.assertTrue(wild(mtdew_16, slots=state, sourcing=(dear,)).ok)


def varied(**overrides) -> dict[str, SlotState]:
    """Every slot holds its own drink (none of them on the catalog), so only the slots a test names can match."""
    base = {s: SlotState(s, f"DRINK-{s}", 200, 10, 125) for s in TEST_SLOTS}
    base.update(overrides)
    return base


def doubles(p) -> list[str]:
    return [w for w in p.warnings if "adds stock, not sales" in w]


class TestVariety(unittest.TestCase):
    """Kevin, 22 Nov (#230): a second slot of the same drink adds stock, not sales. Warned of, never refused."""

    def test_two_slots_switched_to_one_drink_are_warned_of_not_refused(self):
        mtdew_16 = DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=10)
        mtdew_18 = DesiredSlot("18", product=MTDEW, sale_price="2.50", fill_to=10)
        p = plan(mtdew_16, mtdew_18, slots=varied())
        self.assertTrue(p.ok, p.refusals)
        [warning] = doubles(p)
        self.assertIn("slot 16 and slot 18 both get MTDEW-20OZ", warning)
        self.assertIn("keep it only if one slot would sell out before Friday", warning)
        self.assertIn("get_project_rules variety", warning)

    def test_a_switch_into_a_drink_a_kept_slot_holds_is_warned_of(self):
        kept = varied(**{"15": SlotState("15", MTDEW, 250, 4, 50)})
        p = plan(DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=10), slots=kept)
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(len(doubles(p)), 1)
        self.assertIn("slot 15 and slot 16 both get MTDEW-20OZ", doubles(p)[0])

    def test_three_slots_of_one_drink_are_one_warning(self):
        p = plan(*(DesiredSlot(s, product=MTDEW, sale_price="2.50", fill_to=10) for s in ("16", "17", "18")),
                 slots=varied())
        [warning] = doubles(p)
        self.assertIn("slots 16, 17 and 18 all get MTDEW-20OZ", warning)

    def test_a_plan_of_distinct_drinks_gets_no_warning(self):
        p = plan(DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=10), slots=varied())
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(doubles(p), [])

    def test_a_pooled_purchase_for_two_slots_is_warned_of_once(self):
        # The day-one fill pools (vending.fill): one pack buys for both slots, and the warning still names them.
        mtdew = [DesiredSlot(s, product=MTDEW, sale_price="2.50", fill_to=10) for s in ("16", "18")]
        by_slot = {d.slot: d for d in mtdew}
        pooled = DesiredState(tuple(by_slot.get(s, DesiredSlot(s, keep=True)) for s in TEST_SLOTS), pool=True)
        p = plan_restock(current(slots=varied()), pooled, CONFIG, TUESDAY)
        self.assertTrue(p.ok, p.refusals)
        self.assertIsNotNone(p.note)
        [warning] = doubles(p)
        self.assertIn("slot 16 and slot 18 both get MTDEW-20OZ", warning)

    def test_switching_away_from_a_duplicate_clears_the_warning(self):
        both = varied(**{"15": SlotState("15", MTDEW, 250, 4, 50), "16": SlotState("16", MTDEW, 250, 4, 50)})
        self.assertEqual(len(doubles(plan(restock_15(), slots=both))), 1)
        p = plan(DesiredSlot("16", product=PICKLE, sale_price="3.00", fill_to=6), slots=both)
        self.assertTrue(p.ok, p.refusals)
        self.assertEqual(doubles(p), [])

    def test_slots_no_receipt_describes_are_not_counted(self):
        unknown = {s: SlotState(s, None, 200, 0, None, contents_known=False) for s in ("25", "26")}
        p = plan(DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=10), slots=varied(**unknown))
        self.assertEqual(doubles(p), [])

    def test_two_skus_of_one_product_are_one_drink(self):
        # Red Bull Sugarfree got a second SKU from our request 1 (analysis/dayone/round7/build_catalog7.py): the
        # catalog's two SKUs are one product, recorded in config product_aliases, so two slots of it are a duplicate.
        old = "MTDEW-20OZ-OLDSKU"
        state = varied(**{"16": SlotState("16", old, 250, 4, 50)})
        aliased = replace(CONFIG, product_aliases={old: MTDEW})
        p = plan(restock_15(), slots=state, config=aliased)
        self.assertTrue(p.ok, p.refusals)
        [warning] = doubles(p)
        self.assertIn("slot 15 and slot 16 both get MTDEW-20OZ", warning)
        self.assertIn(old, warning)
        # Without the alias they are two products, as before.
        self.assertEqual(doubles(plan(restock_15(), slots=state)), [])

    def test_the_wildcard_is_left_to_its_own_rules(self):
        # The wildcard's product is in no other slot, which _check_wildcard refuses or warns of itself.
        state = varied(**{"16": SlotState("16", PICKLE, 300, 5, 250), "17": SlotState("17", PICKLE, 600, 2, 250)})
        p = wild(restock_15(), slots=state)
        self.assertEqual(doubles(p), [])
        # With no wildcard set, the same two slots are just two regular slots of one drink.
        self.assertEqual(len(doubles(plan(restock_15(), slots=state))), 1)


if __name__ == "__main__":
    unittest.main()
