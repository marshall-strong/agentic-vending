"""#270: the bridge refuses a purchase line whose alternate is the same product (SKU) as its primary, even at another
store (`422 invalid_lines`, `alternate_same_as_primary`), and a second refusal in one day locks submissions until
midnight. So nothing we send carries one. The planner, which builds the lines for the fill and the agent alike,
drops such an alternate before any bridge call and says why (`alternate_same_sku_dropped`); the preview shows it;
the fill sends a stored substitute instead; `vending.alternates` writes only substitutes (other drinks)."""

from datetime import datetime, timedelta

import pytest

from tests.test_planner import (
    CONFIG, EMPTY_17, MTDEW, PICKLE, TABLE, TUESDAY, current, desired, floor_of, line, pickle_17, plan, restock_15,
)
from vending.planner import ALTERNATE_SAME_SKU_DROPPED, ON_HAND, PurchaseOption, Sourcing, plan_restock


def dropped(p) -> list[str]:
    return [w for w in p.warnings if w.startswith(ALTERNATE_SAME_SKU_DROPPED)]


def no_same_sku_alternate(body: dict) -> bool:
    return all(ln.get("alternate") is None or ln["alternate"]["sku"] != ln["primary"]["sku"]
               for ln in body["lines"] if ln["source"] == "purchase")


# --- The planner (pure): the one guard, shared by the fill and the agent ----------------------------------------

def test_a_same_drink_table_alternate_is_dropped_and_said_not_sent():
    """The sourcing table's alternate is by design the same SKU at another store (its key is SKU and rank)."""
    p = plan(restock_15())
    assert p.ok, p.refusals
    assert line(p, "15").purchase.alternate is None
    [body] = p.request()["lines"]
    assert "alternate" not in body and no_same_sku_alternate(p.request())
    [said] = dropped(p)
    assert "slot 15" in said and MTDEW in said and "Amazon" in said and "alternate_same_as_primary" in said
    # Never bought, so it is no cost of the slot's.
    assert [part.source.split(",")[0] for part in floor_of(p, "15").parts if part.source != ON_HAND] == [
        "primary BJs 24-pack"]
    assert "Amazon" not in p.directive


def test_the_agents_own_same_drink_alternate_is_dropped_not_refused():
    given = Sourcing(PICKLE, TABLE[2].primary, PurchaseOption("BJs", 12, "29.99"))
    p = plan(pickle_17(), sourcing=[given])
    assert p.ok, p.refusals
    assert no_same_sku_alternate(p.request()) and "alternate" not in p.request()["lines"][0]
    assert len(dropped(p)) == 1 and "BJs" in dropped(p)[0]


def test_an_alternate_naming_the_lines_own_sku_is_dropped_not_refused():
    own = PurchaseOption("Walmart", 12, "29.99", sku=PICKLE)
    table = tuple(Sourcing(s.product, s.primary, own) if s.product == PICKLE else s for s in TABLE)
    p = plan(pickle_17(), table=table)
    assert p.ok, p.refusals
    assert no_same_sku_alternate(p.request()) and len(dropped(p)) == 1


def test_a_primary_naming_another_product_is_refused_so_no_body_carries_b_over_b():
    """Review of #273: product A with primary.sku B and alternate.sku B passed and sent B/B."""
    b = PurchaseOption("Walmart", 12, "29.99", sku=MTDEW)
    p = plan(pickle_17(), sourcing=[Sourcing(PICKLE, b, b)], slots=EMPTY_17)
    assert "bad_sourcing" in [r.code for r in p.refusals]
    assert any("another product than the line's" in r.message for r in p.refusals)


def test_a_pooled_line_drops_it_too():
    from dataclasses import replace
    from tests.test_planner import DesiredSlot
    p = plan_restock(current(), replace(desired(
        restock_15(), DesiredSlot("16", product=MTDEW, sale_price="2.50", fill_to=6)), pool=True), CONFIG, TUESDAY)
    assert p.ok, p.refusals
    assert no_same_sku_alternate(p.request()) and line(p, "15").purchase.alternate is None
    assert len(dropped(p)) == 1


def test_a_different_product_substitute_is_kept_and_says_nothing():
    from tests.test_substitutes import EMPTY_17, SUB, with_alternate
    p = plan_restock(current(table=with_alternate(PICKLE, SUB), slots=EMPTY_17), desired(pickle_17()), CONFIG,
                     TUESDAY)
    assert p.ok and dropped(p) == []
    assert line(p, "17").to_api()["alternate"]["sku"] != PICKLE


# --- The simulated bridge refuses what the real one refuses ------------------------------------------------------

