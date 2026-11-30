"""Links and numbers exactly as the bridge reads them (#270, third review). The bridge is FastAPI: a choice's `url` is
pydantic's `HttpUrl`, which normalises a space to %20 and rejects a non-numeric port. Our check must never be
stricter than the bridge, and the preview must send the same normalised link as the submit, so a hash from the
preview never meets a local refusal at the send."""

from dataclasses import replace
from datetime import timedelta
from urllib.parse import quote

import pytest

from tests.test_backup_drink import SPRITE_BACKUP, warned, with_backup
from tests.test_planner import (
    COKE, CONFIG, EMPTY_17, PICKLE, SPRITE, TUESDAY, codes, current, desired, line, pickle_17,
)
from vending import purchase_schema as ps
from vending.planner import DesiredSlot, PurchaseOption, SlotState, Sourcing, plan_restock

CHOICE = {"sku": "COKE20", "store": "Walmart", "packs": 1, "units_per_pack": 12, "max_price_per_pack": "13.00",
          "sale_price": "2.50", "change_product": False}

LINKS = [
    ("https://www.walmart.com/ip/coke 12 pack/123", True),            # a space in the path: sent as %20
    ("https://www.walmart.com:abc/ip/123", False),                     # a port that isn't a number
    ("https://www.walmart.com:8443/ip/123", True),
    ("https://bücher.example/ip/1", True),                             # a unicode host: sent as punycode
    ("https://www.amazon.com/dp/B0TEST?th=1&x=a|b&y=[1]", True),      # |, [ and ] in the query
    ("https://www.amazon.com/Coca-Cola-Original-Bottles-Pack/dp/B004I405P4/ref=sr_1_3?crid=2X&keywords="
     + "coca+cola+20+oz" * 40 + "&qid=1700000000&sr=8-3", True),      # a long Amazon-style link
    ("https://www.amazon.com/dp/" + "A" * 2100, False),               # over 2,083 characters
    ("https://www.amazon.com/dp/" + "%41" * 680, True),                # long, but under the limit as sent
    ("www.walmart.com/ip/123", False),                                 # no scheme
    ("ftp://www.walmart.com/ip/123", False),                           # not http(s)
    ("https://", False),                                               # no host
    ("https://exa mple.com/", False),                                  # a space in the host
]


IDS = [f"{i}-{'takes' if takes else 'refuses'}" for i, (_, takes) in enumerate(LINKS)]


@pytest.mark.parametrize("url, takes", LINKS, ids=IDS)
def test_the_link_rule_is_the_bridges(url, takes):
    assert (ps.bridge_url(url)[1] is None) == takes
    assert (ps.choice_problems(dict(CHOICE, url=url)) == []) == takes


@pytest.mark.parametrize("url, takes", LINKS, ids=IDS)
def test_a_pydantic_model_of_the_bridges_choice_agrees(url, takes):
    """An independent check: the bridge's `PurchaseChoice` rebuilt as a pydantic model, as FastAPI would hold it."""
    pydantic = pytest.importorskip("pydantic")
    from typing import Literal

    from pydantic import BaseModel, ConfigDict, Field, HttpUrl

    class PurchaseChoice(BaseModel):
        model_config = ConfigDict(extra="forbid")
        sku: str = Field(min_length=1, max_length=64)
        store: Literal["Walmart", "Costco", "Amazon", "BJs"]
        packs: int = Field(ge=1, le=20)
        units_per_pack: int = Field(ge=1, le=60)
        pack_description: str | None = Field(None, min_length=1, max_length=100)
        max_price_per_pack: float | str
        url: HttpUrl | None = None
        sale_price: float | str
        change_product: bool = False

    try:
        PurchaseChoice.model_validate(dict(CHOICE, url=url))
        theirs = True
    except pydantic.ValidationError:
        theirs = False
    assert theirs == takes == (ps.choice_problems(dict(CHOICE, url=url)) == [])


LONG_ACCENTED = "https://www.walmart.com/ip/" + "é" * 350      # 377 characters; 2,127 percent-encoded


