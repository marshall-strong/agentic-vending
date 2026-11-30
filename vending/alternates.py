"""A backup for every line of the picked plan: another drink of the plan (Kevin, 25 Nov).

    python -m vending.alternates                         # dry run: what each line would get; writes nothing
    python -m vending.alternates --write --by NAME       # store them
    python -m vending.alternates --max-age 24 --visit 2026-11-30

The worker buys a line's primary if the store has it at or under its max per pack, else the alternate, else
nothing. So a line with no alternate stays empty when its primary is sold out.

**Only another drink.** The bridge refuses a line whose alternate is the same product (SKU) as its primary, even at
another store (`alternate_same_as_primary`): on 28 Nov the day-one fill was refused for 12 such lines (#270). So this
step never writes a same-drink alternate, and a stored one counts for nothing: the planner drops it before anything
is sent (`planner.ALTERNATE_SAME_SKU_DROPPED`). It searches nothing.

A line gets a substitute: another drink of the plan (Kevin, 25 Nov: "double stock two slots if needed"), at its
own primary row, stored in `fill_substitutes` for the picked plan. The fill sends it as the line's alternate, with
its own `sku` (`vending.fill.with_substitutes`). Its row must be checked within `--max-age` hours (default 24), at
a store whose cutoff for the stocking (`--visit`, default the day-one stocking) hasn't passed. Its max per pack is
held so its packs cost at most the pick's most-we-pay for the line. One drink backs at most `SUBSTITUTE_SHARE_MAX`
lines, counting the lines judged before (SKU order): the drink backing the fewest lines is tried first, then the
cheapest per unit, and a stored one whose drink already backs that many lines is replaced. The planner refuses one
on a pooled line, one that isn't active in the catalog and one that doesn't fit the column, so those lines are
listed without one. A stored substitute is kept while its price is fresh, its store's cutoff hasn't passed and it
still fits; otherwise another is picked, or it is removed.

Each new substitute is tried on the fill's own planner first (`planning.plan_gathered`, pure): it is kept only if
the fill gains no refusal and no deviation, and its most-we-pay (each line at its dearer choice) stays within the
$400 day-one cap (`plan_rounds.FILL_CAP_CENTS`) and leaves the spendable floor out of the $600 opening. Lines are
tried in SKU order, each on top of the ones before. A line that gets none is listed with each drink's reason.

`--write` stores them in `fill_substitutes` inside the write gate, after checking the pick, its substitutes and the
plan's sourcing rows didn't change since they were read (`changed_meanwhile`). `action_log` keeps what changed.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from fractions import Fraction

import psycopg

from vending import db, fill, plan_rounds, planner, planning, price_search, settings, slots, sourcing
from vending.bridge import Bridge
from vending.pricing import Refusal
from vending.start import EASTERN
from vending.write_gate import Refused, run_write

TOOL = "alternates.set"
FILL_CAP_CENTS = plan_rounds.FILL_CAP_CENTS
START_CENTS = plan_rounds.START_CENTS
DEFAULT_MAX_AGE_HOURS = 24
MOST_MAX_AGE_HOURS = 144            # under the 7 days after which the fill refuses a price as stale
CHANGED = "changed_meanwhile"
OVER_LIMIT = "over_limit"
# One substitute drink backs at most this many lines: on plan #9 (28 Nov) one Amazon listing backed four, so all four
# would go empty if it ran out.
SUBSTITUTE_SHARE_MAX = planner.SUBSTITUTE_SHARE_MAX


class NoPlan(RuntimeError):
    """Nothing to give backups to: no pick, a pick for another assignment, or a planner that can't run."""


@dataclass(frozen=True)
class Line:
    sku: str
    primary: sourcing.Option | None
    before: sourcing.Option | None      # the stored substitute, as the row it buys from
    after: sourcing.Option | None       # the substitute this step would store; `before` when it changes nothing
    action: str                         # kept, substitute, removed, none
    why: str                            # what changed, or why there is none
    drop_sub: bool = False              # its stored substitute is removed (`fill_substitutes`)

    @property
    def changed(self) -> bool:
        return self.action in ("substitute", "removed") or self.drop_sub

    @property
    def substitutes(self) -> bool:
        """It has a substitute (another drink, in `fill_substitutes`) after this step."""
        return self.after is not None and self.action != "removed"


@dataclass(frozen=True)
class Trial:
    plan: planner.Plan
    deviations: frozenset[str]
    refusals: frozenset[tuple[str, str | None]]
    max_cents: int