def test_the_simulated_bridge_refuses_the_same_sku_at_another_store():
    from vending.bridge import BridgeAnswered
    from vending.replay.cases import CASE_SLOTS
    from vending.simulate.bridge import SimBridge
    from vending.simulate.world import EASTERN, Machine
    m = Machine.empty(CASE_SLOTS)
    b = SimBridge(m, lambda: datetime(2026, 12, 3, 12, tzinfo=EASTERN))
    sku = "REDBULL-ORIGINAL-8_4CAN"
    choice = {"sku": sku, "store": "Amazon", "url": "https://www.amazon.com/dp/B003PFPFIE", "packs": 1,
              "units_per_pack": 24, "max_price_per_pack": "40.50", "sale_price": "4.50", "change_product": True}
    other_store = {**choice, "store": "Walmart", "url": None, "units_per_pack": 12, "max_price_per_pack": "25.00"}
    other_store.pop("url")
    with pytest.raises(BridgeAnswered) as refused:
        b.post("/api/v1/purchase-requests", {"lines": [
            {"slot": CASE_SLOTS[0], "source": "purchase", "primary": choice, "alternate": other_store}]})
    assert refused.value.status == 422 and "alternate_same_as_primary" in refused.value.detail


# --- The agent's preview and submit, and the fill (database) -----------------------------------------------------

psycopg = pytest.importorskip("psycopg")

from tests.conftest import open_in  # noqa: E402
from tests.test_alternates import lookup  # noqa: E402
from tests.test_desired_state import NOW as AGENT_NOW, desired as agent_desired, fake, ready, restock_15 as coke_15, \
    stocked, table_row  # noqa: E402,F401  (fake is a fixture)
from tests.test_server import call, db  # noqa: E402,F401  (db is a fixture)
from tests.test_substitutes import lone_line, preview as fill_preview, seed, substitute  # noqa: E402
from tests.test_fill import NOW, option  # noqa: E402
from vending import alternates, fill, ledger, sourcing  # noqa: E402
from vending.tools.preview import preview_desired_state  # noqa: E402


def walmart_alternate(conn, checked=AGENT_NOW - timedelta(days=1), **over):
    sourcing.set_option(conn, sourcing.Option(**{**dict(
        sku="COKE20", rank="alternate", store="Walmart", units_per_pack=12, expected_cents=1199, max_cents=1400,
        url=None, pack_description=None, checked_at=checked, checked_by="agent-search"), **over}), AGENT_NOW)


def test_the_agents_preview_says_the_tables_alternate_is_dropped(db, fake):  # noqa: F811
    ready(db, capacity=15)
    stocked(db)
    table_row(db, fake)
    walmart_alternate(db)
    reply = preview_desired_state(db, agent_desired(coke_15(fill_to=15)), fake.client(), AGENT_NOW)
    assert reply.ok
    assert "alternate" not in reply.lines[0].api
    assert any(w.startswith(ALTERNATE_SAME_SKU_DROPPED) and "Walmart" in w for w in reply.warnings)


def test_the_agents_submit_never_sends_the_tables_same_drink_alternate(db, fake, monkeypatch):  # noqa: F811
    """Submitted with the preview's hash, as the agent does: the body posted is the one the preview showed."""
    monkeypatch.setattr(ledger, "db_now", lambda conn: AGENT_NOW)
    ready(db, capacity=15)
    stocked(db)
    table_row(db, fake)
    walmart_alternate(db)
    desired = agent_desired(coke_15(fill_to=15)).model_dump()
    previewed = call("preview_desired_state", {"desired": desired}).structuredContent
    assert previewed["plan_hash"]
    reply = call("submit_desired_state", {"desired": desired, "expected_plan_hash": previewed["plan_hash"]}
                 ).structuredContent
    assert reply["success"], reply
    [posted] = fake.posts
    assert posted["lines"] == [ln["api"] for ln in previewed["lines"]]
    assert no_same_sku_alternate(posted) and "alternate" not in posted["lines"][0]
    assert any(w.startswith(ALTERNATE_SAME_SKU_DROPPED) for w in reply["warnings"])
    assert reply["warnings"] == previewed["warnings"]
    # The action log keeps the reply, its warnings included.
    [(logged,)] = db.execute("select result::text from action_log where tool = 'submit_desired_state'").fetchall()
    assert ALTERNATE_SAME_SKU_DROPPED in logged


