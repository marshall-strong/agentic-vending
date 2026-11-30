"""The bridge's purchase-request body (`PurchaseRequestCreate`), checked before anything is sent.

The bridge checks a body against its OpenAPI schema (`docs/bridge-openapi-2026-11-20.json`) and refuses one that
doesn't fit, and a second refusal in a day locks submissions until midnight (#270). So every body is checked here
first, as JSON, against the same rules: `body_problems` for a whole body (the submit and the bridge client, before
the attempt is saved and before any byte is written) and `choice_problems` for one choice (the planner, to drop a
backup that wouldn't fit). The rules are encoded here, not read from the JSON file, which isn't in the container
image; `tests/test_purchase_schema.py` checks them against the file.

On top of the schema, the bridge's own line check `alternate_same_as_primary`: a line's alternate must be another
product (SKU) than its primary (`same_sku_alternates`).

Standard library only.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit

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

_SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*\Z")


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
    if url is not None and not (_text(url, 1, MAX_URL) and _uri(url)):
        found.append(f"url isn't an absolute link of at most {MAX_URL} characters")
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
    return isinstance(value, int) and not isinstance(value, bool) and least <= value <= most


def _money(value: object, most: Decimal) -> bool:
    """A number above 0 and at most `most`, as a JSON number or a string of one (the schema takes either)."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return False
    try:
        amount = Decimal(str(value).strip())
    except InvalidOperation:
        return False
    return amount.is_finite() and Decimal(0) < amount <= most


def _uri(value: str) -> bool:
    """An absolute URI (`format: uri`): a scheme, and for http(s) a host; no spaces or control characters."""
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return False
    try:
        parts = urlsplit(value)
    except ValueError:
        return False
    if not _SCHEME.match(parts.scheme or ""):
        return False
    return bool(parts.netloc) if parts.scheme.lower() in ("http", "https") else True
