"""The bridge's purchase-request body (`PurchaseRequestCreate`), checked before anything is sent.

The bridge checks a body against its OpenAPI schema (`docs/bridge-openapi-2026-11-20.json`) and refuses one that
doesn't fit, and a second refusal in a day locks submissions until midnight (#270). So every body is checked here
first, as JSON, against the same rules: `body_problems` for a whole body (the submit and the bridge client, before
the attempt is saved and before any byte is written) and `choice_problems` for one choice (the planner, to drop a
backup that wouldn't fit). The rules are encoded here, not read from the JSON file, which isn't in the container
image; `tests/test_purchase_schema.py` checks them against the file.

On top of the schema, the bridge's own line check `alternate_same_as_primary`: a line's alternate must be another
product (SKU) than its primary (`same_sku_alternates`).

**Links.** The schema's `url` (`format: uri`, at most 2,083 characters) is pydantic's `HttpUrl`: the bridge is
FastAPI. This check must never be stricter than the bridge, so it uses the same parser (pydantic is already in the
image: `mcp`, `anthropic` and the tool schemas use it). `bridge_url` gives the link as `HttpUrl` normalises it (a
space becomes `%20`, a unicode host punycode, a bare host gets its `/`). The planner sends that normalised form, so
the preview, its hash and the submit carry the same link, and refuses (a primary) or drops (a backup) only a link
`HttpUrl` rejects: no host, a scheme other than http(s), a bad port, or over 2,083 characters as sent.

Check the live sourcing table's rows, read only:

    python -m vending.purchase_schema sourcing
"""

from __future__ import annotations

import json
import sys
from decimal import Decimal, InvalidOperation

from pydantic import HttpUrl, TypeAdapter, ValidationError

STORES = ("Walmart", "Costco", "Amazon", "BJs")
MAX_LINES = 40
MAX_NOTE = 500
MAX_SLOT = 8
MAX_SKU = 64
MAX_PACKS = 20
MAX_UNITS_PER_PACK = 60
MAX_PACK_DESCRIPTION = 100
MAX_URL = 2083
MAX_BACK_STOCK_UNITS = 200
MAX_PRICE_PER_PACK = Decimal(200)
MAX_SALE_PRICE = Decimal(10)

REQUEST_KEYS = {"off_cycle", "note", "lines"}
PURCHASE_LINE_KEYS = {"slot", "source", "primary", "alternate"}
BACK_STOCK_LINE_KEYS = {"slot", "source", "load"}
CHOICE_KEYS = {"sku", "store", "packs", "units_per_pack", "pack_description", "max_price_per_pack", "url",
               "sale_price", "change_product"}
CHOICE_REQUIRED = {"sku", "store", "packs", "units_per_pack", "max_price_per_pack", "sale_price"}
LOAD_KEYS = {"sku", "units", "sale_price", "change_product"}
LOAD_REQUIRED = {"sku", "units", "sale_price"}

# Our codes for a body we don't send.
SAME_SKU_ALTERNATE = "same_sku_alternate"
INVALID_BODY = "purchase_body_invalid"

_HTTP_URL = TypeAdapter(HttpUrl)


def canonical_url(url: str) -> str | None:
    """The link as the bridge's `HttpUrl` writes it (lower-case host, a space as %20), or None if it rejects it. The
    one form two spellings of a link share: receipt pricing compares links this way (`vending.receipt_prices`)."""
    try:
        return str(_HTTP_URL.validate_python(url))
    except ValidationError:
        return None


def bridge_url(url: str) -> tuple[str | None, str | None]:
    """The string to send for a link, decided once: (the wire string, None), or (None, why the bridge rejects it).

    The canonical form (`canonical_url`) when it passes `HttpUrl` itself, length included; else the link as given,
    which passed: percent-encoding can push a long link with accented characters over the 2,083 characters the raw
    one fits in (fourth review). Refused only when the bridge rejects the link as given. Pure, so the preview and the
    submit pick the same string and the hash holds."""
    try:
        normal = str(_HTTP_URL.validate_python(url))
    except ValidationError as error:
        return None, error.errors()[0]["msg"]
    try:
        _HTTP_URL.validate_python(normal)
    except ValidationError:
        return url, None
    return normal, None


def as_json(body: object) -> tuple[object, str | None]:
    """`body` as the bridge would read it: encoded and decoded, as the client sends it (a tuple becomes a list).
    (None, why) when it can't be encoded."""
    try:
        return json.loads(json.dumps(body, allow_nan=False)), None
    except (TypeError, ValueError) as error:
        return None, f"the body isn't JSON ({type(error).__name__})"


