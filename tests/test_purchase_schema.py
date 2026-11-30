"""`vending.purchase_schema`: the bridge's purchase-request schema, encoded, and checked at the last seam before a
send (#270, second review). The rules must match the checked-in OpenAPI file; a body that breaks them, or a same-SKU
alternate in a tuple of lines, is never sent."""

import json
from pathlib import Path

import pytest

from vending import purchase_schema as ps

SPEC = json.loads((Path(__file__).resolve().parents[1] / "docs" / "bridge-openapi-2026-11-20.json")
                  .read_text(encoding="utf-8"))["components"]["schemas"]

CHOICE = {"sku": "COKE20", "store": "Costco", "packs": 1, "units_per_pack": 12, "max_price_per_pack": "13.00",
          "sale_price": "2.50", "change_product": False}
BODY = {"off_cycle": False, "lines": [{"slot": "15", "source": "purchase", "primary": CHOICE,
                                       "alternate": dict(CHOICE, sku="PICKLE", store="Walmart")},
                                      {"slot": "16", "source": "back_stock",
                                       "load": {"sku": "COKE20", "units": 4, "sale_price": "2.50"}}]}


def _string(prop: dict) -> dict:
    return next(o for o in prop.get("anyOf", [prop]) if o.get("type") == "string")


def test_the_rules_match_the_checked_in_openapi_file():
    choice, load = SPEC["PurchaseChoice"]["properties"], SPEC["BackStockChoice"]["properties"]
    assert set(choice) == ps.CHOICE_KEYS and set(SPEC["PurchaseChoice"]["required"]) == ps.CHOICE_REQUIRED
    assert set(load) == ps.LOAD_KEYS and set(SPEC["BackStockChoice"]["required"]) == ps.LOAD_REQUIRED
    assert set(SPEC["PurchaseLine"]["properties"]) == ps.PURCHASE_LINE_KEYS
    assert set(SPEC["BackStockLine"]["properties"]) == ps.BACK_STOCK_LINE_KEYS
    assert set(SPEC["PurchaseRequestCreate"]["properties"]) == ps.REQUEST_KEYS
    assert all(not SPEC[k]["additionalProperties"] for k in ("PurchaseChoice", "BackStockChoice", "PurchaseLine",
                                                              "BackStockLine", "PurchaseRequestCreate"))
    assert tuple(choice["store"]["enum"]) == ps.STORES
    assert (choice["sku"]["maxLength"], load["sku"]["maxLength"]) == (ps.MAX_SKU, ps.MAX_SKU)
    assert (choice["packs"]["maximum"], choice["units_per_pack"]["maximum"]) == (ps.MAX_PACKS, ps.MAX_UNITS_PER_PACK)
    assert load["units"]["maximum"] == ps.MAX_BACK_STOCK_UNITS
    assert _string(choice["pack_description"])["maxLength"] == ps.MAX_PACK_DESCRIPTION
    assert _string(choice["url"])["maxLength"] == ps.MAX_URL and _string(choice["url"])["format"] == "uri"
    assert choice["max_price_per_pack"]["anyOf"][0]["maximum"] == ps.MAX_PRICE_PER_PACK
    assert choice["sale_price"]["anyOf"][0]["maximum"] == ps.MAX_SALE_PRICE
    lines = SPEC["PurchaseRequestCreate"]["properties"]["lines"]
    assert (lines["minItems"], lines["maxItems"]) == (1, ps.MAX_LINES)
    assert _string(SPEC["PurchaseRequestCreate"]["properties"]["note"])["maxLength"] == ps.MAX_NOTE
    assert SPEC["PurchaseLine"]["properties"]["slot"]["maxLength"] == ps.MAX_SLOT


def test_a_good_body_passes():
    assert ps.problems(BODY) == []


@pytest.mark.parametrize("change, why", [
    (lambda b: b["lines"][0]["alternate"].update(url="https://www.walmart.com/ip/" + "a" * 2100), "url"),
    (lambda b: b["lines"][0]["alternate"].update(sku="X" * 65), "sku"),
    (lambda b: b["lines"][0]["primary"].update(url="https://www.walmart.com/ip/" + "a" * 2100), "url"),
    (lambda b: b["lines"][0]["primary"].update(store="Target"), "store"),
    (lambda b: b["lines"][0]["primary"].update(packs=21), "packs"),
    (lambda b: b["lines"][0]["primary"].update(packs=True), "packs"),
    (lambda b: b["lines"][0]["primary"].update(units_per_pack=0), "units_per_pack"),
    (lambda b: b["lines"][0]["primary"].update(max_price_per_pack="200.01"), "max_price_per_pack"),
    (lambda b: b["lines"][0]["primary"].update(sale_price="10.05"), "sale_price"),
    (lambda b: b["lines"][0]["primary"].update(pack_description=""), "pack_description"),
    (lambda b: b["lines"][0]["primary"].update(url="not a link"), "url"),
    (lambda b: b["lines"][0]["primary"].update(colour="red"), "fields the bridge doesn't take"),
    (lambda b: b["lines"][0]["primary"].pop("sale_price"), "lacks sale_price"),
    (lambda b: b["lines"][0].update(slot="123456789"), "slot"),
    (lambda b: b["lines"][1]["load"].update(units=201), "units"),
    (lambda b: b.update(note="n" * 501), "note"),
    (lambda b: b.update(lines=[]), "lines"),
    (lambda b: b.update(off_cycle="no"), "off_cycle"),
])
def test_a_body_off_the_schema_is_found(change, why):
    body = json.loads(json.dumps(BODY))
    change(body)
    found = ps.problems(body)
    assert found and all(code == ps.INVALID_BODY for code, _ in found) and any(why in m for _, m in found), found


def test_a_same_sku_alternate_is_found_even_in_a_tuple_of_lines():
    """Second review of #273: `lines` as a tuple skipped the check, and json.dumps sends it as an array."""
    line = dict(BODY["lines"][0], alternate=dict(CHOICE, store="Walmart"))
    for lines in ([line], (line,)):
        assert [code for code, _ in ps.problems({"off_cycle": False, "lines": lines})] == [ps.SAME_SKU_ALTERNATE]


def test_jsonschema_agrees_where_it_is_installed():
    """A cross-check against the OpenAPI file itself, by an independent validator (not a dependency)."""
    jsonschema = pytest.importorskip("jsonschema")
    schema = {"$ref": "#/components/schemas/PurchaseRequestCreate", "components": {"schemas": SPEC}}
    validator = jsonschema.Draft202012Validator(schema, format_checker=jsonschema.FormatChecker())
    cases = [BODY]
    for key, value in (("url", "https://www.walmart.com/ip/" + "a" * 2100), ("sku", "X" * 65), ("packs", 21),
                       ("store", "Target"), ("max_price_per_pack", 200.5)):
        body = json.loads(json.dumps(BODY))
        body["lines"][0]["alternate"][key] = value
        cases.append(body)
    for body in cases:
        ours = [m for code, m in ps.problems(body) if code == ps.INVALID_BODY]
        theirs = list(validator.iter_errors(body))
        assert bool(ours) == bool(theirs), (ours, [e.message for e in theirs])