def test_the_fill_drops_the_same_drink_alternate_and_its_preview_says_so(db, fake, schema_url, capsys):  # noqa: F811
    seed(db, fake)
    sourcing.set_option(db, option("COKE20", "alternate", store="Walmart", expected_cents=1199, max_cents=1300), NOW)
    assert fill.main([], bridge=fake.client, connect=lambda: open_in(*schema_url), now=NOW) == 0
    out = capsys.readouterr().out
    assert ALTERNATE_SAME_SKU_DROPPED in out
    p = fill_preview(schema_url, fake)
    assert p.ok and "alternate" not in lone_line(p)
    assert fill.main(["--submit", "--hash", p.approval, "--by", "Test Submitter"], bridge=fake.client,
                     connect=lambda: open_in(*schema_url), now=NOW) == 0
    [posted] = fake.posts
    assert no_same_sku_alternate(posted)


def test_an_unchecked_or_stale_same_drink_alternate_no_longer_refuses_the_fill(db, fake, schema_url):  # noqa: F811
    """It is never sent, so its price is nobody's business."""
    seed(db, fake)
    sourcing.set_option(db, option("COKE20", "alternate", store="Walmart", expected_cents=None, max_cents=1300), NOW)
    assert fill_preview(schema_url, fake).ok
    sourcing.set_option(db, option("COKE20", "alternate", store="Walmart",
                                   checked_at=NOW - timedelta(days=9)), NOW)
    assert fill_preview(schema_url, fake).ok


def test_the_fill_sends_a_stored_substitute_even_when_a_same_drink_alternate_is_stored(  # noqa: F811
        db, fake, schema_url):
    plan_id = seed(db, fake)
    sourcing.set_option(db, option("COKE20", "alternate", store="Walmart", expected_cents=1199, max_cents=1300), NOW)
    substitute(db, plan_id, "COKE20", "PICKLE", 1000)
    p = fill_preview(schema_url, fake)
    assert p.ok and lone_line(p)["alternate"]["sku"] == "PICKLE"
    assert not any(w.startswith(ALTERNATE_SAME_SKU_DROPPED) for w in p.warnings)
    assert fill.main(["--submit", "--hash", p.approval, "--by", "Test Submitter"], bridge=fake.client,
                     connect=lambda: open_in(*schema_url), now=NOW) == 0
    [posted] = fake.posts
    assert posted == p.plan.request()


def test_a_masked_substitute_over_its_stored_cap_is_dropped_not_refused(db, fake, schema_url):  # noqa: F811
    """Review of #273: a substitute stored under a same-drink row ($9.25 cap) wakes up once that row is never sent.
    Its drink was checked again at $9.50, under its own $10.00 max but over the stored cap. The fill used to refuse
    whole (bad_sourcing); now the backup is dropped, the same way in the preview and the submit."""
    plan_id = seed(db, fake)
    sourcing.set_option(db, option("COKE20", "alternate", store="Walmart", expected_cents=1199, max_cents=1300), NOW)
    substitute(db, plan_id, "COKE20", "PICKLE", 925)
    sourcing.set_option(db, option("PICKLE", store="Walmart", units_per_pack=12, expected_cents=950, max_cents=1000,
                                   url=None, checked_at=NOW - timedelta(hours=1)), NOW)
    p = fill_preview(schema_url, fake)
    assert p.ok, p.refusals
    assert "alternate" not in lone_line(p)
    [said] = [w for w in p.warnings if w.startswith("alternate_dropped: ")]
    assert "PICKLE" in said and "over its max of $9.25" in said
    assert fill.main(["--submit", "--hash", p.approval, "--by", "Test Submitter"], bridge=fake.client,
                     connect=lambda: open_in(*schema_url), now=NOW) == 0
    [posted] = fake.posts
    assert posted == p.plan.request()
    [(logged,)] = db.execute("select result::text from action_log where tool = 'fill.submit'").fetchall()
    assert said.split(": ", 1)[1][:40] in logged


# --- The last seam: the bridge client and the submit check the exact body ------------------------------------

CHOICE = {"sku": "COKE20", "store": "Costco", "packs": 1, "units_per_pack": 12, "max_price_per_pack": "13.00",
          "sale_price": "2.50", "change_product": False}
SAME = {"off_cycle": False, "lines": [{"slot": "15", "source": "purchase", "primary": CHOICE,
                                        "alternate": dict(CHOICE, store="Walmart")}]}


@pytest.mark.parametrize("send", ["post", "post_answer"])
def test_the_bridge_client_never_sends_a_same_sku_alternate(db, fake, send):  # noqa: F811
    from vending.bridge import SAME_SKU_ALTERNATE, BridgeRefusedLocally
    with pytest.raises(BridgeRefusedLocally) as refused:
        getattr(fake.client(), send)("/api/v1/purchase-requests", SAME)
    assert refused.value.code == SAME_SKU_ALTERNATE and "slot 15" in str(refused.value)
    assert fake.posts == []