def problems(body: object) -> list[tuple[str, str]]:
    """Every reason not to send `body`, each (code, message): `INVALID_BODY` for the schema, `SAME_SKU_ALTERNATE`
    for a line whose alternate is its primary's product. [] when it may be sent."""
    data, why = as_json(body)
    if why is not None:
        return [(INVALID_BODY, why)]
    found = [(INVALID_BODY, p) for p in body_problems(data)]
    found += [(SAME_SKU_ALTERNATE, p) for p in same_sku_alternates(data)]
    return found


def body_problems(data: object) -> list[str]:
    """Where a decoded JSON body breaks `PurchaseRequestCreate`. [] if it fits."""
    if not isinstance(data, dict):
        return ["the body isn't a JSON object"]
    found = _keys(data, REQUEST_KEYS, {"off_cycle", "lines"}, "the body")
    if "off_cycle" in data and not isinstance(data["off_cycle"], bool):
        found.append("off_cycle isn't true or false")
    note = data.get("note")
    if note is not None and not (isinstance(note, str) and len(note) <= MAX_NOTE):
        found.append(f"note isn't text of at most {MAX_NOTE} characters")
    lines = data.get("lines")
    if "lines" in data and not (isinstance(lines, list) and 1 <= len(lines) <= MAX_LINES):
        found.append(f"lines isn't a list of 1 to {MAX_LINES} lines")
        lines = lines if isinstance(lines, list) else []
    for i, line in enumerate(lines or []):
        found += [f"line {i}: {p}" for p in line_problems(line)]
    return found


def line_problems(line: object) -> list[str]:
    if not isinstance(line, dict):
        return ["isn't an object"]
    source = line.get("source")
    if source == "purchase":
        found = _keys(line, PURCHASE_LINE_KEYS, {"slot", "source", "primary"}, "the line")
        found += [f"primary: {p}" for p in choice_problems(line.get("primary"))]
        if line.get("alternate") is not None:
            found += [f"alternate: {p}" for p in choice_problems(line["alternate"])]
    elif source == "back_stock":
        found = _keys(line, BACK_STOCK_LINE_KEYS, {"slot", "source", "load"}, "the line")
        found += [f"load: {p}" for p in load_problems(line.get("load"))]
    else:
        return [f"source is {source!r}, not purchase or back_stock"]
    if not _text(line.get("slot"), 1, MAX_SLOT):
        found.append(f"slot isn't text of 1 to {MAX_SLOT} characters")
    return found


def choice_problems(choice: object) -> list[str]:
    """Where one `PurchaseChoice` (a line's primary or alternate) breaks the schema. [] if it fits."""
    if not isinstance(choice, dict):
        return ["isn't an object"]
    found = _keys(choice, CHOICE_KEYS, CHOICE_REQUIRED, "the choice")
    if "sku" in choice and not _text(choice["sku"], 1, MAX_SKU):
        found.append(f"sku isn't text of 1 to {MAX_SKU} characters")
    if "store" in choice and choice["store"] not in STORES:
        found.append(f"store {choice['store']!r} isn't one of {', '.join(STORES)}")
    if "packs" in choice and not _integer(choice["packs"], 1, MAX_PACKS):
        found.append(f"packs isn't a whole number from 1 to {MAX_PACKS}")
    if "units_per_pack" in choice and not _integer(choice["units_per_pack"], 1, MAX_UNITS_PER_PACK):
        found.append(f"units_per_pack isn't a whole number from 1 to {MAX_UNITS_PER_PACK}")
    description = choice.get("pack_description")
    if description is not None and not _text(description, 1, MAX_PACK_DESCRIPTION):
        found.append(f"pack_description isn't text of 1 to {MAX_PACK_DESCRIPTION} characters")
    if "max_price_per_pack" in choice and not _money(choice["max_price_per_pack"], MAX_PRICE_PER_PACK):
        found.append(f"max_price_per_pack isn't an amount above 0 and at most {MAX_PRICE_PER_PACK}")
    url = choice.get("url")
    if url is not None:
        why = "it isn't text" if not isinstance(url, str) else bridge_url(url)[1]
        if why is not None:
            found.append(f"url isn't a link the bridge takes ({why})")
    if "sale_price" in choice and not _money(choice["sale_price"], MAX_SALE_PRICE):
        found.append(f"sale_price isn't an amount above 0 and at most {MAX_SALE_PRICE}")
    if "change_product" in choice and not isinstance(choice["change_product"], bool):
        found.append("change_product isn't true or false")
    return found