@dataclass(frozen=True)
class Result:
    picked: fill.Picked
    since: datetime
    visit: date
    lines: tuple[Line, ...]
    before: Trial
    after: Trial
    floor_cents: int
    read: dict                          # (sku, rank) -> the row as read, for the write's check
    subs_read: dict = field(default_factory=dict)   # the picked plan's substitutes as read (`fill.substitutes`)
    pooled: tuple[str, ...] = ()        # the plan's drinks in more than one slot

    def with_backup(self, when: str) -> int:
        """Lines whose substitute the fill takes without a `pick_deviation`: now (`before`) or `after`."""
        trial = self.before if when == "now" else self.after
        count = 0
        for ln in self.lines:
            sub = ln.before if when == "now" else ln.after
            if sub is not None and not _substitute_deviates(trial, ln.sku) and ln.action != "none":
                count += 1
        return count


def _ordered(rows: dict) -> tuple[sourcing.Option, ...]:
    """The rows as `sourcing.listed_options` orders them: by SKU, primary first."""
    return tuple(sorted(rows.values(), key=lambda o: (o.sku, sourcing.RANKS.index(o.rank))))


def trial(gathered: planning.Gathered, checked: plan_rounds.Round, rows: dict,
          subs: dict | None = None) -> Trial:
    """The fill planned on `rows` instead of the table, with `subs` as the fill applies them
    (`fill.with_substitutes`): its deviations, refusals and most-we-pay. Pure."""
    table = _ordered(rows)
    given = replace(gathered, sourcing_rows=table, current=replace(gathered.current,
                                                                    sourcing_table=sourcing.to_planner(list(table))))
    given = fill.with_substitutes(given, checked, subs or {})
    planned = planning.plan_gathered(given, fill.desired_state(checked), pool=True)
    refusals = frozenset(_key(r) for r in (*planned.refusals, *fill.input_refusals(checked, given)))
    cost = planned.cost
    most = 0 if cost is None else cost.max_cents - cost.visit_fee_cents
    return Trial(planned, frozenset(fill.deviations(planned, checked)), refusals, most)


# Slot-less refusals whose message carries the plan's cost: keyed by code alone, or every trial would look new.
COST_CODES = ("insufficient_balance", "below_spendable_floor")


def _key(r: Refusal) -> tuple[str, str | None, str | None]:
    """A refusal as `trial` compares them: by code and slot, and by message when it names no slot (two stores'
    cutoffs are two refusals)."""
    return (r.code, r.slot, None if r.slot is not None or r.code in COST_CODES else r.message)


def _substitute_deviates(t: Trial, sku: str) -> bool:
    return any(d.startswith(f"{sku} (substitute") for d in t.deviations)


def _not_taken(t: Trial, sku: str, sub: str) -> str | None:
    """Why the fill planned in `t` doesn't send `sub` as the alternate of `sku`'s line, or None. The planner drops a
    backup it can't use, with a warning, rather than refuse the fill (`planner._judge_backup`), so a trial shows a
    dropped one only here."""
    lines = [ln for ln in t.plan.lines if ln.product == sku and ln.purchase is not None]
    if lines and all(ln.purchase.alternate is not None and ln.purchase.alternate.sku == sub for ln in lines):
        return None
    said = next((w for w in t.plan.warnings if w.startswith(planner.ALTERNATE_DROPPED) and f" {sub} " in w
                 and f" for {sku} " in w), None)
    if said is not None and "-pack) " in said:
        return said.split("-pack) ", 1)[1].removesuffix(", so the line is sent without it")
    return "the fill wouldn't send it" + (f" ({said})" if said else "")


def _worse(now: Trial, then: Trial, floor_cents: int) -> str | None:
    """Why `then` is worse for the fill than `now`, or None."""
    if added := sorted(then.refusals - now.refusals, key=lambda r: (r[0], r[1] or "", r[2] or "")):
        return f"the fill would refuse it ({', '.join(sorted({key[0] for key in added}))})"
    if added := sorted(then.deviations - now.deviations):
        return f"it differs from the pick ({'; '.join(added)})"
    lowers = then.max_cents < now.max_cents
    if then.max_cents > FILL_CAP_CENTS and not lowers:
        return (f"the fill's most-we-pay would be {_usd(then.max_cents)}, over the {_usd(FILL_CAP_CENTS)} cap")
    if START_CENTS - then.max_cents < floor_cents and not lowers:
        return (f"the fill's most-we-pay would be {_usd(then.max_cents)}, leaving under the {_usd(floor_cents)} "
                f"floor of the {_usd(START_CENTS)} opening")
    return None