@pytest.mark.parametrize("body, code", [
    ({"off_cycle": False, "lines": (SAME["lines"][0],)}, "same_sku_alternate"),
    ({"off_cycle": False, "lines": [{"slot": "15", "source": "purchase",
                                     "primary": dict(CHOICE, url="https://www.walmart.com/ip/" + "a" * 2100)}]},
     "purchase_body_invalid"),
])
def test_the_bridge_client_checks_the_body_as_it_would_send_it(db, fake, body, code):  # noqa: F811
    """Second review of #273: a tuple of lines skipped the same-SKU check; a primary off the schema was sent."""
    from vending.bridge import BridgeRefusedLocally
    for send in ("post", "post_answer"):
        with pytest.raises(BridgeRefusedLocally) as refused:
            getattr(fake.client(), send)("/api/v1/purchase-requests", body)
        assert refused.value.code == code
    assert fake.posts == []


def test_a_body_off_the_schema_is_refused_before_the_attempt_is_saved(db, fake, monkeypatch):  # noqa: F811
    from vending import planner
    monkeypatch.setattr(ledger, "db_now", lambda conn: AGENT_NOW)
    ready(db, capacity=15)
    stocked(db)
    table_row(db, fake)
    real = planner.Line.to_api

    def faulty(self):
        body = real(self)
        if body.get("source") == "purchase":
            body["primary"]["url"] = "https://www.costco.com/" + "a" * 2100
        return body
    monkeypatch.setattr(planner.Line, "to_api", faulty)
    reply = call("submit_desired_state", {"desired": agent_desired(coke_15(fill_to=15)).model_dump()}
                 ).structuredContent
    assert not reply["success"] and [r["code"] for r in reply["refusals"]] == ["purchase_body_invalid"]
    assert fake.posts == [] and db.execute("select count(*) from purchase_submissions").fetchone() == (0,)


def test_a_planner_fault_is_refused_before_the_attempt_is_saved(db, fake, monkeypatch):  # noqa: F811
    """If the planner ever emitted one, the submit refuses the exact body before saving the attempt or sending."""
    from vending import planner
    monkeypatch.setattr(ledger, "db_now", lambda conn: AGENT_NOW)
    ready(db, capacity=15)
    stocked(db)
    table_row(db, fake)
    real = planner.Line.to_api

    def faulty(self):
        body = real(self)
        if body.get("source") == "purchase":
            body["alternate"] = dict(body["primary"], store="Walmart")
        return body
    monkeypatch.setattr(planner.Line, "to_api", faulty)
    reply = call("submit_desired_state", {"desired": agent_desired(coke_15(fill_to=15)).model_dump()}
                 ).structuredContent
    assert not reply["success"] and [r["code"] for r in reply["refusals"]] == ["same_sku_alternate"]
    assert fake.posts == []
    assert db.execute("select count(*) from purchase_submissions").fetchone() == (0,)


def test_the_backup_step_never_writes_a_same_drink_alternate(db, fake, schema_url, capsys):  # noqa: F811
    """#255 preferred the same drink at another store; every such line was refused on 28 Nov."""
    seed(db, fake)
    lookup(db, "COKE20", "Walmart", 12, 1150)                     # a fresh, usable other-store price
    assert alternates.main(["--write", "--by", "Test Runner"], bridge=fake.client,
                           connect=lambda: open_in(*schema_url), now=NOW) == 0
    assert [o.rank for o in sourcing.options_for(db, ["COKE20"])] == ["primary"]
    assert db.execute("select sku, substitute_sku from fill_substitutes").fetchall() == [("COKE20", "PICKLE")]
    p = fill_preview(schema_url, fake)
    assert p.ok and lone_line(p)["alternate"]["sku"] == "PICKLE"


def test_the_backup_step_ignores_a_stored_same_drink_alternate(db, fake, schema_url, capsys):  # noqa: F811
    """A stored one is never sent, so it is no backup: the line still gets a substitute."""
    seed(db, fake)
    sourcing.set_option(db, option("COKE20", "alternate", store="Walmart", expected_cents=1199, max_cents=1300), NOW)
    assert alternates.main(["--write", "--by", "Test Runner"], bridge=fake.client,
                           connect=lambda: open_in(*schema_url), now=NOW) == 0
    assert db.execute("select sku, substitute_sku from fill_substitutes").fetchall() == [("COKE20", "PICKLE")]