def test_a_long_accented_link_is_sent_as_given_when_its_canonical_form_is_too_long():
    """Fourth review: the raw link passes `HttpUrl`, but its percent-encoded form is 2,127 characters, and the
    previous head refused the primary for it (`bad_sourcing`, no hash). The wire string is decided once: the
    canonical form when it fits, else the link as given, which the bridge takes."""
    assert len(LONG_ACCENTED) == 377 and len(ps.canonical_url(LONG_ACCENTED)) == 2127
    assert ps.bridge_url(LONG_ACCENTED) == (LONG_ACCENTED, None)
    assert ps.choice_problems(dict(CHOICE, url=LONG_ACCENTED)) == []
    given = Sourcing(PICKLE, PurchaseOption("Walmart", 12, "29.99", url=LONG_ACCENTED))
    plans = [plan_restock(current(slots=EMPTY_17), desired(pickle_17(), sourcing=[given]), CONFIG, TUESDAY)
             for _ in range(2)]
    assert all(p.ok for p in plans) and plans[0].plan_hash == plans[1].plan_hash
    assert plans[0].request()["lines"][0]["primary"]["url"] == LONG_ACCENTED
    assert ps.problems(plans[0].request()) == []


def test_a_whole_valued_number_is_an_integer_and_a_fraction_or_boolean_is_not():
    """Third review: OpenAPI 3.1 (JSON Schema) counts 1.0 as an integer."""
    assert ps.choice_problems(dict(CHOICE, packs=1.0, units_per_pack=12.0)) == []
    assert any("packs" in p for p in ps.choice_problems(dict(CHOICE, packs=1.5)))
    assert any("packs" in p for p in ps.choice_problems(dict(CHOICE, packs=True)))


# --- The planner (pure) ----------------------------------------------------------------------------------------

def test_a_backup_link_with_a_port_that_isnt_a_number_is_dropped():
    bad = replace(SPRITE_BACKUP, url="https://www.walmart.com:abc/ip/1")
    p = plan_restock(current(slots=EMPTY_17), desired(with_backup(pickle_17(), bad)), CONFIG, TUESDAY)
    assert codes(p) == [] and line(p, "17").purchase.alternate is None
    assert warned(p, "17", "invalid port")


def test_a_primary_link_is_sent_as_the_bridge_normalises_it():
    spaced = Sourcing(PICKLE, PurchaseOption("Walmart", 12, "29.99", url="https://www.walmart.com/ip/pickle potion/7"))
    p = plan_restock(current(slots=EMPTY_17), desired(pickle_17(), sourcing=[spaced]), CONFIG, TUESDAY)
    assert p.ok and p.plan_hash
    assert p.request()["lines"][0]["primary"]["url"] == "https://www.walmart.com/ip/pickle%20potion/7"
    assert ps.problems(p.request()) == []


def test_a_primary_link_the_bridge_rejects_is_refused_at_the_preview():
    bad = Sourcing(PICKLE, PurchaseOption("Walmart", 12, "29.99", url="https://www.walmart.com:abc/ip/7"))
    p = plan_restock(current(slots=EMPTY_17), desired(pickle_17(), sourcing=[bad]), CONFIG, TUESDAY)
    assert codes(p) == ["bad_sourcing"] and p.plan_hash is None
    assert "url isn't a link the bridge takes" in p.refusals[0].message


DEAR = replace(SPRITE_BACKUP, max_price_per_pack="30.00", expected_price_per_pack="25.00")
CHEAP_PICKLE = Sourcing(PICKLE, PurchaseOption("BJs", 12, "15.00", expected_price_per_pack="14.00"))
CHEAP_COKE = Sourcing(COKE, PurchaseOption("BJs", 12, "15.00", expected_price_per_pack="14.00"))