def backups(conn: psycopg.Connection, bridge: Bridge, now: datetime | None = None,
            max_age: timedelta = timedelta(hours=DEFAULT_MAX_AGE_HOURS),
            visit: date = fill.DAY_ONE_VISIT) -> Result:
    """What each line of the picked plan would get. Reads only."""
    ours = slots.our_slots(conn)
    pick = fill.picked(conn, ours)
    if pick.round is None:
        raise NoPlan(f"plan #{pick.id} (round {pick.label}) was loaded for another slot assignment than ours now; "
                     "load and pick a plan for the current assignment first")
    try:
        _, gathered = planning.plan(conn, fill.desired_state(pick.round), bridge, now, pool=True,
                                    count_takings=False)
    except planning.NotReady as blocked:
        raise NoPlan(f"the planner can't run: {blocked}") from None
    now = gathered.now
    since = now - max_age
    rows = {(o.sku, o.rank): o for o in gathered.sourcing_rows}
    # The rows the trials use, as the planner read them: the write checks the listed ones haven't changed.
    read = dict(rows)
    floor_cents = gathered.config.spendable_floor_cents
    subs = fill.substitutes(conn, pick.id)
    subs_read = dict(subs)
    first = current = trial(gathered, pick.round, rows, subs)
    in_slots: dict[str, int] = {}
    for s in pick.round.slots.values():
        if s.sku:
            in_slots[s.sku] = in_slots.get(s.sku, 0) + 1
    pooled = tuple(sorted(sku for sku, n in in_slots.items() if n > 1))
    lines = []
    judged: set[str] = set()            # lines this loop has reached: only their substitutes count against the limit
    for p in sorted(pick.round.purchases, key=lambda p: p.sku):
        judged.add(p.sku)
        primary = rows.get((p.sku, "primary"))
        had = subs.get(p.sku)
        stored = _substitute_row(rows, had)
        if primary is None or primary.expected_cents is None:
            lines.append(Line(p.sku, primary, stored, stored, "none",
                              "no checked primary (no row, no price, or the catalog delisted it), so no substitute "
                              "can be set"))
            continue
        why: dict[str, str] = {}
        if had is not None:
            # Kept while it still fits as it is; judged against the fill without it.
            with_sub = current
            subs = {k: v for k, v in subs.items() if k != p.sku}
            current = trial(gathered, pick.round, rows, subs)
            why_not = (_stored_problem(stored, had, since, visit, now) or _shared(subs, judged, p.sku, had.substitute)
                       or _not_taken(with_sub, p.sku, had.substitute) or _worse(current, with_sub, floor_cents))
            if why_not is None:
                subs, current = {**subs, p.sku: had}, with_sub
                lines.append(Line(p.sku, primary, stored, stored, "kept", f"its stored substitute {had.substitute}"))
                continue
            why["stored substitute"] = f"{had.substitute}, {why_not}"
        picked_sub = None
        candidates, skipped = [], []
        for option, most in _substitute_candidates(p, rows, pick.round, now, since, visit):
            if shared := _shared(subs, judged, p.sku, option.sku):
                why[option.sku] = shared              # at the limit: never tried
                skipped.append(shared)
            else:
                candidates.append((option, most))
        # The drink backing the fewest other lines first; the order above (per unit, store, SKU) breaks ties.
        candidates.sort(key=lambda c: _backs(subs, judged, p.sku, c[0].sku))
        for option, most in candidates:
            if option.expected_cents > most:
                why[option.sku] = (f"{option.sku} {_usd(option.expected_cents)} a pack, above the {_usd(most)} "
                                   "the pick allows")
                continue
            attempt_subs = {**subs, p.sku: fill.Substitute(p.sku, option.sku, most)}
            tried = trial(gathered, pick.round, rows, attempt_subs)
            problem = _not_taken(tried, p.sku, option.sku) or _worse(current, tried, floor_cents)
            if problem is None:
                subs, current = attempt_subs, tried
                picked_sub = replace(option, rank="alternate", max_cents=min(option.max_cents, most))
                break
            why[option.sku] = f"{option.sku}: {problem}"
        if picked_sub is not None:
            lines.append(Line(p.sku, primary, stored, picked_sub, "substitute",
                              f"{picked_sub.sku} {_option(picked_sub)}, another drink of the plan"
                              + (f" (not {'; '.join(skipped)})" if skipped else ""),
                              drop_sub=had is not None and had.substitute != picked_sub.sku))
            continue
        reasons = "; ".join(f"{name}: {text}" for name, text in why.items()) or "no other drink of the plan fits"
        if p.sku in pooled:
            reasons = f"pooled over {in_slots[p.sku]} slots, so no substitute. {reasons}"
        if had is not None:
            lines.append(Line(p.sku, primary, stored, None, "removed", reasons, drop_sub=True))
            continue
        lines.append(Line(p.sku, primary, None, None, "none", reasons))
    return Result(pick, since, visit, tuple(lines), first, current, floor_cents, read, subs_read, pooled)


