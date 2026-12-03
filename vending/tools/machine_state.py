"""`get_machine_state` (tool #1): what each of our slots holds, charges and sells.

Built from our database only; it never reads the machine.

- Price and sales come from the history sync's stored polls. Sales over the
  window are the counters' rises from the last poll at or before the window's
  start to the latest poll, read through `vending.counters`, so a misread poll
  or a board swap counts the same here as in `vending.stock` and the ledger.
- Product and stock come from the purchase-request receipts, through
  `vending.stock`, which replays every receipt and every poll. `stock_on_hand`
  counts from when the slot's current product went in (loaded − sold − lost),
  so a top-up of the same product adds to it.
- `days_since_loaded` counts from the slot's most recent load: the latest
  fulfilled receipt line that put units in it, dated on the receipt clock
  (`stock.receipt_lines`): its request's door close when the stock replay uses
  the receipt's door times, else the line's `resolved_at`.
  `units_sold_since_load` is the product's sales the stock replay applied after
  its latest load, in the replay's own order (`_sold_since_load`).
- The closet (back stock) is listed per product, with its value at cost.
- What a person saw, from the latest count in `slot_counts` (`vending.slot_counts`),
  fills `counted_*` for a slot the receipts don't cover, or whose count is newer
  than its latest receipt movement (the dashboard's rule). `counted_product` is
  free text as seen, not a SKU; `counted_on_hand` is the units counted less what
  the polls say sold since, an estimate for a photo count. `counted_days_ago`
  is its age: nothing ages a count except sales, so after `COUNT_STALE_DAYS` it
  is weak evidence (the slot may have been restocked or emptied since). When a
  slot has both `stock_on_hand` and `counted_on_hand`, the count is the later
  observation: trust it over the receipts' arithmetic.
- `units_per_class_day` is the demand estimate the agent should plan with
  (`vending.demand`): units sold since the slot's product went in ÷ the class
  days it held stock, once it has 5 such days; before that, the fall rate of
  the segment priced nearest it. `rate_basis` says which, and
  `class_days_of_stock_left` divides the units on hand (the count's when it is
  newer) by it. Only the current product's sales count: units sold across its
  product change that the replay can't place (unattributed, #172) are left
  out, with the class days their poll window covers, and out of
  `units_sold_since_load` too; so are units in the window over a slot's first
  receipt that the counters don't place on its product. When the slot held
  stock comes from one history, the stock replay's own as known at `now`
  (`stock.run_history`), with every person's count in it: one that found the
  slot empty, or an exact one that found another product, ends a stretch of
  stock, and an exact count of the product can start one.
  `class_days_since_sale` is the slow-seller clock: class days since the
  product last sold (any sale the replay may have taken from it restarts it),
  each counted only if the slot surely held stock all of it, in the stretch
  still running now, and its units and takings counters both show no rise
  over it, up to a fresh, settled reading of the slot (`_since_sale`); 0 when
  the slot may be empty now, hasn't been read lately, or its latest reading is
  a drop the next poll hasn't settled. A stretch no such reading covers
  (before the first reading, across a restart) restarts it too. Unlike
  `class_days_in_stock`, it starts again at every sale. When our stored
  assignment was first read after the fall cut (`vending.slots.ours_since`),
  the rate, the clock and `units_sold_since_load` use only what happened
  since then. `units_per_day` stays
  as before: the last 7 calendar days, empty days and weekends included, so it
  reads low for a slot that sold out.

`wildcard_trial` is the product on trial in the wildcard slot
(`vending.wildcard_trial`): its units over the in-stock class days the polls
saw, its profit per class day for information, and a verdict (too early,
price test, pass, extend, drop, promoted or unknown) with the reason. The
slot is fixed in config (`wildcard_slot`); null when none is set. Its `slot`
is null when the slot set isn't one of ours now. It lists our silent slots
(sold nothing since the last Friday visit, stock confirmed, 4 in-stock class
days watched) and unconfirmed ones (sold nothing, stock not confirmed: maybe
empty), and on a pass with a silent slot, the promotion to make at the next
Friday visit (`proposal`). The planner accepts that switch only then.

A slot with no receipts yet has `null` for every receipt field: null, not
zero, so the agent can't mistake "unknown" for "empty". The message names
those slots. A count that saw a slot empty gives `counted_on_hand` 0 and
`counted_product` null; a slot nobody counted has `counted_at` null.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction

import psycopg
from pydantic import BaseModel

from vending import config, counters, demand, slot_counts, snapshot_reads, stock, wildcard_trial
from vending.class_days import eastern_date, is_class_day
from vending.planner import AGREED_CEILING_CENTS
from vending.slots import DEVICE_ID, SlotsNotRecorded, our_slots, ours_since
from vending.start import EASTERN
from vending.tools import Reply

WINDOW = timedelta(days=7)
# David polls hourly; older than this means the history sync has likely stalled.
STALE_AFTER = timedelta(hours=3)
RECEIPT_FIELDS = "product, stock_on_hand, units_sold_since_load, days_since_loaded and days_of_stock_left"


COUNT_STALE_DAYS = 7   # a person's count older than this is called weak evidence in the message
# Receipt lines that put units into a slot, dated on the receipt clock (`stock.receipt_lines`).
LOADING = ("primary", "alternate", "loaded")


class SlotState(BaseModel):
    slot: str
    price: str | None
    lifetime_units: int | None
    units_sold_in_window: int | None
    units_per_day: str | None
    product: str | None = None
    stock_on_hand: int | None = None
    units_sold_since_load: int | None = None
    days_since_loaded: int | None = None
    days_of_stock_left: str | None = None
    # Demand per class day while in stock (`vending.demand`): the figure to plan with.
    units_per_class_day: str | None = None
    rate_basis: str | None = None              # "own: ..." or "fall prior: ..."
    class_days_in_stock: int | None = None     # since the product went in; null without receipts
    class_days_since_sale: int | None = None   # in stock with no sale since the last one: the slow-seller clock
    class_days_of_stock_left: str | None = None
    # From the latest person's count, when receipts don't cover the slot or the count is newer.
    counted_product: str | None = None   # as seen, free text, not a SKU; null when seen empty
    counted_on_hand: int | None = None   # counted less sold since; an estimate for a photo count
    counted_at: datetime | None = None   # null: nobody counted this slot (or receipts are newer)
    count_source: str | None = None      # "photo" (an estimate) or "door" (counted with the door open)
    counted_days_ago: int | None = None  # whole days since the count; an old count is weak evidence


class ClosetItem(BaseModel):
    product: str
    units: int
    unit_cost: str | None        # dollars; null when some units' cost is unknown
    value_at_cost: str | None    # dollars


class SilentSlot(BaseModel):
    slot: str
    product: str
    class_days_seen: int                        # in-stock class days the polls watched since the last Friday visit
    quiet_since: datetime                       # the later of its last sale and its last load
    evidence: str                               # what confirms it held stock


class UnconfirmedSlot(BaseModel):
    slot: str
    product: str
    why: str


class Proposal(BaseModel):
    into_slot: str                              # the silent slot that switches to the trial's product
    product: str
    trial_price: str | None                     # dollars, what it sold at in the wildcard; not binding
    pulls: str                                  # what that slot holds now, to the closet
    wildcard_next: str
    why: str


class WildcardTrial(BaseModel):
    """The wildcard as a testing ground (`docs/agent/wildcard.md`): is its product worth a regular slot?"""
    slot: str | None                            # null: the slot set isn't one of ours now
    product: str | None = None                  # null: no receipts show what the slot holds
    sale_price: str | None = None               # dollars, its standing price; null if the polls disagree
    since: datetime | None = None               # when the trial began: loaded, or back under the ceiling
    class_days_in_stock: int | None = None      # class days it held stock in poll intervals since then
    units_sold: int | None = None               # in those poll intervals
    profit_per_class_day: str | None = None     # dollars, for information: revenue without tax, less cost
    price_test: bool = False                    # sold above the ceiling, so not a promotion trial
    verdict: str                                # too early, price test, pass, extend, drop, promoted, unknown
    reason: str
    silent_since: datetime | None = None        # 00:00 Eastern on the Friday of the last Friday visit
    silent_note: str | None = None              # why silent_since is null
    silent_slots: list[SilentSlot] = []         # best first: quiet longest, then lowest unit margin
    unconfirmed_slots: list[UnconfirmedSlot] = []   # sold nothing, but stock unconfirmed: maybe empty
    proposal: Proposal | None = None            # only on a pass with a silent slot


class MachineState(Reply):
    as_of: datetime | None = None
    stale: bool = False
    window_start: datetime | None = None
    data: list[SlotState] = []
    closet: list[ClosetItem] = []
    closet_value_at_cost: str | None = None
    wildcard_trial: WildcardTrial | None = None
    warnings: list[str] = []


# selection -> (price_cents, lifetime_units)
Counters = dict[str, tuple[int | None, int]]


def build(as_of: datetime, latest: Counters, start: datetime | None, window_sold: dict[str, int],
          counts: dict[str, stock.SlotCount] | None = None, last_loaded: dict[str, datetime] | None = None,
          sold_since_load: dict[str, int] | None = None, now: datetime | None = None,
          seen: dict[str, dict] | None = None, *, slots: tuple[str, ...],
          demands: dict[str, demand.Demand] | None = None) -> list[SlotState]:
    """Per-slot state for `slots` (ours, from `our_slots`) from the latest poll, the window's sales, the
    receipts, the latest person's count (`seen`, from `vending.slot_counts.latest`) and each slot's own
    in-stock sales (`demands`; a slot without one gets the fall prior for its price). Pure: no database,
    no clock."""
    counts, last_loaded, sold_since_load, seen = counts or {}, last_loaded or {}, sold_since_load or {}, seen or {}
    demands = demands or {}
    days = Decimal((as_of - start).total_seconds()) / 86400 if start else Decimal(0)
    states = []
    for slot in slots:
        price, units = latest.get(slot, (None, None))
        sold = per_day = None
        if units is not None and slot in window_sold and days > 0:
            sold = window_sold[slot]
            per_day = (sold / days).quantize(Decimal("0.01"), ROUND_HALF_UP)
        count = counts.get(slot)
        loaded_at = last_loaded.get(slot)
        looked = _newer_count(seen.get(slot), count)
        rate = demands.get(slot) or demand.estimate(0, 0, price)
        on_hand = looked["on_hand"] if looked else (count.units if count else None)
        states.append(SlotState(
            slot=slot,
            price=None if price is None else f"{price // 100}.{price % 100:02d}",
            lifetime_units=units,
            units_sold_in_window=sold,
            units_per_day=None if per_day is None else str(per_day),
            product=count.product if count else None,
            stock_on_hand=count.units if count else None,
            units_sold_since_load=sold_since_load.get(slot) if count else None,
            days_since_loaded=((now or as_of) - loaded_at).days if count and loaded_at else None,
            days_of_stock_left=_days_left(count.units, per_day) if count else None,
            units_per_class_day=None if rate.units_per_class_day is None else str(rate.units_per_class_day),
            rate_basis=rate.basis,
            class_days_in_stock=rate.class_days_in_stock if count else None,
            # A count that found it empty, or another product, is in the clock's history (`_demands`).
            class_days_since_sale=rate.class_days_since_sale if count else None,
            class_days_of_stock_left=demand.class_days_left(on_hand, rate.units_per_class_day),
            counted_product=looked["product"] if looked else None,
            counted_on_hand=looked["on_hand"] if looked else None,
            counted_at=looked["counted_at"] if looked else None,
            count_source=looked["source"] if looked else None,
            counted_days_ago=((now or as_of) - looked["counted_at"]).days if looked else None,
        ))
    return states


def _newer_count(looked: dict | None, count: stock.SlotCount | None) -> dict | None:
    """The person's count, unless the receipts know the slot and moved it since (the dashboard's rule), or more
    has sold since it than it found (`outdated`: restocked since, or cans it missed), so it says nothing about now."""
    if looked is None or looked.get("outdated"):
        return None
    moved = (count.last_moved or count.since) if count else None
    return looked if moved is None or looked["counted_at"] > moved else None


def sold_in_window(rows: list[tuple[str, datetime, int]], start: datetime) -> dict[str, int]:
    """Units sold per slot after `start`, from `(selection, polled_at, lifetime_units)` rows. Pure.

    The rows should begin a poll before `start`, so a misread at the baseline
    poll itself is caught. Only slots read at or before `start` get a number,
    so a slot missing from the baseline poll stays unknown rather than counting
    from a later reading.
    """
    readings: dict[str, list[tuple[datetime, int]]] = {}
    for selection, at, units in rows:
        readings.setdefault(selection, []).append((at, units))
    return {slot: sum(rise for at, rise in counters.rises(r) if at > start)
            for slot, r in readings.items() if min(r)[0] <= start}


def _days_left(on_hand: int, per_day: Decimal | None) -> str | None:
    """On hand ÷ units per day. Null when the rate is unknown, or zero with stock left (no end in sight)."""
    if on_hand == 0:
        return "0.0"
    if not per_day:
        return None
    return str((Decimal(on_hand) / per_day).quantize(Decimal("0.1"), ROUND_HALF_UP))


def closet_items(closet: tuple[stock.ClosetCount, ...]) -> tuple[list[ClosetItem], str | None]:
    """The closet per product, and its total value at cost (null if any product's cost is unknown)."""
    items, total = [], Fraction(0)
    for c in closet:
        value = None if c.unit_cost is None else c.unit_cost * c.units
        items.append(ClosetItem(product=c.product, units=c.units, unit_cost=_dollars(c.unit_cost),
                                value_at_cost=_dollars(value)))
        total = None if value is None or total is None else total + value
    return items, _dollars(total)


def _dollars(cents: Fraction | None) -> str | None:
    if cents is None:
        return None
    return str((Decimal(cents.numerator) / Decimal(cents.denominator) / 100).quantize(Decimal("0.01"), ROUND_HALF_UP))


def get_machine_state(conn: psycopg.Connection, now: datetime | None = None) -> MachineState:
    now = now or datetime.now(timezone.utc)
    try:
        slots = our_slots(conn)
    except SlotsNotRecorded as error:
        return MachineState(success=False, message=str(error))
    latest = _poll(conn, "started_at <= %s", now)
    if latest is None:
        return MachineState(success=False, message=(
            f"No valid polls for {DEVICE_ID} are stored yet. "
            "Run the history sync: python -m vending.sync_history"))
    as_of = latest[1]
    baseline = _poll(conn, "started_at <= %s", as_of - WINDOW) or _first_poll(conn)
    if baseline and baseline[0] == latest[0]:
        baseline = None
    start = baseline[1] if baseline else None
    window_sold = sold_in_window(_readings(conn, start, as_of, slots), start) if start else {}

    receipts = stock.receipt_lines(conn)       # read once: the stock, the loads and their dates share it
    counted = stock.stock(conn, until=now, lines=receipts)
    warnings = [w for w in counted.warnings if stock.warning_is_ours(w, set(slots))]
    counts = {c.slot: c for c in counted.slots if c.slot in slots}
    loads = _loads(receipts, now)
    last_loaded = _last_loaded(loads)
    now = now.astimezone(timezone.utc)
    owned = ours_since(conn)                   # what happened in a slot before it was surely ours doesn't count
    sold_since_load = _sold_since_load(counts, now, owned)
    seen = _seen(conn, now)
    latest_counters = _counters(conn, latest[0], slots)
    demands = _demands(counts, latest_counters, now, _seen_counts(conn, slots, now),
                       _counter_readings(conn, slots, now), owned, _known_skus(conn, receipts),
                       wildcard_trial.requests_without_lines(conn, now))
    states = build(as_of, latest_counters, start, window_sold,
                   counts, last_loaded, sold_since_load, now, seen, slots=slots, demands=demands)
    wildcard = config.get_value(conn, "wildcard_slot")
    # The trial's loads leave out test purchases from before the ledger's opening, as the stock does.
    trial_loads = stock.loads(conn, now, lines=receipts)
    trial = trial_reply(wildcard_trial.trial(conn, now, counts, trial_loads, counted.sales, slots, wildcard),
                        # A slot set that isn't ours has no verdict; nor is any slot judged silent against it.
                        wildcard_trial.silent_slots(conn, now, counts, trial_loads, counted.sales, slots, wildcard)
                        if wildcard in slots else None,
                        counts, _ceiling(conn))
    closet, closet_value = closet_items(counted.closet)

    window = f"since {baseline[1]:%Y-%m-%d %H:%M} UTC" if baseline else "unavailable (only one poll stored)"
    age = now - as_of
    stale = age > STALE_AFTER
    warning = (f"STALE: the latest poll is {age.total_seconds() / 3600:.1f} hours old, so the history sync "
               "may have stopped; don't price on these rates until it catches up. ") if stale else ""
    return MachineState(
        success=True,
        stale=stale,
        message=(f"{warning}{len(states)} slots as of the poll at {as_of:%Y-%m-%d %H:%M} UTC; "
                 f"sales window {window}. {_receipts_note(slots, counts, closet, warnings)}{_count_note(states)}"
                 f"{_trial_note(trial)}"),
        count=len(states),
        as_of=as_of,
        window_start=baseline[1] if baseline else None,
        data=states,
        closet=closet,
        closet_value_at_cost=closet_value,
        wildcard_trial=trial,
        warnings=warnings,
    )


def trial_reply(trial: wildcard_trial.Trial | None, report: wildcard_trial.SilentReport | None = None,
                counts: dict[str, stock.SlotCount] | None = None, ceiling_cents: int = 650) -> WildcardTrial | None:
    """The trial, the silent slots and any proposal, in dollars for the agent. Pure."""
    if trial is None:
        return None
    r = trial.record
    report = report or wildcard_trial.SilentReport(None, (), (), (), "not checked")
    p = wildcard_trial.propose(trial, report, counts or {}, ceiling_cents)
    return WildcardTrial(
        slot=trial.slot,
        product=r.product if r else None,
        sale_price=_dollars(trial.price_cents),
        since=r.since if r else None,
        class_days_in_stock=r.class_days_in_stock if r else None,
        units_sold=r.units_sold if r else None,
        profit_per_class_day=_dollars(r.profit_per_class_day_cents) if r else None,
        price_test=trial.price_test,
        verdict=trial.verdict,
        reason=trial.reason,
        silent_since=report.window_start,
        silent_note=report.reason,
        silent_slots=[SilentSlot(slot=s.slot, product=s.product, class_days_seen=s.class_days_seen,
                                 quiet_since=s.quiet_since, evidence=s.evidence) for s in report.silent],
        unconfirmed_slots=[UnconfirmedSlot(slot=u.slot, product=u.product, why=u.why) for u in report.unconfirmed],
        proposal=None if p is None else Proposal(
            into_slot=p.into_slot, product=p.product, trial_price=_dollars(p.trial_price_cents), pulls=p.pulls,
            wildcard_next=p.wildcard_next, why=p.why),
    )


def _ceiling(conn: psycopg.Connection) -> int:
    """The regular ceiling, never above the agreed $6.50 whatever a hand edit stored."""
    value = config.get_value(conn, "price_ceiling_cents")
    value = value if isinstance(value, int) and not isinstance(value, bool) else AGREED_CEILING_CENTS
    return min(value, AGREED_CEILING_CENTS)


def _trial_note(trial: WildcardTrial | None) -> str:
    if trial is None:
        return (" No wildcard slot is set, so no slot may go above the ceiling; pick one once with "
                "set_wildcard_slot (get_project_rules wildcard).")
    if trial.slot is None:
        return f" No wildcard trial can be judged: {trial.reason}."
    on_trial = f"{trial.product} in slot {trial.slot}" if trial.product else f"slot {trial.slot}"
    note = f" Wildcard trial ({on_trial}): {trial.verdict}; {trial.reason}."
    if trial.proposal is not None:
        p = trial.proposal
        note += (f" Proposal for the next Friday plan: switch slot {p.into_slot} to {p.product}, and "
                 f"{p.wildcard_next}; see wildcard_trial.proposal.")
    if trial.unconfirmed_slots:
        note += (f" Sold nothing since the last Friday visit, but stock unconfirmed (maybe empty): "
                 f"{', '.join(u.slot for u in trial.unconfirmed_slots)}.")
    return note


def _receipts_note(slots: tuple[str, ...], counts: dict, closet: list[ClosetItem], warnings: tuple[str, ...]) -> str:
    missing = [slot for slot in slots if slot not in counts]
    if len(missing) == len(slots):
        note = (f"No receipts are stored yet, so {RECEIPT_FIELDS} are null for every slot. "
                "If a request has been fulfilled, run: python -m vending.sync_requests.")
    elif missing:
        note = f"No receipts yet for slots {', '.join(missing)}, so their {RECEIPT_FIELDS} are null."
    else:
        note = f"Stock is from receipts for all {len(slots)} slots."
    note += f" Closet: {sum(c.units for c in closet)} units of {len(closet)} products." if closet else " Closet: empty."
    if warnings:
        note += f" {len(warnings)} stock warning{'s' if len(warnings) != 1 else ''}; see warnings."
    return note


def _count_note(states: list[SlotState]) -> str:
    """Sentences on the person's count, when it fills in any slot: its dates, its sources, its age."""
    looked = [s for s in states if s.counted_at is not None]
    if not looked:
        return ""
    first, last = min(s.counted_at for s in looked), max(s.counted_at for s in looked)
    dates = f"{last:%Y-%m-%d}" if f"{first:%Y-%m-%d}" == f"{last:%Y-%m-%d}" else f"{first:%Y-%m-%d} to {last:%Y-%m-%d}"
    photos = sum(s.count_source == "photo" for s in looked)
    doors = len(looked) - photos
    kinds = [f"{n} from {what}" for n, what in ((photos, "a photo, so units are estimates"), (doors, "the door open")) if n]
    # A product seen with its units uncounted (a photo shows only the front unit) is still holding stock.
    holding = [s.slot for s in looked if s.counted_on_hand or (s.counted_on_hand is None and s.counted_product)]
    note = (f" A person's count ({dates}; {', '.join(kinds)}) shows what is in {len(looked)} slots: see "
            f"counted_product and counted_on_hand. Slots it saw holding stock: {', '.join(holding) or 'none'}.")
    old = [s for s in looked if (s.counted_days_ago or 0) > COUNT_STALE_DAYS]
    if old:
        note += (f" Counts over {COUNT_STALE_DAYS} days old are weak evidence (the slot may have been restocked or emptied "
                 f"since): {', '.join(f'{s.slot} ({s.counted_days_ago} days)' for s in old)}.")
    both = [s.slot for s in looked if s.stock_on_hand is not None]
    if both:
        note += f" Slots {', '.join(both)} have both stock_on_hand and counted_on_hand: the count is newer, so trust it."
    return note


def _seen(conn: psycopg.Connection, until: datetime | None = None) -> dict[str, dict]:
    """The latest count per selection, or nothing when `slot_counts` isn't there yet.

    A savepoint keeps the caller's transaction usable if the table is missing.
    """
    try:
        with conn.transaction():
            return slot_counts.latest(conn, DEVICE_ID, until=until)
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        return {}


def _last_loaded(loads: dict[str, list[tuple[datetime, int]]]) -> dict[str, datetime]:
    """When each slot last had units put in it, from fulfilled receipts.

    A load is dated on the receipt clock (`stock.receipt_lines`), the same
    moment `vending.stock` puts the units in: door close when the replay uses
    the receipt's door times, else the line's `resolved_at`.
    """
    return {slot: max(at for at, _ in slot_loads) for slot, slot_loads in loads.items()}


def _loads(receipts: list[dict], now: datetime) -> dict[str, list[tuple[datetime, int]]]:
    """Every time each slot had units put in it, from fulfilled receipts (`stock.receipt_lines`), as
    `(at, units)`, dated like `_last_loaded`. A load dated after `now` hasn't happened yet, as in
    the stock as of `now`, so it is left out: it can't make `days_since_loaded` negative."""
    loads: dict[str, list[tuple[datetime, int]]] = {}
    for line in receipts:
        if (line["outcome"] in LOADING and line["units_loaded"] and line["at"] is not None
                and line["at"] <= now):
            loads.setdefault(line["slot"], []).append((line["at"], line["units_loaded"]))
    return loads


def _demands(counts: dict[str, stock.SlotCount], latest: Counters, now: datetime,
             seen: dict[str, list[tuple[datetime, str | None, int | None, bool]]] | None = None,
             readings: dict[str, list[tuple[datetime, int | None, int | None]]] | None = None,
             owned: datetime | None = None, skus: frozenset[str] = frozenset(),
             blind: tuple[datetime, ...] = ()) -> dict[str, demand.Demand]:
    """Each receipted slot's in-stock rate (or prior) for its current product, since it went in,
    and its slow-seller clock. Pure.

    Both read one stock history: the product's run as the stock replay applied it, as known at `now`
    (`stock.run_history`: nothing booked after `now`), with the person's counts in `seen`
    (`_seen_counts`), each read against the SKUs we know (`skus`, `_known_skus`). Nothing here rebuilds the stock from receipts, so a loss or pull counts once,
    when and as the replay applied it. The in-stock spans are a lower bound (`demand.in_stock_spans`):
    a count that found the slot empty or holding another product ends one, and an exact count of its
    product can start one.

    The units are the run's sales the evidence places on its product (`stock.Applied`, kind `sale`,
    #172). Units the replay left unattributed, or booked to it only because it knew no other (`assumed`:
    the window over the slot's first receipt), may have been another product's: they are not in the
    units, and the dates their poll window covers (`Applied.since` to `at`, Eastern) are left out of the
    in-stock days. They still leave the stock spans, as they leave the replay's count.

    With `owned` (`vending.slots.ours_since`), only what happened while the slot was surely ours counts:
    in-stock days from then, and sales whose counters' window began then or later. The accounting replay
    doesn't change.

    The slow-seller clock (`Demand.class_days_since_sale`) is `_since_sale` of that history and the
    slot's counter readings (`readings`), with `blind`: when fulfilled visits with no receipt lines happened
    (`wildcard_trial.requests_without_lines`). Without readings nothing proves silence: 0.
    """
    demands = {}
    for slot, count in counts.items():
        history = stock.run_history(count, (seen or {}).get(slot, ()), now, skus)
        spans = demand.in_stock_spans(history, now)
        if owned is not None:
            spans = [(max(start, owned), end) for start, end in spans if end > owned]
        unplaced = {day for a in history if a.kind in ("unattributed", "assumed")
                    for day in _dates(a.since or count.since, a.at)}
        in_stock = set(demand.class_days_in_stock(spans)) - unplaced
        estimate = demand.estimate(sum(a.units for a in history if a.kind == "sale" and _owned(a, owned)),
                                   len(in_stock), latest.get(slot, (None, None))[0])
        demands[slot] = replace(estimate, class_days_since_sale=_since_sale(
            history, (readings or {}).get(slot, ()), now, owned, blind))
    return demands


def _owned(sale: stock.Applied, owned: datetime | None) -> bool:
    """Whether a sale's counters window began while the slot was surely ours (`vending.slots.ours_since`)."""
    return owned is None or (sale.since or sale.at) >= owned


def _since_sale(history: tuple[stock.Applied, ...], readings: list[tuple[datetime, int | None, int | None]],
                now: datetime, owned: datetime | None = None, blind: tuple[datetime, ...] = ()) -> int:
    """The slow-seller clock: class days of proven silence, surely in stock, since the run last sold. Pure.

    A class day counts only if all of these hold:
    - the slot surely held stock all of it, in the stretch still running at the end of `history`
      (`demand.in_stock_since`): a slot that may be empty now has 0;
    - its units and its takings counters both show no rise over it, in zero-rise windows that run on with
      no break to a fresh, settled reading of the slot (`_watched`): the rule the wildcard's silence check
      uses, both counters;
    - it began at or after all that, and ended (midnight Eastern) by that reading, compared as instants.
    A sale of any kind restarts the clock. So does a stretch no zero-rise window covers: a rise of either
    counter (takings with no unit is a sale the units counter may have missed), the stretch before the
    slot's first reading, or one across a counter restart (what sold before it went with the old count). A
    drop the next poll hasn't settled may be a restart, and a slot no poll has read for over
    `wildcard_trial.MAX_POLL_GAP` may have sold since: either leaves the clock at 0. With `owned`, readings
    from before it prove nothing, so the clock starts again when the slot comes back to our assignment. A visit
    with no receipt lines (`blind`) since the stretch of stock began may have emptied the slot: 0 (PR #256 review,
    item 1). Times compare as instants in UTC, so a gap across the fall-back hour is its elapsed length (item 6).
    """
    now = _utc(now)
    readings = [(_utc(at), units, cents) for at, units, cents in readings]
    stocked = demand.in_stock_since(history)
    watched = _watched([r for r in readings if owned is None or r[0] >= owned], now)
    if stocked is None or watched is None or any(_utc(stocked) <= _utc(v) <= now for v in blind):
        return 0
    first, last = watched
    begin = max([_utc(stocked), first] + [_utc(a.at) for a in history if a.kind in demand.SALES])
    return len(_whole_days(begin, last))


def _utc(at: datetime) -> datetime:
    return at.astimezone(timezone.utc)


def _watched(readings: list[tuple[datetime, int | None, int | None]], now: datetime) -> tuple[datetime, datetime] | None:
    """The latest stretch a slot's units and takings counters both show sold nothing, end to end, as `(first,
    last)` reading. Pure.

    None unless each counter's stretch runs to that counter's latest reading (a lone drop still waiting for
    the next poll isn't in one, nor is a rise at the end) and that reading is within
    `wildcard_trial.MAX_POLL_GAP` of `now`: the slot itself must have been read lately.
    """
    stretches = []
    for column in (1, 2):
        values = [(reading[0], reading[column]) for reading in readings if reading[column] is not None]
        stretch = _zero_stretch(values)
        if stretch is None or stretch[1] != max(at for at, _ in values):
            return None
        stretches.append(stretch)
    first, last = max(s[0] for s in stretches), min(s[1] for s in stretches)
    return None if _utc(now) - _utc(last) > wildcard_trial.MAX_POLL_GAP else (first, last)


def _zero_stretch(readings: list[tuple[datetime, int]]) -> tuple[datetime, datetime] | None:
    """The latest stretch one counter shows no rise, end to end: `(first, last)` reading. Pure.

    Built from `counters.windows(..., zeros=True)`, so a misread poll between two that agree doesn't
    break it, and a lone drop still waiting for the next poll isn't in it. A window with a rise ends it,
    and so does a restart: the windows on either side of one don't meet. So does a window longer than
    `wildcard_trial.MAX_POLL_GAP` (6 hours): flat counters either side of a gap don't prove nothing sold
    in it (Kevin, 25 Nov, #172). So does a window that passes over a reading: a lone drop between two equal
    readings may be a misread, or a reset and a sale (PR #256 review, item 3). None when no window shows zero.
    """
    stretch = None
    times = sorted(at for at, _ in readings)
    for start, at, rise in counters.windows(readings, zeros=True):
        inside = bisect_right(times, start) < bisect_left(times, at)
        if rise or inside or _utc(at) - _utc(start) > wildcard_trial.MAX_POLL_GAP:
            stretch = None
        elif stretch is not None and start == stretch[1]:
            stretch = (stretch[0], at)
        else:
            stretch = (start, at)
    return stretch


def _whole_days(begin: datetime, end: datetime) -> list[date]:
    """The class days that began at or after `begin` and ended (midnight Eastern) by `end`. Pure.

    Compared as instants, so a stretch from Monday 00:00 Eastern counts Monday."""
    days, day = [], eastern_date(begin)
    while _day_end(day) <= end:
        if demand.day_start(day) >= begin and is_class_day(day):
            days.append(day)
        day += timedelta(days=1)
    return days


def _day_end(day: date) -> datetime:
    """Midnight Eastern at the end of `day`. Pure."""
    return datetime.combine(day + timedelta(days=1), time(0), EASTERN)


def _dates(start: datetime, end: datetime) -> set[date]:
    """The Eastern dates from `start`'s to `end`'s, both included. Pure."""
    first, last = eastern_date(start), eastern_date(end)
    return {first + timedelta(days=n) for n in range((last - first).days + 1)}


def _sold_since_load(counts: dict[str, stock.SlotCount], now: datetime,
                     owned: datetime | None = None) -> dict[str, int]:
    """Units sold in each slot since its last load, in the replay's own order: the run's sales after the latest
    load that put units in (`stock.SlotCount.history`), as known at `now`. Pure.

    The replay reads the counters through `vending.counters`, so a misread poll or a board swap counts the
    same here as in `stock_on_hand` and the ledger. A sale settled at a load's own moment that the replay
    applied after the load sold since it. The old product's share of a window split at a product change
    left the old run, so it isn't here. Units the replay couldn't place on the product (unattributed or
    assumed, `stock.Applied`) aren't counted, nor a sale whose counters' window began before the slot was
    surely ours (`owned`, `vending.slots.ours_since`).
    """
    sold = {}
    for slot, count in counts.items():
        total = 0
        for applied in stock.run_history(count, until=now):
            if applied.kind == "load" and applied.units:
                total = 0
            elif applied.kind == "sale" and _owned(applied, owned):
                total += applied.units
        sold[slot] = total
    return sold


def _poll(conn: psycopg.Connection, where: str, *params) -> tuple[str, datetime] | None:
    found = snapshot_reads.rows(
        conn, f"select session_id, started_at from polls where device_id = %s and crc_ok and {where}"
              " order by started_at desc limit 1", (DEVICE_ID, *params))
    return found[0] if found else None


def _first_poll(conn: psycopg.Connection) -> tuple[str, datetime] | None:
    return conn.execute(
        "select session_id, started_at from polls where device_id = %s and crc_ok"
        " order by started_at limit 1", (DEVICE_ID,)).fetchone()


def _readings(conn: psycopg.Connection, start: datetime, end: datetime,
              slots: tuple[str, ...]) -> list[tuple[str, datetime, int]]:
    """Every good poll's lifetime units for `slots` from the poll before `start` to `end`, inclusive."""
    return snapshot_reads.rows(
        conn,
        "select s.selection, p.started_at, s.lifetime_units from poll_selections s join polls p using (session_id)"
        " where p.device_id = %s and p.crc_ok and s.selection = any(%s) and p.started_at <= %s"
        " and p.started_at >= coalesce((select max(started_at) from polls"
        "   where device_id = %s and crc_ok and started_at < %s), %s)",
        (DEVICE_ID, list(slots), end, DEVICE_ID, start, start))


def price_history(conn: psycopg.Connection, until: datetime,
                  since: datetime | None = None) -> list[tuple[datetime, str, int]]:
    """`(polled_at, selection, price_cents)` for our selections at every good poll of our machine up to
    `until`, oldest first. With `since`, each selection from the last poll at or before it that read that
    selection's price, so the price at `since` is known even when the poll just before it missed one.

    Which selections are ours it reads itself (`our_slots`, which raises `SlotsNotRecorded` with none
    stored): a caller can't hand it another list (docs/integrity.md).

    Prices are only seen at polls, so a change shows at the poll that first saw it. A poll with no
    price for a selection is left out. The money series and the dashboard's pricing panel read
    prices over time through this, the one place that does."""
    # Each selection's own baseline: its last priced reading at or before `since`.
    base = ("" if since is None else
            " left join (select b.selection, max(bp.started_at) as at from poll_selections b"
            "   join polls bp using (session_id) where bp.device_id = %(device)s and bp.crc_ok"
            "   and b.selection = any(%(slots)s) and b.price_cents is not null and bp.started_at <= %(since)s"
            "   group by b.selection) base on base.selection = s.selection")
    lower = "" if since is None else " and p.started_at >= coalesce(base.at, %(since)s)"
    return conn.execute(
        "select p.started_at, s.selection, s.price_cents from poll_selections s join polls p using (session_id)"
        + base +
        " where p.device_id = %(device)s and p.crc_ok and s.selection = any(%(slots)s)"
        " and p.started_at <= %(until)s and s.price_cents is not null" + lower +
        " order by p.started_at, p.session_id, s.selection",
        {"device": DEVICE_ID, "slots": list(our_slots(conn)), "until": until, "since": since}).fetchall()


def _counter_readings(conn: psycopg.Connection, slots: tuple[str, ...],
                      until: datetime) -> dict[str, list[tuple[datetime, int | None, int | None]]]:
    """Every good poll's units and takings counters for `slots` up to `until`, as `(polled_at, units, cents)` per
    slot, oldest first, in UTC: all of them, as the stock replay reads them, so `counters.windows` sees every
    misread and restart the replay sees. Takings of 0 with units above 0 is a blank money field the parser stored
    as 0 (PR #256 review, item 2): None, so it proves nothing."""
    out: dict[str, list[tuple[datetime, int | None, int | None]]] = {}
    for selection, at, units, cents in snapshot_reads.rows(
            conn,
            "select s.selection, p.started_at, s.lifetime_units, s.lifetime_sales_cents from poll_selections s"
            " join polls p using (session_id) where p.device_id = %s and p.crc_ok and s.selection = any(%s)"
            " and p.started_at <= %s order by p.started_at", (DEVICE_ID, list(slots), until)):
        blank = cents == 0 and units is not None and units > 0
        out.setdefault(selection, []).append((_utc(at), units, None if blank else cents))
    return out


def _known_skus(conn: psycopg.Connection, receipts: list[dict]) -> frozenset[str]:
    """Every SKU we know: the approved catalog's and every receipt line's. A count's product is matched against
    these (`stock.run_history`). A savepoint keeps the caller's transaction usable without `catalog_products`."""
    skus = {line["sku"] for line in receipts if line.get("sku")}
    try:
        with conn.transaction():
            skus |= {row[0] for row in conn.execute("select sku from catalog_products")}
    except psycopg.errors.UndefinedTable:
        pass
    return frozenset(skus)


def _seen_counts(conn: psycopg.Connection, slots: tuple[str, ...],
                 until: datetime) -> dict[str, list[tuple[datetime, str | None, int | None, bool]]]:
    """Every person's count of `slots` up to `until`, as `(counted_at, product, units, exact)` per slot, oldest
    first, for `stock.run_history`. Nothing when `slot_counts` isn't there yet; a savepoint keeps the caller's
    transaction usable."""
    try:
        with conn.transaction():
            rows = conn.execute(
                "select selection, counted_at, product, units, exact from slot_counts where device_id = %s"
                " and selection = any(%s) and counted_at <= %s order by counted_at, recorded_at",
                (DEVICE_ID, list(slots), until)).fetchall()
    except (psycopg.errors.UndefinedTable, psycopg.errors.UndefinedColumn):
        return {}
    out: dict[str, list[tuple[datetime, str | None, int | None, bool]]] = {}
    for selection, at, product, units, exact in rows:
        out.setdefault(selection, []).append((at, product, units, exact))
    return out


def _counters(conn: psycopg.Connection, session_id: str, slots: tuple[str, ...]) -> Counters:
    rows = snapshot_reads.rows(
        conn, "select selection, price_cents, lifetime_units from poll_selections"
              " where session_id = %s and selection = any(%s)", (session_id, list(slots)))
    return {selection: (price, units) for selection, price, units in rows}