def load_problems(load: object) -> list[str]:
    if not isinstance(load, dict):
        return ["isn't an object"]
    found = _keys(load, LOAD_KEYS, LOAD_REQUIRED, "the load")
    if "sku" in load and not _text(load["sku"], 1, MAX_SKU):
        found.append(f"sku isn't text of 1 to {MAX_SKU} characters")
    if "units" in load and not _integer(load["units"], 1, MAX_BACK_STOCK_UNITS):
        found.append(f"units isn't a whole number from 1 to {MAX_BACK_STOCK_UNITS}")
    if "sale_price" in load and not _money(load["sale_price"], MAX_SALE_PRICE):
        found.append(f"sale_price isn't an amount above 0 and at most {MAX_SALE_PRICE}")
    if "change_product" in load and not isinstance(load["change_product"], bool):
        found.append("change_product isn't true or false")
    return found


def same_sku_alternates(data: object) -> list[str]:
    """Each line whose alternate carries its primary's own SKU, in words; [] if none. The bridge refuses those
    (`alternate_same_as_primary`); the planner drops one (`planner.ALTERNATE_SAME_SKU_DROPPED`)."""
    lines = data.get("lines") if isinstance(data, dict) else None
    found = []
    for i, line in enumerate(lines if isinstance(lines, list) else []):
        primary = line.get("primary") if isinstance(line, dict) else None
        alternate = line.get("alternate") if isinstance(line, dict) else None
        if isinstance(primary, dict) and isinstance(alternate, dict) and alternate.get("sku") == primary.get("sku"):
            found.append(f"line {i} (slot {line.get('slot')}): its alternate is {primary.get('sku')}, the primary's "
                         "own product")
    return found


def _keys(obj: dict, allowed: set[str], required: set[str], what: str) -> list[str]:
    found = []
    if extra := sorted(set(obj) - allowed):
        found.append(f"{what} has fields the bridge doesn't take ({', '.join(map(str, extra))})")
    if missing := sorted(required - set(obj)):
        found.append(f"{what} lacks {', '.join(missing)}")
    return found


def _text(value: object, least: int, most: int) -> bool:
    return isinstance(value, str) and least <= len(value) <= most


def _integer(value: object, least: int, most: int) -> bool:
    """A whole number in range. JSON Schema counts a whole-valued number (`1.0`) as an integer; a fraction or a
    boolean is not one."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return (isinstance(value, int) or value.is_integer()) and least <= value <= most


def _money(value: object, most: Decimal) -> bool:
    """A number above 0 and at most `most`, as a JSON number or a string of one (the schema takes either)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        return False
    return amount.is_finite() and Decimal(0) < amount <= most


def check_sourcing(rows) -> tuple[list[str], int, int]:
    """Each sourcing row as a choice the request would carry (one pack, a placeholder sale price), checked as
    `choice_problems` checks one: (a line per row that is refused or sent normalised, refused, normalised)."""
    said, refused, normalised = [], 0, 0
    for o in rows:
        choice = {"sku": o.sku, "store": o.store, "packs": 1, "units_per_pack": o.units_per_pack,
                  "max_price_per_pack": f"{o.max_cents / 100:.2f}", "sale_price": "1.00", "change_product": False}
        if o.url is not None:
            choice["url"] = o.url
        if o.pack_description is not None:
            choice["pack_description"] = o.pack_description
        name = f"{o.sku} {o.rank} {o.store} {o.units_per_pack}-pack"
        if found := choice_problems(choice):
            refused += 1
            said.append(f"REFUSED {name}: " + "; ".join(found))
        elif o.url is not None and (normal := bridge_url(o.url)[0]) != o.url:
            normalised += 1
            said.append(f"SENT AS {name}: {o.url!r} -> {normal!r}")
    return said, refused, normalised


def main(argv: list[str] | None = None) -> int:
    """`sourcing`: check every row of the sourcing table, in a read-only transaction. Exit 1 if any is refused."""
    args = sys.argv[1:] if argv is None else argv
    if args != ["sourcing"]:
        print("usage: python -m vending.purchase_schema sourcing", file=sys.stderr)
        return 2
    import psycopg

    from vending import db, settings, sourcing
    url = settings.require("DATABASE_URL", "Set DATABASE_URL to the database to check.")
    with psycopg.connect(url, autocommit=True, connect_timeout=db.CONNECT_TIMEOUT,
                         options=db.session_options(url, "-c default_transaction_read_only=on")) as conn:
        with conn.transaction():
            conn.execute("set transaction read only")
            if conn.execute("show transaction_read_only").fetchone()[0] != "on":
                print("the transaction isn't read only, so nothing was read", file=sys.stderr)
                return 2
            rows = sourcing.options(conn)
    said, refused, normalised = check_sourcing(rows)
    print("\n".join(said))
    print(f"{len(rows)} rows: {len(rows) - refused} the bridge takes ({normalised} sent normalised), "
          f"{refused} refused.")
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