def _over(t: Trial, floor_cents: int) -> bool:
    return t.max_cents > FILL_CAP_CENTS or START_CENTS - t.max_cents < floor_cents


def _backs(subs: dict, judged: set[str], sku: str, drink: str) -> int:
    """How many lines other than `sku` back onto `drink` so far in this run: the `judged` lines of `subs`. A stored
    substitute of a line not yet judged doesn't count: that line may keep it or lose it, and it is held to the limit
    when it is judged (Sol, #268)."""
    return sum(1 for line, sub in subs.items() if line != sku and line in judged and sub.substitute == drink)


def _shared(subs: dict, judged: set[str], sku: str, drink: str) -> str | None:
    """Why `drink` can't back `sku` as well, or None: it already backs `SUBSTITUTE_SHARE_MAX` other lines."""
    n = _backs(subs, judged, sku, drink)
    if n < SUBSTITUTE_SHARE_MAX:
        return None
    return f"{drink} already backs {n} other lines, the most one drink may ({SUBSTITUTE_SHARE_MAX})"


def _stored_problem(row: sourcing.Option | None, had: fill.Substitute, since: datetime, visit: date,
                    now: datetime) -> str | None:
    """Why a stored substitute can't be kept as it is, or None: its row's price must be checked, fresh and at a
    store whose cutoff hasn't passed, as a new one's would."""
    if row is None:
        return f"{had.substitute} has no checked primary price"
    if row.checked_at <= since:
        return f"its price was checked {_when(row.checked_at)}, before {_when(since)}"
    if price_search.past_cutoff(row.store, visit, now):
        return f"{row.store} is past its cutoff for the {visit:%a %d %b} stocking"
    if row.expected_cents > row.max_cents:
        return f"{_usd(row.expected_cents)} a pack, above its {_usd(row.max_cents)} max"
    return None


def _substitute_row(rows: dict, sub: fill.Substitute | None) -> sourcing.Option | None:
    """A stored substitute as the row it buys from: its drink's primary, held to its max."""
    row = rows.get((sub.substitute, "primary")) if sub is not None else None
    if row is None or row.expected_cents is None:
        return None
    return replace(row, rank="alternate", max_cents=min(row.max_cents, sub.max_cents))


