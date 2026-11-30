"""The restock planner: one desired state in, request lines or refusals out.

The agent says what each of our 20 slots should hold, charge and be filled to
after the next visit. `plan_restock` diffs that against what is in the slots
and the closet, decides where every unit comes from, sizes the purchases,
prices them, and runs every gate. The model never does this arithmetic, so it
spends no tokens on it and cannot get it wrong.

`preview_desired_state` and `submit_desired_state` both call this, and submit
calls it again inside the transaction that records the request, so the plan
that is sent is the plan that was checked. That only works if this function
has no side effects: it reads its arguments and returns a `Plan`, nothing else.
See "The restock planner" in docs/planning/tool-list.md for the eight steps.

The lines follow the bridge's live purchase-request schema (checked against
openapi.json on 29 Oct; see docs/dex-bridge.md). Its shape forces three things
the 19 Oct plan didn't expect:

- A line has one source, a purchase or a back-stock load, and a slot gets one
  line. So a slot loads from the closet only when the closet covers all of it.
- Units pulled at this visit can't be loaded at this visit until David
  confirms a line may load what another line pulls. They go to the closet.
- Every line loads at least one unit, so a price change alone can't be sent,
  and slots that don't change get no line.

`Plan.request()` is the body to POST, so the field mapping lives here too.

A plan with problems still comes back with its lines, costs and floors filled
in as far as they could be worked out, plus *every* refusal at once, so the
agent can fix the whole plan in one turn instead of one problem per call.

Prices and floors come from `vending.pricing`, the one place the price rule
lives. Money is integer cents (or an exact Fraction of a cent), never floats.

Standard library only, but for the bridge's link rule (`vending.purchase_schema`, pydantic's `HttpUrl`).
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, tzinfo
from decimal import Decimal
from fractions import Fraction
from urllib.parse import urlparse

from vending import capacity, purchase_schema
from vending.pricing import (
    DEFAULT_TAX_PERCENT,
    Refusal,
    _dollars,
    check_price,
    floor_cents,
    pack_floor_cents,
    round_up_to_step,
    slot_floor_cents,
    to_cents,
)

# Spelled exactly as the API wants them.
AMAZON = "Amazon"
STORES = frozenset({"Walmart", "Costco", AMAZON, "BJs"})

# Limits from the live schema. Going over any of them gets the request refused.
MAX_PACKS = 20
MAX_UNITS_PER_PACK = 60
MAX_PRICE_PER_PACK_CENTS = 20000
MAX_SALE_PRICE_CENTS = 1000

# The limits the team agreed: the regular ceiling (#100), the wildcard's ceiling (#100) and the most one
# wildcard purchase may cost (#90). Config and the planner allow these or lower, never higher.
AGREED_CEILING_CENTS = 650
AGREED_WILDCARD_CEILING_CENTS = 800
AGREED_WILDCARD_CAP_CENTS = 8200
# What spendable must still hold after any request's worst case (Kevin, 19 Nov; #90): one midweek fee ($25.00) plus
# a week of model spend at the daily cap (7 x $4.00), so the agent can always pay for a visit and its own calls.
# Config `spendable_floor_cents` may change it; the agent's `money` and `restocking` topics quote it (a test checks).
SPENDABLE_FLOOR_CENTS = 5300
MAX_PACK_DESCRIPTION = 100
MAX_NOTE = 500                  # the request's note

# David's cases, one per slot.
NO_CHANGE = "no_change"
RESTOCK = "restock"
PRICE_ONLY = "price_only"   # refused: the API has no way to send it yet
SWITCH = "switch"

# Where a line's units come from (the API's `source`).
PURCHASE = "purchase"
BACK_STOCK = "back_stock"

# The floor part for units already in a slot that stay there (`FloorPart.source`). Every other part
# is a cost of units this visit loads: the closet's lots drawn, or a purchase option's max per unit.
ON_HAND = "on hand"

# The bridge refuses a line whose alternate is the same product (SKU) as its primary, even at another store
# (`422 invalid_lines`, `alternate_same_as_primary`; #270), and a second refusal in a day locks submissions until
# midnight. So the planner drops such an alternate, sends the line without it, and warns with this code.
ALTERNATE_SAME_SKU_DROPPED = "alternate_same_sku_dropped"
# Any other alternate (a backup drink) that can't be used is dropped too, with this code: a backup is never worth
# refusing the order for. The line is sent without it.
ALTERNATE_DROPPED = "alternate_dropped"
# One backup drink stands behind at most this many lines: on plan #9 (28 Nov) one listing backed four, so all four
# would have gone empty if it ran out (#268).
SUBSTITUTE_SHARE_MAX = 2

# A price as the agent or the database hands it over. See `to_cents`.
Price = str | Decimal | int


# --- Inputs ------------------------------------------------------------------
# Field names follow the API where it has one, and tool-list.md otherwise, so
# these can be filled from Postgres later. Prices that come from people (the
# agent, the team's sourcing table) are parsed here; prices that come from our
# own database are already integer cents and say so in the name.

@dataclass(frozen=True)
class SlotState:
    """One of our slots as our database sees it now.

    `contents_known` is False when no receipt says what the slot holds: then
    `product` None and `units` 0 mean "we don't know", not "empty".
    """
    slot: str
    product: str | None
    price_cents: int | None             # PA1-02 at the latest poll; None: no price, or polls at that moment disagree
    units: int                          # estimated on hand: loaded - sold
    unit_cost: Fraction | int | None    # actual cents per unit of those units
    contents_known: bool = True
    # Those units by arrival, as (units, cents per unit), when they cost different amounts. Each sets
    # its own floor, since a price must clear every cost the slot carries. Empty: all at `unit_cost`.
    layers: tuple[tuple[int, Fraction | int | None], ...] = ()

    @property
    def unsure(self) -> bool:
        """We can't say what it holds: no receipts, or stock we can't name."""
        return not self.contents_known or (self.product is None and self.units > 0)


@dataclass(frozen=True)
class ClosetStock:
    """Units of one product in the closet, at their actual cost after losses.

    `unit_cost` is None when the receipts can't say what the units cost (the
    stock counts report that rather than guess). They can still be loaded;
    the floor leaves them out and the plan warns, as for slot stock.
    """
    product: str
    units: int
    unit_cost: Fraction | int | None    # cents per unit


@dataclass(frozen=True)
class PendingRequest:
    """A request we submitted whose receipts have not come back yet."""
    request_id: str


@dataclass(frozen=True)
class CatalogProduct:
    """One single-item product from /products. Inactive products are refused.

    `size` is the catalog's ("20 oz bottle"); it sets how many fit in a column.
    `name` is the catalog's name ("Mountain Dew 20oz"), for the worker's directive only.
    """
    product: str
    active: bool = True
    size: str | None = None
    name: str | None = None


@dataclass(frozen=True)
class PurchaseOption:
    """One way to buy a product: a store, a pack, and the most to pay for it.

    `expected_price_per_pack` is what we think the pack costs. The agent
    usually gives only the max; the planner then borrows the expected price
    from the sourcing table for the same store and pack, or falls back to the
    max. `pack_description` is passed to the worker as what to look for.

    `sku`, on an alternate only: another drink to buy when the primary can't be found (a substitute; the
    day-one fill's `fill_substitutes`). None, the usual: the line's own drink, and the request body is as before.
    """
    store: str
    units_per_pack: int
    max_price_per_pack: Price
    url: str | None = None
    expected_price_per_pack: Price | None = None
    pack_description: str | None = None
    sku: str | None = None


@dataclass(frozen=True)
class Sourcing:
    """How to buy one product: a primary, an optional alternate, and extras.

    The same shape serves the agent's `desired.sourcing` and the team's
    sourcing table. The agent's entry wins when both exist.
    """
    product: str
    primary: PurchaseOption
    alternate: PurchaseOption | None = None
    extra_units_to_closet: int = 0


@dataclass(frozen=True)
class CurrentState:
    """Everything the planner reads from our side, as of one moment.

    The spec lists the catalog, sourcing table and balance as separate inputs,
    but the signature is `plan_restock(current, desired, config, now)`, so
    they ride here with the database state they come from.
    """
    slots: tuple[SlotState, ...]
    closet: tuple[ClosetStock, ...] = ()
    pending: tuple[PendingRequest, ...] = ()
    catalog: tuple[CatalogProduct, ...] = ()
    sourcing_table: tuple[Sourcing, ...] = ()
    balance_cents: int = 0              # spendable, after the sales-tax set-aside
    # The wildcard's trial, for the promotion gate (`vending.wildcard_trial`): its verdict now (None: no
    # trial), and our regular slots that are silent now. `vending.planning.gather` reads both.
    wildcard_verdict: str | None = None
    silent: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DesiredSlot:
    """What the agent wants one slot to look like after the visit.

    `keep=True` means no change and ignores the other fields. Otherwise the
    agent gives the product and the sale price; `fill_to` defaults to as
    many of that product as fit in a column. `product=None` asks for an empty slot, which the API
    can't express yet, so it is refused.

    `backup`: another drink the worker buys for this slot's line if its product can't be bought (the line's
    alternate), as a purchase option with its own `sku` (`vending.planning.backup_option` builds it from that
    drink's sourcing row). It wins over a product's `Sourcing.alternate`. One that can't be used is dropped with a
    warning (`ALTERNATE_DROPPED`), never refused.
    """
    slot: str
    keep: bool = False
    product: str | None = None
    sale_price: Price | None = None
    fill_to: int | None = None
    backup: PurchaseOption | None = None


@dataclass(frozen=True)
class DesiredState:
    """The agent's whole request: all 20 slots, how to buy, and the visit.

    `off_cycle=True` asks for a visit on any day but Friday, which costs
    `config.midweek_fee_cents` on top of the purchases (confirmed 29 Oct) and
    skips the store cutoffs, which only time purchases for the Friday visit.
    """
    slots: tuple[DesiredSlot, ...]
    off_cycle: bool = False
    sourcing: tuple[Sourcing, ...] = ()
    # Buy each product once for all its slots: see "Pooled purchases" below. The agent's
    # tool schema has no such field, so only a command that sets it (`vending.fill`) pools.
    pool: bool = False

    def __post_init__(self):
        # The tool schema should already stop this; a truthy string here would
        # otherwise turn a free visit into a $25 one, or the reverse.
        if not isinstance(self.off_cycle, bool):
            raise ValueError(f"off_cycle must be true or false, not {self.off_cycle!r}")


@dataclass(frozen=True)
class Cutoff:
    """The last moment to order from a store for this week's Friday visit."""
    weekday: int        # Monday = 0, as datetime.weekday()
    at: time


IN_STORE_CUTOFF = Cutoff(3, time(23, 59))   # Thursday 23:59
AMAZON_CUTOFF = Cutoff(2, time(23, 59))     # Wednesday 23:59, two-day shipping


def _default_cutoffs() -> dict[str, Cutoff]:
    return {"Walmart": IN_STORE_CUTOFF, "BJs": IN_STORE_CUTOFF,
            "Costco": IN_STORE_CUTOFF, AMAZON: AMAZON_CUTOFF}


@dataclass(frozen=True)
class Config:
    """The `config` table. Most of it is still undecided, so all of it is data.

    How many units fit in a column depends on the package, so capacity comes
    from each product's catalog size and the loading chart (`vending.capacity`).
    `capacity_overrides` holds a person's count per product, which wins over
    the chart and is the only capacity for a package the chart doesn't list.
    The ceiling default is the team's $6.50, decided 12 Nov; the API refuses any
    sale price over $10.00, so a higher ceiling is an error. Cutoffs are per
    store and in `timezone`; past a cutoff in `soft_cutoff_stores` is a
    warning, not a refusal, because David saw no hard Amazon deadline. The
    week turns over on `week_starts` (Saturday, after the Friday restock), so
    a cutoff passed on Thursday stops mattering once the visit is done.
    Cutoffs apply only to the Friday visit, never to an off-cycle one.

    `timezone` may be a name or a tzinfo. A name needs the IANA database,
    which Windows lacks unless the `tzdata` package is installed.

    `wildcard_slot` is the one fixed wildcard (config `wildcard_slot`, set once;
    None until then, and then no slot goes above the ceiling). It gets
    `wildcard_ceiling_cents` instead of the ceiling, and one purchase for it may
    cost at most `wildcard_purchase_cap_cents` at the worker's maximum ($8.00
    and $82.00, #100 and #90). See "The wildcard slot" below.
    """
    capacity_overrides: Mapping[str, int] = field(default_factory=dict)
    # Catalog SKUs that are the same product as another SKU (config `product_aliases`): the duplicate warning
    # counts them as one drink. Ours, from the team database, never a list typed here.
    product_aliases: Mapping[str, str] = field(default_factory=dict)
    price_ceiling_cents: int = 650
    tax_percent: int = DEFAULT_TAX_PERCENT
    midweek_fee_cents: int = 2500
    halted: bool = False
    # Ours, from `vending.slots.our_slots` (`vending.planning.planner_config`). No default:
    # the assignment may change before the start, so a list written here would go stale.
    slots: tuple[str, ...] = field(kw_only=True)
    stores: frozenset[str] = STORES
    cutoffs: Mapping[str, Cutoff] = field(default_factory=_default_cutoffs)
    soft_cutoff_stores: frozenset[str] = frozenset({AMAZON})
    week_starts: int = 5
    timezone: str | tzinfo = "America/New_York"
    wildcard_ceiling_cents: int = 800
    wildcard_purchase_cap_cents: int = 8200
    wildcard_slot: str | None = None
    spendable_floor_cents: int = SPENDABLE_FLOOR_CENTS
    # The most the request's purchases may cost at the worker's maximum, the visit fee aside, or None for no cap of
    # its own: the day-one fill's $400 (`vending.fill`). Only backups are dropped to keep within it.
    max_purchases_cents: int | None = None

    def __post_init__(self):
        for name, cents in (("price ceiling", self.price_ceiling_cents),
                            ("wildcard ceiling", self.wildcard_ceiling_cents)):
            if cents > MAX_SALE_PRICE_CENTS:
                raise ValueError(f"{name} {_dollars(cents)} is over the API's {_dollars(MAX_SALE_PRICE_CENTS)}")
        for name, cents, agreed in (("price ceiling", self.price_ceiling_cents, AGREED_CEILING_CENTS),
                                    ("wildcard ceiling", self.wildcard_ceiling_cents, AGREED_WILDCARD_CEILING_CENTS),
                                    ("wildcard purchase cap", self.wildcard_purchase_cap_cents,
                                     AGREED_WILDCARD_CAP_CENTS)):
            if cents > agreed:
                raise ValueError(f"{name} {_dollars(cents)} is over the agreed {_dollars(agreed)}; "
                                 "lower is allowed, higher never")
        if self.wildcard_ceiling_cents < self.price_ceiling_cents:
            raise ValueError(f"wildcard ceiling {_dollars(self.wildcard_ceiling_cents)} is below the "
                             f"ceiling of {_dollars(self.price_ceiling_cents)}")
        if self.wildcard_slot is not None and self.wildcard_slot not in self.slots:
            raise ValueError(f"wildcard slot {self.wildcard_slot} is not one of ours")

    def ceiling_for(self, slot: str) -> int:
        """The highest sale price `slot` may have: the wildcard's ceiling for the wildcard, else the ceiling."""
        return self.wildcard_ceiling_cents if slot == self.wildcard_slot else self.price_ceiling_cents


# --- Outputs -----------------------------------------------------------------

@dataclass(frozen=True)
class PlannedPurchase:
    """One option the worker may buy for one line, sized for that line alone."""
    store: str
    url: str | None
    units_per_pack: int
    packs: int
    max_price_per_pack_cents: int
    expected_price_per_pack_cents: int
    pack_description: str | None
    units_to_closet: int        # bought beyond what this line's slots load (pooled: beyond all of them)
    sku: str | None = None      # a substitute alternate's own drink (`PurchaseOption.sku`); None: the line's


@dataclass(frozen=True)
class Purchase:
    units_short: int            # what the slot needs loaded
    primary: PlannedPurchase
    alternate: PlannedPurchase | None
    # Pooled: the other slots whose back-stock lines load units this purchase buys, and how many each.
    feeds: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Line:
    """One slot that loads something. The API takes no other kind.

    `source` is `purchase` (then `purchase` is set) or `back_stock` (the
    units come from the closet). `change_product` is what the bridge checks:
    true exactly when the product differs from what the slot holds now.
    Pulled units go to the closet.
    """
    slot: str
    source: str
    action: str
    product: str
    sale_price_cents: int
    change_product: bool
    fill_to: int
    units_staying: int
    units_to_load: int
    purchase: Purchase | None
    pulled_product: str | None
    units_pulled: int
    fed_by: str | None = None   # pooled: the slot whose purchase line buys what this back-stock line loads
    held_product: str | None = None   # what the slot holds now, when a receipt says; for a substitute's flag

    def to_api(self) -> dict:
        """This line as the bridge's PurchaseLine or BackStockLine."""
        if self.source == BACK_STOCK:
            return {"slot": self.slot, "source": BACK_STOCK, "load": {
                "sku": self.product, "units": self.units_to_load,
                "sale_price": _money(self.sale_price_cents),
                "change_product": self.change_product}}
        body = {"slot": self.slot, "source": PURCHASE,
                "primary": self._choice(self.purchase.primary)}
        if self.purchase.alternate is not None:
            body["alternate"] = self._choice(self.purchase.alternate)
        return body

    def _choice(self, o: PlannedPurchase) -> dict:
        sku = o.sku or self.product
        # `change_product` is per choice: true exactly when the choice isn't what the slot holds now. A substitute
        # differs from the line's drink, so it is judged on its own; an unknown or empty slot accepts either.
        change = self.change_product if sku == self.product else sku != self.held_product
        choice = {"sku": sku, "store": o.store, "packs": o.packs,
                  "units_per_pack": o.units_per_pack,
                  "max_price_per_pack": _money(o.max_price_per_pack_cents),
                  "sale_price": _money(self.sale_price_cents),
                  "change_product": change}
        if o.url:
            choice["url"] = o.url
        if o.pack_description:
            choice["pack_description"] = o.pack_description
        return choice


@dataclass(frozen=True)
class LineCost:
    slot: str
    expected_cents: int
    max_cents: int


@dataclass(frozen=True)
class Cost:
    """Expected and worst-case spend. The balance gate uses the worst case."""
    lines: tuple[LineCost, ...]
    visit_fee_cents: int
    expected_cents: int         # purchases + visit fee
    max_cents: int
    balance_cents: int
    balance_left_at_max_cents: int


@dataclass(frozen=True)
class FloorPart:
    """One cost a slot might carry, and the floor it alone would set."""
    source: str
    unit_cost: Fraction
    floor_cents: int


@dataclass(frozen=True)
class SlotFloor:
    """A slot's floor and the arithmetic behind it, so the agent can see why.

    `units_loaded_cost_unknown` counts the units this visit loads from closet lots of
    unknown cost: only the lots the allocation actually draws, so a later lot of the same
    product that stays unused never makes the known draws unknown. Those units leave no part.
    """
    slot: str
    floor_cents: int
    parts: tuple[FloorPart, ...]
    units_loaded_cost_unknown: int = 0


@dataclass(frozen=True)
class Plan:
    """The planner's answer. Submittable only when `refusals` is empty.

    `plan_hash` is set only then. It hashes the request body, its worst-case
    cost and visit fee, and the week the visit falls in, so #6 can tell the same
    plan submitted twice in one week, while the same restock asked for again next
    week is a new plan. The balance isn't in it: the balance gate checks that.
    """
    lines: tuple[Line, ...]
    directive: str
    cost: Cost | None
    floors: tuple[SlotFloor, ...]
    warnings: tuple[str, ...]
    refusals: tuple[Refusal, ...]
    plan_hash: str | None
    off_cycle: bool = False
    note: str | None = None     # the request's `note`; set by a pooled plan

    @property
    def ok(self) -> bool:
        return not self.refusals

    def request(self) -> dict:
        """The body for POST /api/v1/purchase-requests. A refused plan has none."""
        if self.refusals:
            raise ValueError("this plan has refusals, so there is no request to send; check `ok` first")
        body = {"off_cycle": self.off_cycle, "lines": [line.to_api() for line in self.lines]}
        if self.note is not None:
            body["note"] = self.note
        return body


# --- Working state -----------------------------------------------------------

@dataclass
class _Option:
    store: str
    url: str | None
    units_per_pack: int
    max_cents: int
    expected_cents: int | None
    pack_description: str | None
    expected_from_table: bool = False   # the expected price was borrowed from the sourcing table
    sku: str | None = None              # a substitute alternate's own drink (`PurchaseOption.sku`)


@dataclass
class _Source:
    primary: _Option
    # The alternate as given, judged per line in step 5 (`_judge_backup`): only another drink is ever sent. The
    # sourcing table's alternate is always the same drink (one row per SKU and rank), which the bridge refuses (#270).
    backup: PurchaseOption | None
    extras: int


@dataclass
class _Lot:
    """Units of one product in the closet, as the allocation draws them down."""
    units: int
    unit_cost: Fraction | None


@dataclass
class _Slot:
    slot: str
    state: SlotState
    on_hand: int
    product: str | None
    price_cents: int | None
    fill_to: int
    staying: int
    need: int = 0
    changes_product: bool = False
    from_back_stock: int = 0
    unknown_cost_drawn: int = 0     # closet units drawn from lots of unknown cost
    shortfall: int = 0
    purchase: Purchase | None = None
    parts: list[FloorPart] = field(default_factory=list)
    fed_by: str | None = None
    feeding: tuple = ()                 # pooled: the slots this one's purchase also stocks (`_Slot`s)
    backup: _Option | None = None       # the line's alternate (another drink), while it is kept
    backup_raw: PurchaseOption | None = None

    @property
    def price_changed(self) -> bool:
        return self.price_cents != self.state.price_cents

    @property
    def action(self) -> str:
        if self.changes_product:
            return SWITCH
        if self.need > 0:
            return RESTOCK
        if self.price_changed:
            return PRICE_ONLY
        return NO_CHANGE


# --- The planner -------------------------------------------------------------

def plan_restock(current: CurrentState, desired: DesiredState, config: Config,
                 now: datetime) -> Plan:
    """Turn a desired state into request lines, or every reason it can't be.

    `now` must be timezone-aware; it is compared with the store cutoffs.
    """
    if config.halted:
        # The agent's only move is to stop, so nothing else is worth saying.
        return Plan((), "", None, (), (), (Refusal(
            "halted", "the halt switch is on; stop and do nothing"),), None)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    refusals: list[Refusal] = []
    warnings: list[str] = []

    # 1. Shape. Slots that fail are planned as "keep" so the rest can still
    #    be checked and every refusal reported at once.
    targets = _check_slot_list(desired.slots, config.slots, refusals)
    active = {p.product for p in current.catalog if p.active}
    capacities = {p.product: capacity.for_product(p.product, p.size, config.capacity_overrides)
                  for p in current.catalog}
    sizes = {p.product: p.size for p in current.catalog}
    for sku in sorted(set(config.capacity_overrides) - capacities.keys()):
        # Most likely misspelt: the lookup is exact, so the count is never used.
        warnings.append(f"capacity_overrides counts {sku}, which isn't in the catalog (SKUs match exactly, "
                        "case included), so that count is ignored")
    for sku, units in sorted(config.capacity_overrides.items()):
        chart = capacity.from_size(sizes.get(sku))
        if chart is not None and units > chart * capacity.OVERRIDE_WARN_RATIO:
            # Likely a typo (18 for 8), and a restock without fill_to would buy to it.
            warnings.append(f"capacity_overrides counts {units} {sku} a column, but the loading chart says "
                            f"{chart} for a {sizes[sku]}; check the count")
    sources = _Sources(desired.sourcing, current.sourcing_table, config, refusals)

    # 2. Classify each slot and work out how many units it needs.
    states = {s.slot: s for s in current.slots}
    slots = [_intend(slot, states.get(slot), targets.get(slot), active, capacities, refusals,
                     sizes=sizes, counted=config.capacity_overrides)
             for slot in config.slots]

    # 3. Supply: only what the closet holds before the visit. Units pulled at
    #    this visit can't be loaded until the next request, until David
    #    confirms a line may load what another line pulls.
    closet: dict[str, list[_Lot]] = defaultdict(list)
    for c in current.closet:
        if c.units > 0:
            cost = None if c.unit_cost is None else Fraction(c.unit_cost)
            closet[c.product].append(_Lot(c.units, cost))

    # 4. Allocate. A line has one source, so a slot loads from the closet only
    #    if the closet covers all of it; otherwise it buys all of it.
    for s in slots:
        if s.staying > s.fill_to:
            warnings.append(
                f"slot {s.slot}: fill_to {s.fill_to} is below the {s.staying} units already there; "
                f"they stay, because a visit only pulls units when the slot switches product")
        if s.staying and (s.need or s.price_changed):
            # Units staying in the slot sell at its new price too, so each cost among them sets a floor.
            for units, cost in s.state.layers or ((s.staying, s.state.unit_cost),):
                _add_part(s, ON_HAND, cost, config, warnings, units)
        if not s.need:
            continue
        if check := capacity.fill_check(s.fill_to, capacities[s.product]):
            warnings.append(f"slot {s.slot}: {check}")
        lots = closet.get(s.product, [])
        available = sum(lot.units for lot in lots)
        if available < s.need:
            s.shortfall = s.need
            if available:
                warnings.append(
                    f"slot {s.slot}: {available} {s.product} in the closet go unused, because "
                    f"a line loads from one source; fill_to {s.staying + available} would "
                    f"load them instead of buying")
            continue
        remaining = s.need
        for lot in lots:
            take = min(remaining, lot.units)
            if take:
                lot.units -= take
                remaining -= take
                if lot.unit_cost is None:
                    s.unknown_cost_drawn += take
                _add_part(s, "back stock", lot.unit_cost, config, warnings, take)
        s.from_back_stock = s.need

    # 5. Size each purchase, separately per slot until David confirms one
    #    line may load units bought on another. A pooled plan buys each product
    #    once, on its first slot's line, for all its slots ("Pooled purchases").
    feeds = _pool(slots, sources) if desired.pool else {}
    extras_placed: set[str] = set()
    for s in slots:
        if s.shortfall == 0:
            continue
        source = sources.get(s.product)
        if source is None:
            if not sources.is_bad(s.product):
                code = "insufficient_stock" if closet.get(s.product) else "no_sourcing"
                refusals.append(Refusal(code, (
                    f"slot {s.slot} needs {s.shortfall} {s.product}, the closet can't cover "
                    f"it, and there is no sourcing for it, given or in the table; "
                    f"add sourcing, ask a person to add it to the table (python -m vending.sourcing set), "
                    f"or lower fill_to"), s.slot))
            continue
        extra = 0
        if s.product not in extras_placed:
            extra = source.extras
            extras_placed.add(s.product)
        fed = feeds.get(s.slot, ())
        short = s.shortfall + sum(f.from_back_stock for f in fed)
        primary = _size(source.primary, short, extra)
        given = targets.get(s.slot)
        raw = given.backup if given is not None and given.backup is not None else source.backup
        backup, alternate = None, None
        if raw is not None:
            backup, alternate, code, why = _judge_backup(
                raw, s, fed, short, extra, sources, active, capacities, slots, config, now, desired.off_cycle)
            if code is not None:
                warnings.append(_dropped(s, raw, code, why))
        s.purchase = Purchase(s.shortfall, primary, alternate, tuple((f.slot, f.from_back_stock) for f in fed))
        s.feeding = fed
        if alternate is not None:
            # The alternate exactly as the request would carry it must fit the bridge's schema (#270 review).
            bad = purchase_schema.choice_problems(_line(s).to_api()["alternate"]) if s.price_cents else []
            if bad:
                warnings.append(_dropped(s, raw, ALTERNATE_DROPPED, "doesn't fit the bridge's schema: "
                                         + "; ".join(bad)))
                s.purchase = replace(s.purchase, alternate=None)
            else:
                s.backup, s.backup_raw = backup, raw
        # The backup's cost is counted once it is kept (`_settle_backups`).
        option = source.primary
        part = FloorPart(
            f"primary {option.store} {option.units_per_pack}-pack, max {_dollars(option.max_cents)}",
            Fraction(option.max_cents, option.units_per_pack),
            pack_floor_cents(option.max_cents, option.units_per_pack, config.tax_percent))
        # A slot fed by this purchase sells its units, so their cost sets its floor too.
        for t in (s, *fed):
            t.parts.append(part)
        if primary.packs > MAX_PACKS:
            whom = f"slot {s.slot}" + (f" (for slots {', '.join(t.slot for t in (s, *fed))})" if fed else "")
            refusals.append(Refusal("too_many_packs", (
                f"{whom} needs {primary.packs} {option.units_per_pack}-packs from "
                f"{option.store}, and a line takes at most {MAX_PACKS}; use a bigger pack, "
                f"or lower fill_to or extra_units_to_closet"), s.slot))
    for product in sources.extras_wanted() - extras_placed:
        warnings.append(f"extra_units_to_closet for {product} ignored: no line buys {product}")
    # Backups are kept only where they can't cost the order anything but money it has room for.
    _settle_backups(slots, config, desired.off_cycle, current.balance_cents, warnings)

    # 6. Cost: expected at the primary's expected price, max at the dearer option.
    cost = _cost_plan(slots, desired.off_cycle, config, current.balance_cents)

    # 7. Gates.
    # The cutoffs exist to get stock to the Friday visit. An off-cycle visit
    # happens on another day, so they don't apply to it.
    late_warnings, late = _cutoff_gates({} if desired.off_cycle else _stores_used(slots), config, now)
    warnings.extend(late_warnings)
    refusals.extend(late)

    if current.pending:
        ids = ", ".join(p.request_id for p in current.pending)
        refusals.append(Refusal("request_pending", (
            f"request {ids} is still unresolved; wait for its receipts")))

    if cost.max_cents > current.balance_cents:
        refusals.append(Refusal("insufficient_balance", (
            f"max cost {_dollars(cost.max_cents)} (visit fee {_dollars(cost.visit_fee_cents)} "
            f"included) exceeds the spendable balance of {_dollars(current.balance_cents)}; "
            + _cash_short(slots, cost, cost.max_cents - current.balance_cents))))
    # The floor limits what a plan spends: one that spends nothing (a closet-only load) never lowers spendable.
    elif cost.max_cents > 0 and cost.balance_left_at_max_cents < config.spendable_floor_cents:
        refusals.append(Refusal("below_spendable_floor", _below_floor(slots, cost, config.spendable_floor_cents)))

    floors: list[SlotFloor] = []
    # A slot whose own line was refused is held as it is; that refusal already says what to fix.
    refused = {r.slot for r in refusals if r.slot is not None}
    for s in slots:
        if s.action == NO_CHANGE:
            if s.price_cents is None:
                # No poll ever read its price (`vending.planning` falls back to the last one that did), so nothing
                # shows what it holds sells at or under its ceiling. Only a slot the receipts show empty sells nothing;
                # one no receipt describes may hold anything at any price.
                if (s.state.units > 0 or s.state.unsure) and s.slot not in refused:
                    held = (f"with {s.state.units} units" if not s.state.unsure
                            else "and no receipt says what it holds")
                    refusals.append(Refusal("price_unknown", (
                        f"slot {s.slot} is kept {held}, but no poll has read its price, so it can't be shown to be "
                        "at or under the ceiling; give it a product, a sale_price and a load at this visit, or ask a "
                        "person to check the polls"), s.slot))
                continue
            # A kept regular slot is held to the regular ceiling too: only the one wildcard may sell above it.
            if s.slot != config.wildcard_slot and s.price_cents > config.price_ceiling_cents:
                refusals.append(Refusal("above_ceiling", (
                    f"slot {s.slot} stays at {_dollars(s.price_cents)}, above the ceiling of "
                    f"{_dollars(config.price_ceiling_cents)}; only the wildcard slot may sell above it, so price "
                    "it at or under the ceiling at this visit"), s.slot))
            continue
        if s.action == PRICE_ONLY:
            refusals.append(Refusal("price_only_unsupported", (
                f"slot {s.slot} changes only its price, but every line must load at least "
                f"one unit and there is no price-change route yet; load at least one unit "
                f"or keep the old price"), s.slot))
        floor = slot_floor_cents([p.floor_cents for p in s.parts]) if s.parts else 0
        floors.append(SlotFloor(s.slot, floor, tuple(s.parts), s.unknown_cost_drawn))
        refusals.extend(check_price(s.price_cents, floor, config.ceiling_for(s.slot), s.slot))
    refusals.extend(_check_wildcard(slots, config, current, desired.off_cycle, warnings))
    warnings.extend(_duplicates(slots, config))

    # 8. The plan, with every refusal found.
    # Only slots with a source get a line. A slot that couldn't be stocked is
    # already refused, and must not look like a back-stock load.
    lines = tuple(_line(s) for s in slots if s.purchase or s.from_back_stock)
    note = _pool_note(lines) if desired.pool and lines else None
    if note is not None and len(note) > MAX_NOTE:
        refusals.append(Refusal("note_too_long", (
            f"the request's note, which names each slot's load, is {len(note)} characters and the bridge takes at "
            f"most {MAX_NOTE}; load fewer slots in this request")))
    if not lines and not refusals:
        # Only when nothing else is wrong: a refused slot already says why
        # it loads nothing, and the API refuses a request with no lines.
        if desired.off_cycle:
            refusals.append(Refusal("midweek_no_op", (
                f"a midweek visit costs {_dollars(config.midweek_fee_cents)} and this plan "
                f"loads nothing; don't spend it")))
        else:
            refusals.append(Refusal("nothing_to_load", (
                "no slot loads anything, so there is no request to send; "
                "skip this week's request")))
    plan = Plan(lines, _directive(desired.off_cycle, slots, _names(current.catalog)), cost, tuple(floors),
                tuple(warnings), tuple(refusals), None, desired.off_cycle, note)
    if refusals:
        return plan
    week = _week_of(now.astimezone(_tz(config.timezone)), config.week_starts)
    # What it could cost goes in too: a new visit fee leaves the request body as it was. Spendable cash and the
    # price ceiling are not in it: the gates above check them each time the planner runs, and the day-one fill
    # (`vending.fill`) runs the planner again right before its POST.
    body = json.dumps({"week": week.isoformat(), "request": plan.request(),
                       "max_cents": cost.max_cents, "visit_fee_cents": cost.visit_fee_cents,
                       "spendable_floor_cents": config.spendable_floor_cents}, sort_keys=True)
    return Plan(lines, plan.directive, cost, plan.floors, plan.warnings, (),
                hashlib.sha256(body.encode()).hexdigest(), desired.off_cycle, note)


# --- The wildcard slot ---------------------------------------------------------
# One fixed slot, `config.wildcard_slot`, tests products for the other 19 and may
# sell up to the wildcard ceiling (Kevin, #100; #110 item 1; fixed role, 18 Nov).
# It is set once and never moves, so every other slot keeps the ceiling and only
# it can be above: nothing is inferred from prices, and no plan names it. With
# none set, no slot goes above the ceiling. The floor is every slot's floor.
#
# - Kept unchanged, it stays under the wildcard ceiling (a lowered setting).
# - Its own line costs at most the purchase cap at the worker's maximum, primary
#   or alternate, extras to the closet included.
# - Its product is in no other slot while it is on trial, so a trial's sales
#   aren't split:
#   - no other slot switches to the product it holds now, except as a promotion;
#   - it switches only to a product no other slot holds now (the line that moves
#     another slot may come back unavailable), and not while the plan keeps a
#     slot no receipt describes, which may hold it. A plan that switches such a
#     slot names its contents, as the day-one fill names all 20; if that line
#     comes back unavailable its old stock may stay, which, like any unavailable
#     line, the plan can't foresee, so it is warned of, not refused;
#   - no other slot switches to the product it switches to;
#   - it doesn't load more of its product while another slot holds it;
#   - while no receipt says what it holds, no other slot loads anything unless
#     the plan sets its product too (the day-one fill does).
# - A promotion copies the trial's product into one silent regular slot, which
#   switches to it at a regular price the agent picks. Only when the trial's
#   verdict is a pass, the slot is silent now, the wildcard switches to its next
#   product in the same plan (so the product isn't on trial in two slots), and
#   the visit is a Friday one. Anything unknown refuses it. If the wildcard's
#   switch came back unavailable, the trial reads "promoted" and it can't load
#   more of the product until it switches.

PASS_VERDICT = "pass"   # `vending.wildcard_trial.PASS`; the planner imports nothing that needs a database


def _check_wildcard(slots: list[_Slot], config: Config, current: CurrentState, off_cycle: bool,
                    warnings: list[str]) -> list[Refusal]:
    w = next((s for s in slots if s.slot == config.wildcard_slot), None)
    if w is None:
        return []
    refusals: list[Refusal] = []
    if w.action == NO_CHANGE and w.price_cents is not None and w.price_cents > config.wildcard_ceiling_cents:
        refusals.append(Refusal("wildcard", (
            f"slot {w.slot} is the wildcard and stays at {_dollars(w.price_cents)}, above the wildcard ceiling of "
            f"{_dollars(config.wildcard_ceiling_cents)}; price it at or under that at this visit"), w.slot))
    if w.purchase is not None and _most(w.purchase) > config.wildcard_purchase_cap_cents:
        refusals.append(Refusal("wildcard", (
            f"slot {w.slot} is the wildcard, and its purchase could cost {_dollars(_most(w.purchase))} at the "
            f"worker's maximum, over the {_dollars(config.wildcard_purchase_cap_cents)} cap; buy fewer or a "
            "cheaper pack"), w.slot))
    others = [s for s in slots if s.slot != w.slot]
    if w.state.unsure and not (w.changes_product and w.product):
        # No receipt says what the wildcard holds, so any load elsewhere may put its product in two slots.
        loading = sorted(s.slot for s in others if s.need > 0 or s.changes_product)
        if loading:
            refusals.append(Refusal("wildcard", (
                f"no receipt says what the wildcard, slot {w.slot}, holds, so the load into slot "
                f"{', '.join(loading)} may put the same product in two slots; set the wildcard's product in this "
                "plan, as the day-one fill does, or stock it first so a receipt names its product"), w.slot))
    held = w.state.product
    if held:
        into = sorted(s.slot for s in others if s.changes_product and s.product == held)
        if into:
            refusals.extend(_check_promotion(w, into, current, off_cycle))
        dup = sorted(s.slot for s in others if s.state.product == held)
        if dup and w.need and not w.changes_product:
            refusals.append(Refusal("wildcard", (
                f"{held} is in slot {', '.join(dup)} too, so its trial is over: don't load more of it in the "
                f"wildcard, slot {w.slot}; switch the wildcard to the next product to test"), w.slot))
    if w.changes_product and w.product:
        now_in = sorted(s.slot for s in others if s.state.product == w.product)
        if now_in:
            refusals.append(Refusal("wildcard", (
                f"{w.product} is in slot {', '.join(now_in)} now, so the wildcard, slot {w.slot}, can't take it at "
                f"this visit: if the line that moves {', '.join(now_in)} came back unavailable, the product would "
                "be in two slots. Test another product"), w.slot))
        # A slot the plan switches holds what the plan names; only one it keeps can still hold what no receipt names.
        kept = sorted(s.slot for s in others if s.state.unsure and not s.changes_product)
        if kept:
            refusals.append(Refusal("wildcard", (
                f"the wildcard, slot {w.slot}, can't switch to {w.product} while this plan keeps slot "
                f"{', '.join(kept)}, which no receipt describes and so may hold the same product; switch it in "
                "this plan to the product it should hold, or stock it first so a receipt names its product"), w.slot))
        switched = sorted(s.slot for s in others if s.state.unsure and s.changes_product)
        if switched:
            warnings.append(
                f"no receipt shows what slot {', '.join(switched)} holds now: if its line comes back unavailable, "
                f"its old stock may stay and may be {w.product}, the wildcard's new product; its receipt "
                "(units_pulled, pulled_sku) or a person's count settles it before the trial is read")
        into = sorted(s.slot for s in others if s.changes_product and s.product == w.product)
        if into:
            refusals.append(Refusal("wildcard", (
                f"{w.product} goes on trial in the wildcard, slot {w.slot}, so slot {', '.join(into)} can't switch "
                "to it; the wildcard's product is in no other slot"), w.slot))
    return refusals


# --- Variety ------------------------------------------------------------------
# A second slot of the same drink adds stock, not sales: it earns its place only
# when one slot would sell out before the Friday restock (Kevin, 22 Nov; #230).
# The plan may still do it, so it is a warning, never a refusal. Slots no receipt
# describes are left out (we can't say what they hold), and so is the wildcard,
# whose own rules (`_check_wildcard`) keep its product out of every other slot.

DUPLICATE_HINT = ("a second slot adds stock, not sales: keep it only if one slot would sell out before Friday "
                  "(get_project_rules variety)")


def _duplicates(slots: list[_Slot], config: Config) -> list[str]:
    """One warning per drink that two or more of our regular slots hold after this visit. SKUs that config
    `product_aliases` maps to one product count as that one drink."""
    by_product: dict[str, list[_Slot]] = defaultdict(list)
    for s in slots:
        if s.slot != config.wildcard_slot and s.product and not (s.state.unsure and not s.changes_product):
            by_product[config.product_aliases.get(s.product, s.product)].append(s)
    warnings = []
    for product, group in by_product.items():
        where = [s.slot for s in group]
        if len(where) < 2:
            continue
        if len(where) == 2:
            who = f"slot {where[0]} and slot {where[1]} both get"
        else:
            who = f"slots {', '.join(where[:-1])} and {where[-1]} all get"
        other = sorted({s.product for s in group} - {product})
        alias = (f" ({', '.join(other)} {'is' if len(other) == 1 else 'are'} the same product, config "
                 "product_aliases)") if other else ""
        warnings.append(f"{who} {product}{alias}; {DUPLICATE_HINT}")
    return warnings


def _check_promotion(w: _Slot, into: list[str], current: CurrentState, off_cycle: bool) -> list[Refusal]:
    """Slots `into` switch to the wildcard's product: refused unless it is a promotion the data backs."""
    held = w.state.product
    why = []
    if len(into) > 1:
        why.append("one slot at a time")
    if current.wildcard_verdict != PASS_VERDICT:
        why.append(f"its trial's verdict is {current.wildcard_verdict or 'unknown'}, not pass")
    quiet = [t for t in into if t not in current.silent]
    if quiet:
        why.append(f"slot {', '.join(quiet)} isn't a silent slot (get_machine_state, wildcard_trial.silent_slots)")
    if not (w.changes_product and w.product and w.product != held):
        why.append(f"slot {w.slot} must switch to the next product to test in the same plan")
    if off_cycle:
        why.append("a promotion happens only at a Friday visit")
    if not why:
        return []
    return [Refusal("wildcard", (
        f"{held} is on trial in the wildcard, slot {w.slot}, so slot {', '.join(into)} can switch to it only as a "
        f"promotion, and this isn't one: {'; '.join(why)}"), into[0])]


def _most(purchase: Purchase) -> int:
    """The most one line's purchase could cost at the worker's maximum, primary or alternate."""
    return max(o.packs * o.max_price_per_pack_cents for o in (purchase.primary, purchase.alternate) if o is not None)


# --- Step 1 helpers ----------------------------------------------------------

def _check_slot_list(targets: tuple[DesiredSlot, ...], ours: tuple[str, ...],
                     refusals: list[Refusal]) -> dict[str, DesiredSlot]:
    """All of our slots, each exactly once. The first listing of a slot counts."""
    seen: dict[str, DesiredSlot] = {}
    repeated: set[str] = set()
    for t in targets:
        if t.slot not in ours:
            refusals.append(Refusal("slot_list", f"slot {t.slot} is not one of ours", t.slot))
        elif t.slot in seen:
            if t.slot not in repeated:
                repeated.add(t.slot)
                refusals.append(Refusal("slot_list", f"slot {t.slot} is listed more than once", t.slot))
        else:
            seen[t.slot] = t
    for slot in ours:
        if slot not in seen:
            refusals.append(Refusal("slot_list", (
                f"slot {slot} is missing; list all {len(ours)} slots, "
                f"with keep: true for no change"), slot))
    return seen


def _intend(slot: str, state: SlotState | None, target: DesiredSlot | None,
            active: set[str], capacities: Mapping[str, int | None],
            refusals: list[Refusal], *, sizes: Mapping[str, str | None] | None = None,
            counted: Mapping[str, int] | None = None) -> _Slot:
    """Read one slot's target, refusing what can't be planned.

    `sizes` (product to catalog size) and `counted` (a person's counts) only shape the
    capacity refusals' wording, so they can say where a limit came from.
    """
    sizes = sizes or {}
    counted = counted or {}
    state = state or SlotState(slot, None, None, 0, None, contents_known=False)
    on_hand = max(0, state.units)   # loaded - sold can drift below zero
    held = _Slot(slot, state, on_hand, state.product, state.price_cents, on_hand, on_hand)
    if target is None or target.keep:
        return held

    usable = True
    if target.product is None:
        usable = False
        refusals.append(Refusal("empty_slot", (
            f"slot {slot} would be left empty, which the API can't do yet; "
            f"keep or switch it"), slot))
    elif target.product not in active:
        usable = False
        refusals.append(Refusal("product_unknown", (
            f"{target.product} is not active in the catalog; request it and wait "
            f"for approval"), slot))

    price = None
    if target.sale_price is None:
        usable = False
        refusals.append(Refusal("price_off_step", f"slot {slot} needs a sale_price", slot))
    else:
        try:
            price = to_cents(target.sale_price)
        except ValueError as e:
            usable = False
            refusals.append(Refusal("price_off_step", f"slot {slot}: {e}", slot))
        else:
            if price <= 0:
                usable = False
                refusals.append(Refusal("below_floor", f"slot {slot}: a sale price must be above $0.00", slot))

    fill_to = target.fill_to
    if target.product in active:
        most = capacities.get(target.product)
        already = on_hand if target.product == state.product else 0
        if most is None:
            # A slot that loads nothing doesn't need to know what fits, so it gets only the
            # refusals that are really about it (`price_only_unsupported`, say).
            if fill_to is None or fill_to > already:
                usable = False
                size = sizes.get(target.product)
                why = (f"its size, {size!r}, isn't on the loading chart" if size and size.strip()
                       else "the catalog gives no size for it, so the loading chart can't be used")
                refusals.append(Refusal("unknown_capacity", (
                    f"{capacity.NOT_COUNTED} for {target.product}: {why}; "
                    f"{capacity.OVERRIDE_HINT}"), slot))
        else:
            fill_to = most if fill_to is None else fill_to
            if not 0 <= fill_to <= most:
                usable = False
                source = ("the count in capacity_overrides" if target.product in counted
                          else "the loading chart's figure")
                refusals.append(Refusal("over_capacity", (
                    f"slot {slot} fill_to {fill_to} is outside 0-{most}, as many {target.product} "
                    f"as fit in a column ({source}); if a column really holds more, "
                    f"{capacity.OVERRIDE_HINT}"), slot))
    if usable and fill_to == 0 and target.product != state.product:
        # A switch that loads nothing gets no request line, so it would silently never happen.
        usable = False
        refusals.append(Refusal("empty_slot", (
            f"slot {slot} would switch to {target.product} with fill_to 0, which leaves it empty; "
            f"the API can't do that yet, so load at least one unit or keep the slot"), slot))

    if not usable:
        return held
    same = target.product == state.product
    staying = on_hand if same else 0
    return _Slot(slot, state, on_hand, target.product, price, fill_to, staying,
                 need=max(0, fill_to - staying), changes_product=not same)


# Hosts an Amazon product link may use: the store itself and its short links.
AMAZON_HOSTS = frozenset({"amazon.com", "amzn.com", "amzn.to", "a.co"})


def _is_amazon_url(url: str) -> bool:
    """True only for an Amazon host or one of its subdomains. A URL too malformed to parse is not one."""
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return False
    return any(host == h or host.endswith("." + h) for h in AMAZON_HOSTS)


class _Sources:
    """Sourcing per product: the agent's entry if given, else the table's.

    The agent's entries are checked up front. A table entry is checked only
    when a plan needs it, so a stale row the plan doesn't use refuses nothing.
    """

    def __init__(self, given: tuple[Sourcing, ...], table: tuple[Sourcing, ...],
                 config: Config, refusals: list[Refusal]):
        self._config = config
        self._refusals = refusals
        self._table = {s.product: s for s in table}
        self._parsed: dict[str, _Source | None] = {}
        self._bad: set[str] = set()
        for s in given:
            if s.product in self._parsed:
                self._bad.add(s.product)
                refusals.append(Refusal("bad_sourcing", f"sourcing for {s.product} is given twice"))
                continue
            self._parsed[s.product] = self._parse(s, from_table=False)

    def get(self, product: str) -> _Source | None:
        if product not in self._parsed:
            raw = self._table.get(product)
            self._parsed[product] = raw and self._parse(raw, from_table=True)
        return self._parsed[product]

    def is_bad(self, product: str) -> bool:
        return product in self._bad

    def extras_wanted(self) -> set[str]:
        return {p for p, s in self._parsed.items() if s is not None and s.extras}

    def _parse(self, s: Sourcing, from_table: bool) -> _Source | None:
        problems: list[str] = []
        primary = self._option(s.primary, "primary", problems)
        if s.primary.sku not in (None, s.product):
            # The line is the product's: its primary buys that product, never another (#270 review).
            problems.append(f"the primary names {s.primary.sku!r}, another product than the line's; leave its sku "
                            "out")
        if isinstance(s.extra_units_to_closet, bool) or not isinstance(s.extra_units_to_closet, int) \
                or s.extra_units_to_closet < 0:
            problems.append(f"extra_units_to_closet must be a whole number, not {s.extra_units_to_closet!r}")
        if problems:
            self._bad.add(s.product)
            self._refusals.extend(Refusal("bad_sourcing", f"{s.product}: {p}") for p in problems)
            return None
        if not from_table:
            # The agent rarely knows the expected price; the table usually does.
            self._borrow_expected(s.product, primary)
        # The worker can't pay more than the max, so a max under what the
        # pack costs leaves the slot empty. The expected price is an
        # estimate, so the agent may give its own when it knows better.
        if primary.expected_cents is not None and primary.expected_cents > primary.max_cents:
            whose = "the sourcing table's expected" if primary.expected_from_table else "the expected"
            self._bad.add(s.product)
            self._refusals.append(Refusal("bad_sourcing", (
                f"{s.product}: primary max_price_per_pack {_dollars(primary.max_cents)} is below "
                f"{whose} {_dollars(primary.expected_cents)}, so the worker couldn't buy it; "
                f"raise the max, or give expected_price_per_pack if you know the pack costs less")))
            return None
        return _Source(primary, s.alternate, s.extra_units_to_closet)

    def backup_option(self, o: PurchaseOption) -> tuple[_Option | None, str | None]:
        """A backup drink's purchase option checked as any option is: (the option, None), or (None, why not)."""
        problems: list[str] = []
        option = self._option(o, "alternate", problems)
        if option is not None and option.expected_cents is not None and option.expected_cents > option.max_cents:
            problems.append(f"costs {_dollars(option.expected_cents)} a pack, over its max of "
                            f"{_dollars(option.max_cents)}")
        return (None, "; ".join(problems)) if problems else (option, None)

    def _option(self, o: PurchaseOption, label: str, problems: list[str]) -> _Option | None:
        before = len(problems)
        if o.store not in self._config.stores:
            problems.append(f"{label} store {o.store!r} is not one of {', '.join(sorted(self._config.stores))}")
        url = o.url
        if url:
            # Sent as the bridge's `HttpUrl` normalises it (a space as %20), so the preview's body and hash are the
            # submit's; a link it rejects is refused here, at the preview (third review of #273).
            url, why = purchase_schema.bridge_url(url)
            if why is not None:
                problems.append(f"{label} url isn't a link the bridge takes ({why})")
        if o.store == AMAZON:
            if not o.url:
                problems.append(f"{label} is from Amazon but has no url")
            elif url is not None and not _is_amazon_url(url):
                problems.append(f"{label} url {o.url!r} is not an Amazon link")
        if isinstance(o.units_per_pack, bool) or not isinstance(o.units_per_pack, int) \
                or not 1 <= o.units_per_pack <= MAX_UNITS_PER_PACK:
            problems.append(
                f"{label} units_per_pack must be a whole number from 1 to {MAX_UNITS_PER_PACK}, "
                f"not {o.units_per_pack!r}")
        max_cents = self._cents(o.max_price_per_pack, f"{label} max_price_per_pack", problems)
        if max_cents == 0 or max_cents > MAX_PRICE_PER_PACK_CENTS:
            problems.append(
                f"{label} max_price_per_pack must be above $0.00 and at most "
                f"{_dollars(MAX_PRICE_PER_PACK_CENTS)}")
        expected = None
        if o.expected_price_per_pack is not None:
            expected = self._cents(o.expected_price_per_pack, f"{label} expected_price_per_pack", problems)
        if o.pack_description is not None and not 1 <= len(o.pack_description) <= MAX_PACK_DESCRIPTION:
            problems.append(f"{label} pack_description must be 1-{MAX_PACK_DESCRIPTION} characters")
        if len(problems) > before:
            return None
        return _Option(o.store, url or None, o.units_per_pack, max_cents, expected, o.pack_description, sku=o.sku)

    @staticmethod
    def _cents(value: Price, what: str, problems: list[str]) -> int:
        try:
            cents = to_cents(value)
        except ValueError as e:
            problems.append(f"{what}: {e}")
            return -1
        if cents < 0:
            problems.append(f"{what} cannot be negative")
        return cents

    def _borrow_expected(self, product: str, option: _Option) -> None:
        if option.expected_cents is not None:
            return
        row = self._table.get(product)
        for o in (row.primary, row.alternate) if row else ():
            if o is not None and o.store == option.store and o.units_per_pack == option.units_per_pack \
                    and o.expected_price_per_pack is not None:
                try:
                    option.expected_cents = to_cents(o.expected_price_per_pack)
                    option.expected_from_table = True
                except ValueError:
                    pass
                return


# --- Steps 4-6 helpers -------------------------------------------------------

def _add_part(s: _Slot, source: str, unit_cost: Fraction | int | None,
              config: Config, warnings: list[str], units: int) -> None:
    """Record a cost the slot's price must clear, if we know it."""
    if unit_cost is None:
        warnings.append(
            f"slot {s.slot}: the cost of {units} units from {source} is unknown, "
            f"so the floor leaves them out")
        return
    cost = Fraction(unit_cost)
    s.parts.append(FloorPart(source, cost, floor_cents(cost, config.tax_percent)))


# --- Pooled purchases ------------------------------------------------------------
# A day-one plan (round 6) counts the units each product needs across all its slots, then
# rounds that total up to whole packs: ten slots of 7 Coca-Cola is six 12-packs, not ten.
# The bridge's purchase line buys whole packs (at least one) for one slot and has no load
# target, so a pooled plan sends:
#
# - one purchase line per product, on its first slot in our order, sized for all its slots;
# - a back-stock line for each of its other slots, loading that slot's units, which the
#   worker takes from the packs just bought (the closet holds them after the purchase line);
# - the request's `note`, naming every slot's load, the purchase lines' too, since a
#   purchase line otherwise loads whatever fits. It groups the loads by supplier: each
#   purchase with the slots it feeds (`fed_by`), and apart from them any back-stock line
#   that loads units already in the closet (`_pool_note`).
#
# The spec doesn't say whether a line may load what another line of the same request bought
# (asked of David on 19 Oct, docs/planning/tool-list.md), so the agent's plans don't pool.
# Only `vending.fill` sets `pool`: the fill was picked as a pooled plan, and buying a pack
# per slot would cost about twice as much. The cost of the fed slots' units is on the
# purchase line, so the money gate, the cutoffs and the floors all see it.

def _pool(slots: list[_Slot], sources: _Sources) -> dict[str, tuple[_Slot, ...]]:
    """For each product to buy, its first slot and the other slots it feeds; marks those as fed."""
    groups: dict[str, list[_Slot]] = defaultdict(list)
    for s in slots:
        if s.shortfall and s.product and sources.get(s.product) is not None:
            groups[s.product].append(s)
    feeds = {}
    for first, *rest in groups.values():
        for s in rest:
            s.from_back_stock, s.shortfall, s.fed_by = s.shortfall, 0, first.slot
        feeds[first.slot] = tuple(rest)
    return feeds


def _pool_note(lines: tuple[Line, ...]) -> str:
    """The request's note for a pooled plan: every slot's load, grouped by where its units come from.

    Each purchase line that feeds other slots gets "From slot X's purchase:" with its own load and each fed
    slot's (`fed_by` per line). A purchase line that feeds nobody is "Own purchase". A back-stock line no
    purchase feeds loads stock already in the closet, so it is listed apart and never sent to the new units.
    The groups keep it short: 20 slots fit well under the bridge's 500 characters."""
    def loads(group: list[Line]) -> str:
        return ", ".join(f"{ln.slot}={ln.units_to_load}" for ln in group)

    fed: dict[str, list[Line]] = defaultdict(list)
    for ln in lines:
        if ln.fed_by:
            fed[ln.fed_by].append(ln)
    parts, alone = [], []
    for ln in lines:
        if ln.purchase is None:
            continue
        if fed.get(ln.slot):
            parts.append(f"From slot {ln.slot}'s purchase: {loads([ln, *fed[ln.slot]])}.")
        else:
            alone.append(ln)
    if alone:
        parts.append(f"Own purchase: {loads(alone)}.")
    if closet := [ln for ln in lines if ln.purchase is None and not ln.fed_by]:
        parts.append(f"From closet stock: {loads(closet)}.")
    if any(ln.purchase is not None for ln in lines):
        parts.append("Leftovers go to back stock.")
    return " ".join(["Units to load per slot.", *parts])


def packs_for(units: int, units_per_pack: int) -> int:
    """Whole packs covering `units`; the rest goes to the closet."""
    return round_up_to_step(Fraction(units), units_per_pack) // units_per_pack


def pack_usable(units_per_pack: int, units: int) -> bool:
    """Whether a pack size can buy `units` on one purchase line: a size the purchase API takes, and at most
    `MAX_PACKS` packs (`packs_for`). Extras go to the closet at cost, so a bigger pack is still usable."""
    return 1 <= units_per_pack <= MAX_UNITS_PER_PACK and packs_for(units, units_per_pack) <= MAX_PACKS


def cutoff_deadline(visit: date, cutoff: Cutoff, zone: str | tzinfo = "America/New_York") -> datetime:
    """The end of the last minute to order from a store for a stocking on `visit`.

    The cutoffs are for a Friday visit (in-store Thursday 23:59, Amazon Wednesday 23:59). Another visit day
    keeps the same lead time: for Mon 30 Nov, in-store Sun 29 Nov and Amazon Sat 28 Nov."""
    day = visit - timedelta(days=(_FRIDAY - cutoff.weekday) % 7)
    return datetime.combine(day, cutoff.at, _tz(zone)) + timedelta(seconds=59)


def _size(option: _Option, short: int, extra: int) -> PlannedPurchase:
    """Whole packs covering the shortfall plus extras; the rest goes to the closet."""
    packs = packs_for(short + extra, option.units_per_pack)
    expected = option.max_cents if option.expected_cents is None else option.expected_cents
    return PlannedPurchase(option.store, option.url, option.units_per_pack, packs,
                           option.max_cents, expected, option.pack_description,
                           packs * option.units_per_pack - short, sku=option.sku)


def _judge_backup(raw: PurchaseOption, s: _Slot, fed: tuple, short: int, extra: int, sources: _Sources,
                  active: set[str], capacities: dict[str, int | None], slots: list[_Slot], config: Config,
                  now: datetime, off_cycle: bool,
                  ) -> tuple[_Option | None, PlannedPurchase | None, str | None, str | None]:
    """Whether a line's alternate can be sent: (option, sized purchase, None, None), or (None, None, code, why).

    Never a refusal: a backup that can't be used is dropped and the line goes without it. The same product as the
    primary, at another store or not, is what the bridge refuses (`alternate_same_as_primary`, #270): compared on
    the SKUs the request would carry (`Line._choice`). Anything else is `ALTERNATE_DROPPED`: the option's shape, the
    bridge's and the slot's rules for another drink (`_substitute_problem`), the share limit, the pack count, the
    slot's price floor, the store's cutoff and the wildcard's cap."""
    sku = raw.sku or s.product
    if sku == s.product:
        return None, None, ALTERNATE_SAME_SKU_DROPPED, ("is the same product as the primary, which the bridge "
                                                         "refuses (alternate_same_as_primary); only another drink "
                                                         "can be an alternate")
    option, why = sources.backup_option(raw)
    if option is None:
        return None, None, ALTERNATE_DROPPED, why
    if why := _substitute_problem(s, sku, fed, active, capacities, slots, config):
        return None, None, ALTERNATE_DROPPED, why
    planned = _size(option, short, extra)
    if planned.packs > MAX_PACKS:
        return None, None, ALTERNATE_DROPPED, (f"needs {planned.packs} packs, and a line takes at most {MAX_PACKS}")
    floor = pack_floor_cents(option.max_cents, option.units_per_pack, config.tax_percent)
    if s.price_cents is not None and floor > s.price_cents:
        return None, None, ALTERNATE_DROPPED, (f"would need a price of at least {_dollars(floor)} at its max, above "
                                               f"the slot's {_dollars(s.price_cents)}")
    cutoff = config.cutoffs.get(option.store)
    # The same rule as a primary's (step 7): past a soft cutoff (Amazon) only warns; past a hard one the primary
    # would be refused, so the backup is dropped.
    if (not off_cycle and cutoff is not None and option.store not in config.soft_cutoff_stores
            and _past_cutoff(now.astimezone(_tz(config.timezone)), cutoff, config.week_starts)):
        return None, None, ALTERNATE_DROPPED, f"is past the {option.store} cutoff for this visit"
    most = planned.packs * planned.max_price_per_pack_cents
    if s.slot == config.wildcard_slot and most > config.wildcard_purchase_cap_cents:
        return None, None, ALTERNATE_DROPPED, (f"could cost {_dollars(most)}, over the wildcard's "
                                               f"{_dollars(config.wildcard_purchase_cap_cents)} cap")
    return option, planned, None, None


def _dropped(s: _Slot, raw: PurchaseOption, code: str, why: str) -> str:
    """The warning for a backup dropped from slot `s`'s line."""
    return (f"{code}: slot {s.slot}: the alternate {raw.sku or s.product} for {s.product} ({raw.store} "
            f"{raw.units_per_pack}-pack) {why}, so the line is sent without it")


def _settle_backups(slots: list[_Slot], config: Config, off_cycle: bool, balance: int, warnings: list[str]) -> None:
    """Keep the backups judged in step 5 only while the plan can still afford them, then count their costs.

    - The primaries alone decide whether the order fits: the balance, the spendable floor and any cap on the
      purchases (`Config.max_purchases_cents`). If they don't, every backup goes, so the refusal is about them.
    - Otherwise each backup is tried once, the wildcard's first, then in slot order, and kept only if, with the
      ones kept before it, its drink backs at most `SUBSTITUTE_SHARE_MAX` lines, it isn't the wildcard's kept backup
      in another slot (the wildcard's drink must be in no other slot, `_substitute_problem`), and the worst case
      (each line at its dearer choice) still fits. So a backup that can't be kept takes no share and no wildcard
      place from one that can (third review). The rest are dropped: an optional backup never turns an order the
      primaries can afford into a refusal (#270 review).
    - Each kept backup's cost per unit is a cost its slot (and a pooled line's slots) carries, for the floor."""
    candidates = sorted((s for s in slots if s.backup is not None),
                        key=lambda s: (s.slot != config.wildcard_slot, slots.index(s)))

    def fits() -> bool:
        cost = _cost_plan(slots, off_cycle, config, balance)
        purchases = cost.max_cents - cost.visit_fee_cents
        return (cost.max_cents <= balance
                and (cost.max_cents == 0 or cost.balance_left_at_max_cents >= config.spendable_floor_cents)
                and (config.max_purchases_cents is None or purchases <= config.max_purchases_cents))

    held = {s.slot: s.purchase.alternate for s in candidates}
    for s in candidates:
        s.purchase = replace(s.purchase, alternate=None)
    room = fits()
    backs: dict[str, int] = {}          # lines each backup drink stands behind, among the kept
    wild: str | None = None             # the wildcard's kept backup drink
    for s in candidates:
        sku = s.backup.sku
        if not room:
            why = "is dropped with every backup: the order is over what it may spend without them"
        elif backs.get(sku, 0) >= SUBSTITUTE_SHARE_MAX:
            why = f"already backs {backs[sku]} other lines, the most one drink may ({SUBSTITUTE_SHARE_MAX})"
        elif wild == sku:
            why = f"is the wildcard's backup (slot {config.wildcard_slot}), which must be in no other slot"
        else:
            s.purchase = replace(s.purchase, alternate=held[s.slot])
            if fits():
                backs[sku] = backs.get(sku, 0) + 1
                if s.slot == config.wildcard_slot:
                    wild = sku
                continue
            s.purchase = replace(s.purchase, alternate=None)
            why = ("would put the order's worst case over what it may spend (the balance, the spendable floor or "
                   "the cap)")
        _drop_backup(s, why, warnings)
    for s in slots:
        if s.backup is None:
            continue
        option = s.backup
        part = FloorPart(
            f"alternate {option.store} {option.units_per_pack}-pack, max {_dollars(option.max_cents)}",
            Fraction(option.max_cents, option.units_per_pack),
            pack_floor_cents(option.max_cents, option.units_per_pack, config.tax_percent))
        for t in (s, *s.feeding):
            t.parts.append(part)


def _drop_backup(s: _Slot, why: str, warnings: list[str]) -> None:
    warnings.append(_dropped(s, s.backup_raw, ALTERNATE_DROPPED, why))
    s.purchase = replace(s.purchase, alternate=None)
    s.backup = s.backup_raw = None


def _substitute_problem(s: _Slot, sku: str, fed: tuple, active: set[str], capacities: dict[str, int | None],
                        slots: list[_Slot], config: Config) -> str | None:
    """Why a substitute alternate (another drink) can't be bought for slot `s`, or None.

    The bridge refuses a SKU that isn't orderable. A pooled line also feeds other slots the primary's drink, which
    a substitute never buys. A substitute goes only into a slot with no units in it: units left in place would stay
    under a `change_product` false, outside the floor and the column count. It must fit a column whose capacity is
    known. And the wildcard's drink must stay in one slot: the wildcard's substitute can't be another slot's drink,
    and no other slot's substitute can be the wildcard's."""
    if sku not in active:
        return "is not active in the catalog"
    if fed:
        return "can't buy for other slots: the line is pooled (it also stocks " + ", ".join(f.slot for f in fed) + ")"
    if s.on_hand or s.staying:
        return f"can go only into an empty slot, and this one holds {max(s.on_hand, s.staying)} units now"
    limit = capacities.get(sku)
    if limit is None:
        return "has no known column capacity (no count in capacity_overrides, not on the loading chart)"
    if s.fill_to > limit:
        return f"holds at most {limit} a column, and the slot fills to {s.fill_to}"
    wild = config.wildcard_slot
    if wild is not None:
        if s.slot == wild:
            elsewhere = sorted(t.slot for t in slots if t.slot != wild and sku in (t.product, t.state.product))
            if elsewhere:
                return (f"is in slot {', '.join(elsewhere)} too, and the wildcard's drink must be in no other slot")
        else:
            w = next((t for t in slots if t.slot == wild), None)
            if w is not None and sku in (w.product, w.state.product):
                return f"is the wildcard's drink (slot {wild}), which must be in no other slot"
    return None


def _cost_plan(slots: list[_Slot], off_cycle: bool, config: Config, balance: int) -> Cost:
    """Expected assumes the primary at its expected price. Max assumes the worst
    option at its max, because the worker may buy either and won't call back."""
    lines = []
    for s in slots:
        p = s.purchase
        if p is None:
            if s.from_back_stock:
                lines.append(LineCost(s.slot, 0, 0))
            continue
        options = [o for o in (p.primary, p.alternate) if o is not None]
        lines.append(LineCost(
            s.slot,
            p.primary.packs * p.primary.expected_price_per_pack_cents,
            max(o.packs * o.max_price_per_pack_cents for o in options)))
    fee = config.midweek_fee_cents if off_cycle else 0
    expected = sum(c.expected_cents for c in lines) + fee
    worst = sum(c.max_cents for c in lines) + fee
    return Cost(tuple(lines), fee, expected, worst, balance, balance - worst)


def _below_floor(slots: list[_Slot], cost: Cost, floor_cents: int) -> str:
    """Why a plan that would leave spendable under the floor is refused, and how to cut it."""
    return (f"max cost {_dollars(cost.max_cents)} (visit fee {_dollars(cost.visit_fee_cents)} included) would leave "
            f"{_dollars(cost.balance_left_at_max_cents)} of the spendable {_dollars(cost.balance_cents)}, under the "
            f"{_dollars(floor_cents)} spendable floor (a midweek fee plus a week of model spend); "
            + _cash_short(slots, cost, floor_cents - cost.balance_left_at_max_cents))


def _cash_short(slots: list[_Slot], cost: Cost, short_cents: int) -> str:
    """The cash-short recipe, the same for `insufficient_balance` and `below_spendable_floor`: how much to cut,
    in what order, and how. A slot with no receipts (the first fill) needs a line, so it is never offered keep."""
    buying = sorted((c for c in cost.lines if c.max_cents), key=lambda c: (-c.max_cents, c.slot))
    listed = ", ".join(f"slot {c.slot} {_dollars(c.max_cents)}" for c in buying) or "none"
    first = sorted(s.slot for s in slots if s.state.unsure and any(c.slot == s.slot for c in buying))
    text = (f"cut at least {_dollars(short_cents)}. Cut slow-seller purchases first, then keep the slots with the "
            f"most margin per class day first: give a slot a smaller explicit fill_to, or keep it if nothing fits, "
            f"or buy a cheaper product or pack; then preview again. The order of the plan's entries sets no "
            f"priority. Slots that buy, at their max cost: {listed}")
    if first:
        names = ", ".join(first)
        text += (f". slot{'s' if len(first) > 1 else ''} {names} {'have' if len(first) > 1 else 'has'} no receipts "
                 f"yet (a first fill): give {'them' if len(first) > 1 else 'it'} a cheaper product or pack, or a "
                 f"smaller fill_to, but never keep {'them' if len(first) > 1 else 'it'} or leave "
                 f"{'them' if len(first) > 1 else 'it'} out")
    return text


# --- Step 7 helpers ----------------------------------------------------------

_WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_FRIDAY = 4


def _tz(zone: str | tzinfo) -> tzinfo:
    if isinstance(zone, str):
        from zoneinfo import ZoneInfo
        return ZoneInfo(zone)
    return zone


def _past_cutoff(now_local: datetime, cutoff: Cutoff, week_starts: int) -> bool:
    """True from just after the cutoff minute until the week turns over.

    Weekdays are counted from `week_starts`, so Thursday 23:59 is late in the
    week and Saturday morning is early in the next one.
    """
    def position(weekday: int, hour: int, minute: int) -> tuple[int, int, int]:
        return ((weekday - week_starts) % 7, hour, minute)
    return (position(now_local.weekday(), now_local.hour, now_local.minute)
            > position(cutoff.weekday, cutoff.at.hour, cutoff.at.minute))


def _cutoff_gates(used: Mapping[str, list[str]], config: Config, now: datetime) -> tuple[list[str], list[Refusal]]:
    """(warnings, refusals) for the stores `used` (store: the slots it stocks) past their cutoff at `now`."""
    warnings: list[str] = []
    refusals: list[Refusal] = []
    now_local = now.astimezone(_tz(config.timezone)) if used else now
    for store, slot_names in sorted(used.items()):
        cutoff = config.cutoffs.get(store)
        if cutoff is None or not _past_cutoff(now_local, cutoff, config.week_starts):
            continue
        when = f"{_WEEKDAYS[cutoff.weekday]} {cutoff.at:%H:%M}"
        if store in config.soft_cutoff_stores:
            warnings.append(
                f"past the {store} cutoff ({when}) for slots {', '.join(slot_names)}; "
                f"the order may arrive after the visit")
        else:
            refusals.append(Refusal("past_cutoff", (
                f"past the {store} cutoff ({when}) for slots {', '.join(slot_names)}; "
                f"switch to Amazon or wait for next week")))
    return warnings, refusals


def cutoff_refusals(plan: Plan, config: Config, now: datetime) -> list[Refusal]:
    """The plan's store cutoffs again at `now`: the submit tool's check with the clock at the send, so a plan made
    at Thursday 23:59 isn't sent after midnight. The same rule as the planner's step 7 (never for an off-cycle
    visit), from the plan's own lines."""
    if plan.off_cycle:
        return []
    used: dict[str, list[str]] = defaultdict(list)
    for line in plan.lines:
        if line.purchase is None:
            continue
        for o in (line.purchase.primary, line.purchase.alternate):
            if o is None:
                continue
            for slot in (line.slot, *(f for f, _ in line.purchase.feeds)):
                if slot not in used[o.store]:
                    used[o.store].append(slot)
    return _cutoff_gates(used, config, now)[1]


def _week_of(now_local: datetime, week_starts: int) -> date:
    """The day this week began: the latest `week_starts` weekday on or before now."""
    return now_local.date() - timedelta(days=(now_local.weekday() - week_starts) % 7)


def _stores_used(slots: list[_Slot]) -> dict[str, list[str]]:
    used: dict[str, list[str]] = defaultdict(list)
    for s in slots:
        if s.purchase is None:
            continue
        for o in (s.purchase.primary, s.purchase.alternate):
            if o is None:
                continue
            # A pooled purchase stocks the slots it feeds as well, so a late store makes them late too.
            for slot in (s.slot, *(f for f, _ in s.purchase.feeds)):
                if slot not in used[o.store]:
                    used[o.store].append(slot)
    return used


# --- Step 8 helpers ----------------------------------------------------------

def _money(cents: int) -> str:
    """Cents as the API's dollar string. A string, so no float ever carries it."""
    return f"{cents // 100}.{cents % 100:02d}"


def _line(s: _Slot) -> Line:
    pulled = s.state.product if s.changes_product and s.on_hand else None
    return Line(
        slot=s.slot,
        source=BACK_STOCK if s.purchase is None else PURCHASE,
        action=s.action,
        product=s.product,
        sale_price_cents=s.price_cents,
        change_product=s.changes_product,
        fill_to=s.fill_to,
        units_staying=s.staying,
        units_to_load=s.need,
        purchase=s.purchase,
        pulled_product=pulled,
        units_pulled=s.on_hand if pulled else 0,
        fed_by=s.fed_by,
        held_product=s.state.product if s.state.contents_known else None)


# A catalog name longer than this is cut in the directive, so one long name can't widen every row.
MAX_NAME = 40
# What to pull when a slot changes product and no receipt says what it holds now (#88).
PULL_UNKNOWN = "remove whatever is in it to the closet"


def _names(catalog: tuple[CatalogProduct, ...]) -> dict[str, str]:
    """Each SKU's catalog name as one short line, for the directive. A name that is blank after
    cleaning is left out, so the SKU stands alone. Runs of spaces become one: the simulator reads
    the table's columns by two or more spaces (`vending.simulate.bridge.directive_loads`)."""
    names = {}
    for p in catalog:
        name = " ".join("".join(c if c.isprintable() else " " for c in p.name or "").split())
        if name:
            names[p.product] = name if len(name) <= MAX_NAME else name[:MAX_NAME - 3].rstrip() + "..."
    return names


def _label(sku: str | None, names: Mapping[str, str]) -> str:
    """A product as the worker reads it: the catalog's name with the SKU beside it, else the SKU alone."""
    if sku is None:
        return "-"
    name = names.get(sku)
    return f"{name} ({sku})" if name and name != sku else sku


def _pull(s: _Slot, names: Mapping[str, str]) -> str:
    """The directive's Pull cell: what to take out before loading. A product change into a slot whose
    contents no receipt names tells the worker to empty it, rather than say nothing."""
    if not s.changes_product:
        return "-"
    if s.state.unsure:
        return PULL_UNKNOWN
    return f"{s.on_hand} {_label(s.state.product, names)} to closet" if s.on_hand else "-"


def _directive(off_cycle: bool, slots: list[_Slot], names: Mapping[str, str] | None = None) -> str:
    """The plan as the worker reads it: one row per slot, then what to buy where. `names` is each
    SKU's catalog name (`_names`); a SKU without one prints alone."""
    names = names or {}
    rows = [("Slot", "Action", "Product", "Price", "Load", "From", "Pull")]
    for s in slots:
        source = "-"
        if s.purchase:
            source = "buy"
        elif s.fed_by:
            source = f"slot {s.fed_by}'s purchase"
        elif s.from_back_stock:
            source = "back stock"
        rows.append((
            s.slot, s.action.replace("_", " "), _label(s.product, names),
            _dollars(s.price_cents) if s.price_cents is not None else "-",
            str(s.need) if s.need else "-", source, _pull(s, names)))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    out = [f"Visit: {'midweek (off cycle)' if off_cycle else 'scheduled'}", ""]
    out += ["  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows]

    shopping: dict[str, list[str]] = defaultdict(list)
    for s in slots:
        if s.purchase is None:
            continue
        p = s.purchase
        shopping[p.primary.store].append(_shopping_row(s, p.primary, None, names))
        if p.alternate is not None:
            shopping[p.alternate.store].append(_shopping_row(s, p.alternate, p.primary.store, names))
    if shopping:
        out += ["", "Shopping list"]
        for store in sorted(shopping):
            out.append(store)
            out += shopping[store]
    return "\n".join(out)


def _shopping_row(s: _Slot, o: PlannedPurchase, alternate_for: str | None,
                  names: Mapping[str, str] | None = None) -> str:
    fed = [f for f, _ in s.purchase.feeds] if s.purchase else []
    # A substitute is another drink: the row names the drink this choice buys.
    row = (f"  {_label(o.sku or s.product, names or {})}: {o.packs} x {o.units_per_pack}-pack, max "
           f"{_dollars(o.max_price_per_pack_cents)} a pack, for slot{'s' if fed else ''} "
           f"{', '.join([s.slot, *fed])}")
    if o.units_to_closet:
        row += f" ({o.units_to_closet} to closet)"
    if alternate_for:
        row += (f"; only if {_label(s.product, names or {})} from {alternate_for} is unavailable or over its max"
                if o.sku else f"; only if {alternate_for} is unavailable or over its max")
    if o.url:
        row += f"\n    {o.url}"
    return row