def test_a_backup_the_order_cant_afford_takes_no_share_from_one_it_can():
    """Third review: an over-budget backup used one of the drink's two shares before the budget check, so an
    affordable one after it was dropped too. $105.00 spendable, the $53.00 floor: three $15.00 lines leave $60.00;
    the $30.00 backup on slot 17 would leave $45.00, and each $6.00 one on 18 and 25 still fits."""
    empty = {s: SlotState(s, None, None, 0, None) for s in ("17", "18", "25")}
    slots = [with_backup(DesiredSlot("17", product=PICKLE, sale_price="3.00", fill_to=6), DEAR),
             with_backup(DesiredSlot("18", product=PICKLE, sale_price="3.00", fill_to=6)),
             with_backup(DesiredSlot("25", product=PICKLE, sale_price="3.00", fill_to=6))]
    p = plan_restock(current(slots=empty, balance=10500), desired(*slots, sourcing=[CHEAP_PICKLE]), CONFIG, TUESDAY)
    assert p.ok, p.refusals
    assert [line(p, s).purchase.alternate is not None for s in ("17", "18", "25")] == [False, True, True]
    assert warned(p, "17", "over what it may spend") and not warned(p, "25", "already backs")


def test_the_wildcards_backup_the_order_cant_afford_doesnt_block_another_slots():
    empty = {s: SlotState(s, None, None, 0, None) for s in ("17", "18")}
    slots = [with_backup(DesiredSlot("17", product=PICKLE, sale_price="3.00", fill_to=6), DEAR),
             with_backup(DesiredSlot("18", product=COKE, sale_price="3.00", fill_to=6))]
    p = plan_restock(current(slots=empty, balance=9000), desired(*slots, sourcing=[CHEAP_PICKLE, CHEAP_COKE]),
                     replace(CONFIG, wildcard_slot="17"), TUESDAY)
    assert p.ok, p.refusals
    assert line(p, "17").purchase.alternate is None and line(p, "18").purchase.alternate.sku == SPRITE
    assert warned(p, "17", "over what it may spend")


# --- The agent's preview and submit, the fake bridge, and the sourcing check (database) ------------------------

psycopg = pytest.importorskip("psycopg")

from tests.test_desired_state import (NOW, desired as agent_desired, fake, ready, restock_15,  # noqa: E402,F401
                                      stocked, table_row)
from tests.test_server import call, db  # noqa: E402,F401  (db is a fixture)
from vending import ledger, sourcing  # noqa: E402


@pytest.fixture(autouse=True)
def monday(monkeypatch):
    monkeypatch.setattr(ledger, "db_now", lambda conn: NOW)


def test_a_primary_link_with_a_space_previews_and_submits_the_same_body(db, fake):  # noqa: F811
    """Third review: a primary link with a space got a preview hash, then was refused locally at the submit."""
    ready(db, capacity=15)
    stocked(db)
    table_row(db, fake, url="https://www.costco.com/coca cola 12.product.1.html")
    desired = agent_desired(restock_15(fill_to=15)).model_dump()
    previewed = call("preview_desired_state", {"desired": desired}).structuredContent
    assert previewed["success"] and previewed["plan_hash"], previewed
    reply = call("submit_desired_state", {"desired": desired, "expected_plan_hash": previewed["plan_hash"]}
                 ).structuredContent
    assert reply["success"], reply
    [posted] = fake.posts
    assert posted["lines"] == [ln["api"] for ln in previewed["lines"]]
    assert posted["lines"][0]["primary"]["url"] == "https://www.costco.com/coca%20cola%2012.product.1.html"


def test_the_sourcing_check_reads_every_row_and_says_what_the_bridge_would_do(db, schema_url, monkeypatch,  # noqa: F811
                                                                           capsys, fake):
    url, schema = schema_url
    table_row(db, fake, url="https://www.costco.com/coca cola.product.1.html")
    sourcing.set_option(db, sourcing.Option(
        sku="PICKLE", rank="primary", store="Walmart", units_per_pack=12, expected_cents=900, max_cents=1000,
        url="https://www.walmart.com:abc/ip/1", pack_description=None, checked_at=NOW - timedelta(days=1),
        checked_by="test"), NOW)
    monkeypatch.setenv("DATABASE_URL", f"{url}?options={quote(f'-c search_path={schema}')}")
    assert ps.main(["sourcing"]) == 1
    out = capsys.readouterr().out
    assert "REFUSED PICKLE primary Walmart 12-pack: url isn't a link the bridge takes (Input should be a valid URL, " \
           "invalid port number)" in out
    assert "SENT AS COKE20 primary Costco 12-pack: " in out and "coca%20cola" in out
    assert "2 rows: 1 the bridge takes (1 sent normalised), 1 refused." in out