def _substitute_candidates(p: plan_rounds.Purchase, rows: dict, checked: plan_rounds.Round, now: datetime,
                           since: datetime, visit: date) -> list[tuple[sourcing.Option, int]]:
    """The plan's other drinks that could stand in for `p`: a checked primary row looked up since `since`, at a
    store whose cutoff for `visit` hasn't passed. Each with the most per pack that keeps its packs within the pick's
    most-we-pay for `p`. Cheapest per unit first."""
    found = []
    for other in sorted({s.sku for s in checked.slots.values() if s.sku and s.sku != p.sku}):
        row = rows.get((other, "primary"))
        if row is None or row.expected_cents is None or row.checked_at <= since or row.stock == "out_of_stock":
            continue
        if price_search.past_cutoff(row.store, visit, now):
            continue
        packs = planner.packs_for(max(p.units_loaded, 1), row.units_per_pack)
        if packs > planner.MAX_PACKS:
            continue
        most = min(row.max_cents, p.most_cents // packs, planner.MAX_PRICE_PER_PACK_CENTS)
        found.append((row, most))
    found.sort(key=lambda f: (Fraction(f[0].expected_cents, f[0].units_per_pack),
                              price_search.STORE_ORDER.index(f[0].store), f[0].sku))
    return found


def write(conn: psycopg.Connection, result: Result, by: str, now: datetime | None = None) -> list[str]:
    """Store every changed substitute in one write. Refused (nothing written) when the fill's most-we-pay after them
    is over the cap or under the floor, or when the pick or any row of the plan's drinks changed since `backups`
    read them: the trials were run on those."""
    if not by.strip():
        raise ValueError("--write needs --by NAME")
    changed = [ln for ln in result.lines if ln.changed]
    over = []
    if result.after.max_cents > FILL_CAP_CENTS:
        over.append(f"the fill's most-we-pay after these backups is {_usd(result.after.max_cents)}, over the "
                    f"{_usd(FILL_CAP_CENTS)} cap: fix the plan's own lines first")
    if START_CENTS - result.after.max_cents < result.floor_cents:
        over.append(f"the fill's most-we-pay after these backups is {_usd(result.after.max_cents)}, leaving under the "
                    f"{_usd(result.floor_cents)} floor of the {_usd(START_CENTS)} opening")
    if over and changed:
        raise Refused([Refusal(OVER_LIMIT, why) for why in over])
    arguments = {"by": by.strip(), "plan_id": result.picked.id, "label": result.picked.label,
                 "alternates": [{"sku": ln.sku, "action": ln.action, "drop_substitute": ln.drop_sub,
                                 **({"buys": ln.after.sku, "store": ln.after.store,
                                     "units_per_pack": ln.after.units_per_pack, "price_cents": ln.after.expected_cents,
                                     "max_cents": ln.after.max_cents} if ln.after is not None else {})}
                                for ln in changed]}
    said: list[str] = []

    def action(conn: psycopg.Connection) -> price_search.Recorded:
        # The pick, then every row of the plan's drinks, as the trials saw them. `sourcing.set_option` takes the
        # same SKU locks, so a `sourcing set` waits for this write, or this write sees what it stored.
        conn.execute("lock table first_fill_plans in share mode")
        if fill._picked_row(conn) != result.picked.row:
            raise Refused([Refusal(CHANGED, "the picked plan changed since it was read; run it again")])
        conn.execute("lock table fill_substitutes in share row exclusive mode")
        if fill.substitutes(conn, result.picked.id) != result.subs_read:
            raise Refused([Refusal(CHANGED, "the plan's substitutes changed since they were read; run it again")])
        skus = {p.sku for p in result.picked.round.purchases}
        sourcing.lock_skus(conn, skus)
        # The listed drinks' rows, against the very rows the trials used; a delisted drink has no line.
        for sku in sorted(sourcing.in_catalog(conn, sorted(skus))):
            for rank in sourcing.RANKS:
                if sourcing.locked_row(conn, sku, rank) != result.read.get((sku, rank)):
                    raise Refused([Refusal(CHANGED, f"{sku}'s {rank} changed since it was read; run it again")])
        at = now or conn.execute("select now()").fetchone()[0]
        for ln in changed:
            if ln.drop_sub:
                conn.execute("delete from fill_substitutes where plan_id = %s and sku = %s",
                             (result.picked.id, ln.sku))
                if ln.action == "removed":
                    said.append(f"{ln.sku}: its stored substitute removed")
            if ln.action != "substitute":
                continue                            # a kept substitute stays as stored (Sol, #265)
            row = ln.after
            conn.execute(
                "insert into fill_substitutes (plan_id, sku, substitute_sku, max_cents, set_by, set_at)"
                " values (%s, %s, %s, %s, %s, %s) on conflict (plan_id, sku) do update set"
                " substitute_sku = excluded.substitute_sku, max_cents = excluded.max_cents,"
                " set_by = excluded.set_by, set_at = excluded.set_at",
                (result.picked.id, ln.sku, row.sku, row.max_cents, by.strip(), at))
            said.append(f"{ln.sku}: substitute {row.sku}, {sourcing.describe(row)}")
        return price_search.Recorded(success=True, message="; ".join(said) or "nothing to change")

    if changed:
        run_write(conn, TOOL, arguments, action)
    return said


# --- Output --------------------------------------------------------------------------------

def render(r: Result, wrote: bool) -> str:
    pick = r.picked
    out = [f"Backups for plan #{pick.id} (round {pick.label}), the {r.visit:%a %d %b} stocking, from prices looked "
           f"up since {_when(r.since)}."]
    out.append("Written." if wrote else "Dry run: nothing written. To store them: python -m vending.alternates "
                                        "--write --by NAME")
    header = ("SKU", "Primary", "Substitute now", "After")
    rows = [header]
    for ln in r.lines:
        rows.append((ln.sku, _option(ln.primary), _option(ln.before, ln.sku),
                     "removed" if ln.action == "removed" else
                     "same" if not ln.changed and ln.after is ln.before else
                     f"{ln.action}: {_option(ln.after, ln.sku)}" if ln.changed else "none"))
    widths = [max(len(row[i]) for row in rows) for i in range(len(header))]
    out += ["", *("  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in rows)]
    changes = [ln for ln in r.lines if ln.changed]
    if changes:
        out += ["", f"Changes ({len(changes)}):", *(f"- {ln.sku}: {ln.action}, {ln.why}" for ln in changes)]
    left = [ln for ln in r.lines if ln.action in ("none", "removed")]
    if left:
        out += ["", f"Left without a backup ({len(left)}):", *(f"- {ln.sku}: {ln.why}" for ln in left)]
    if pooled_left := [ln.sku for ln in left if ln.sku in r.pooled]:
        out += ["", f"Pooled lines left without a backup ({len(pooled_left)}): {', '.join(pooled_left)}"]
    n = len(r.lines)
    subs = sum(1 for ln in r.lines if ln.substitutes)
    out += ["", f"Backups after: {subs} a substitute drink. Backups are other drinks only: the bridge refuses the "
                "same drink at another store (alternate_same_as_primary), so the fill never sends one.",
            f"Lines with a backup: {r.with_backup('now')} of {n} now, {r.with_backup('after')} of {n} after "
                "(substitutes the fill takes without pick_deviation).",
            f"Fill most-we-pay: {_usd(r.before.max_cents)} now, {_usd(r.after.max_cents)} after; cap "
            f"{_usd(FILL_CAP_CENTS)}. Cap room after: {_usd(FILL_CAP_CENTS - r.after.max_cents)}."]
    return "\n".join(out)


def _option(o: sourcing.Option | None, line: str | None = None) -> str:
    """A row as text; prefixed with its drink when it is a substitute for `line`."""
    if o is None:
        return "none"
    price = _usd(o.expected_cents) if o.expected_cents is not None else "no price"
    named = f"{o.sku} " if line is not None and o.sku != line else ""
    return f"{named}{o.store} {o.units_per_pack}-pack {price} (max {_usd(o.max_cents)})"


def _usd(cents: int) -> str:
    return plan_rounds.format_cents(cents)


def _when(at: datetime) -> str:
    return f"{at.astimezone(EASTERN):%a %d %b %H:%M} ET"


def main(argv: list[str] | None = None, *, bridge: Callable[[], Bridge] = Bridge,
         connect: Callable[[], psycopg.Connection] = db.connect, now: datetime | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m vending.alternates", description=__doc__.split("\n")[0])
    parser.add_argument("--write", action="store_true", help="store the substitutes; without it, a dry run")
    parser.add_argument("--by", help="your name, for the log (required with --write)")
    parser.add_argument("--max-age", type=float, default=DEFAULT_MAX_AGE_HOURS, metavar="HOURS",
                        help=f"use substitute prices checked in the last HOURS (default {DEFAULT_MAX_AGE_HOURS}, "
                             f"at most {MOST_MAX_AGE_HOURS})")
    parser.add_argument("--visit", type=date.fromisoformat, default=fill.DAY_ONE_VISIT,
                        help=f"the stocking day, for the store cutoffs (default {fill.DAY_ONE_VISIT})")
    args = parser.parse_args(argv)
    if args.write and not (args.by and args.by.strip()):
        parser.error("--write needs --by NAME")
    if not 0 < args.max_age <= MOST_MAX_AGE_HOURS:
        parser.error(f"--max-age must be above 0 and at most {MOST_MAX_AGE_HOURS} hours")
    try:
        with connect() as conn:
            result = backups(conn, bridge(), now, timedelta(hours=args.max_age), args.visit)
            wrote = False
            if args.write:
                try:
                    write(conn, result, args.by, now)
                except Refused as refused:
                    print(render(result, False), file=sys.stderr)
                    print(f"Refused; nothing was written ({len(refused.refusals)}):", file=sys.stderr)
                    for x in refused.refusals:
                        print(f"- {x.code}: {x.message}", file=sys.stderr)
                    return 1
                wrote = True
            print(render(result, wrote))
            return 0
    except (NoPlan, fill.NoPick, plan_rounds.RoundError, slots.SlotsNotRecorded, settings.SettingsError,
            ValueError) as error:
        print(error, file=sys.stderr)
        return 2
    except psycopg.Error as error:
        print(f"{type(error).__name__}: {str(error).strip().splitlines()[0]}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
