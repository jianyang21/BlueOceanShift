"""
Stock questions, answered from the inventory workflow's tables (products, inventory) with fixed queries.
Read-only: this module never changes stock (prices are changed by workflows/shop/prices.py, after a YES). Items are matched with the inventory workflow's own matcher
(workflows.inventory.bill_flow.resolve_item), so "poondu", "garlic" and "K023" all work the same way here.
"""
from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Optional

from db import get_conn
from workflows.finance.handler import rupees

MAX_LIST = 12

_ITEM_SQL = """
SELECT p.sku, p.name, p.tamil_name, coalesce(i.unit, p.unit) AS unit, p.sell_price, p.landed_cost,
       i.qty_on_hand, i.reorder_level, i.days_of_cover, i.nearest_expiry
FROM products p LEFT JOIN inventory i USING (merchant_id, sku)
WHERE p.merchant_id = %s AND p.sku = ANY(%s)
ORDER BY p.name
"""


def has_catalog(business_id: str) -> bool:
    """Does this business have a product list? (Only shops loaded with workflows.inventory.setup_db do.)"""
    with get_conn() as conn:
        if not conn.execute("SELECT to_regclass('public.products') IS NOT NULL AS ok").fetchone()["ok"]:
            return False
        return conn.execute("SELECT 1 FROM products WHERE merchant_id = %s LIMIT 1", (business_id,)).fetchone() is not None


def find_items(business_id: str, text: str) -> list[str]:
    """SKUs the text means. A product code wins; then products whose name contains every word (several = the
    caller asks which); only when no name contains the words, the inventory workflow's fuzzy matcher (it knows
    Tamil and Tanglish names like "poondu", but it is too sure for short words: "rice" -> Pori (Puffed Rice))."""
    from workflows.inventory.bill_flow import resolve_item  # the inventory workflow's matcher (needs its tables)

    words = [w.rstrip("s") if len(w) > 4 else w for w in text.lower().split() if len(w) > 2]  # "soaps" -> "soap"
    with get_conn() as conn:
        code = conn.execute("SELECT sku FROM products WHERE merchant_id = %s AND upper(sku) = upper(%s)",
                            (business_id, text.strip())).fetchone()
        if code:
            return [code["sku"]]
        rows = conn.execute(
            """SELECT sku FROM products WHERE merchant_id = %s
                 AND (SELECT bool_and(lower(name) LIKE '%%' || w || '%%' OR lower(coalesce(tamil_name, '')) LIKE
                      '%%' || w || '%%') FROM unnest(%s::text[]) AS w)
               ORDER BY name LIMIT %s""", (business_id, words, MAX_LIST)).fetchall() if words else []
    if rows:
        return [r["sku"] for r in rows]
    sku = resolve_item(text, business_id)
    return [sku] if sku else []


def items(business_id: str, skus: list[str]) -> list[dict]:
    with get_conn() as conn:
        return list(conn.execute(_ITEM_SQL, (business_id, skus)).fetchall())


def _qty(row: dict) -> str:
    q = row["qty_on_hand"]
    return "not tracked" if q is None else f"{Decimal(q).normalize():f} {row['unit'] or ''}".strip()


def _line(row: dict) -> str:
    q = row["qty_on_hand"]
    note = ""
    if q is not None and q <= 0:
        note = " (out of stock)"
    elif q is not None and row["reorder_level"] is not None and q < row["reorder_level"]:
        note = f" (low: reorder at {round(row['reorder_level'])})"  # stored with decimals (e.g. 14.79 pcs)
    return f"{row['name']}: {_qty(row)}{note}"


def item_stock(business_id: str, item_text: str) -> str:
    skus = find_items(business_id, item_text)
    if not skus:
        return f'I couldn\'t find "{item_text}" in your products.'
    rows = items(business_id, skus)
    if len(rows) == 1:
        r = rows[0]
        reply = _line(r) + "."
        if r["days_of_cover"] is not None and r["qty_on_hand"] and r["qty_on_hand"] > 0:
            reply += f" About {Decimal(r['days_of_cover']).normalize():f} days of sales left."
        if r["nearest_expiry"] and (r["nearest_expiry"] - date.today()).days <= 30:
            reply += f" Earliest expiry: {r['nearest_expiry']:%d %b}."
        return reply
    return f'Items matching "{item_text}":\n' + "\n".join(f"- {_line(r)}" for r in rows)


def low_stock(business_id: str, out_only: bool = False) -> str:
    where = "i.qty_on_hand <= 0" if out_only else "i.qty_on_hand < i.reorder_level"
    with get_conn() as conn:
        rows = conn.execute(
            f"""SELECT p.name, coalesce(i.unit, p.unit) AS unit, i.qty_on_hand, i.reorder_level
                FROM inventory i JOIN products p USING (merchant_id, sku)
                WHERE i.merchant_id = %s AND {where}
                ORDER BY i.qty_on_hand <= 0 DESC, i.qty_on_hand / NULLIF(i.reorder_level, 0), p.name""",
            (business_id,)).fetchall()
    if not rows:
        return "Nothing has run out." if out_only else "Nothing is running low. Every item is above its reorder level."
    head = f"{len(rows)} item(s) out of stock:" if out_only else f"{len(rows)} item(s) low or out of stock:"
    shown = [f"- {_line(r)}" for r in rows[:MAX_LIST]]
    more = [f"...and {len(rows) - MAX_LIST} more."] if len(rows) > MAX_LIST else []
    return "\n".join([head, *shown, *more])


def overview(business_id: str) -> str:
    with get_conn() as conn:
        r = conn.execute(
            """SELECT count(*) AS items,
                      count(*) FILTER (WHERE i.qty_on_hand <= 0) AS out,
                      count(*) FILTER (WHERE i.qty_on_hand > 0 AND i.qty_on_hand < i.reorder_level) AS low,
                      count(*) FILTER (WHERE i.nearest_expiry <= current_date + 30) AS expiring,
                      coalesce(sum(greatest(i.qty_on_hand, 0) * p.landed_cost), 0) AS value
               FROM inventory i JOIN products p USING (merchant_id, sku) WHERE i.merchant_id = %s""",
            (business_id,)).fetchone()
    if not r["items"]:
        return "No stock is tracked for your shop yet."
    return (f"Stock: {r['items']} items, worth about {rupees(r['value'])} at cost. {r['low']} running low, "
            f"{r['out']} out of stock, {r['expiring']} expiring within 30 days. "
            'Ask "what\'s running low?" or "how much toor dal is left?" for details.')


def per(unit: Optional[str]) -> str:
    """'a piece' / 'a kg': how an item is sold ("pcs" is the inventory data's word for pieces)."""
    return "a piece" if (unit or "").lower() in ("pcs", "pc", "piece", "pieces", "nos", "no") else f"a {unit or 'unit'}"


def margin(sell: Optional[Decimal], cost: Optional[Decimal]) -> str:
    if sell is None or cost is None:
        return ""
    m = Decimal(sell) - Decimal(cost)
    return "no margin" if m == 0 else f"{rupees(m)} margin" if m > 0 else f"{rupees(-m)} below cost"


def price_line(r: dict) -> str:
    """'Coca-Cola 750ml: you sell it at ₹40 a piece and buy it at ₹34 (₹6 margin)'"""
    sell, cost = r["sell_price"], r["landed_cost"]
    if sell is None and cost is None:
        return f"{r['name']}: no selling price or purchase cost recorded"
    if sell is None:
        return f"{r['name']}: no selling price set; you buy it at {rupees(cost)} {per(r['unit'])}"
    if cost is None:
        return f"{r['name']}: you sell it at {rupees(sell)} {per(r['unit'])} (no purchase cost recorded)"
    return (f"{r['name']}: you sell it at {rupees(sell)} {per(r['unit'])} and buy it at {rupees(cost)} "
            f"({margin(sell, cost)})")


def price(business_id: str, item_text: str) -> str:
    skus = find_items(business_id, item_text)
    if not skus:
        return f'I couldn\'t find "{item_text}" in your products.'
    rows = items(business_id, skus)
    if len(rows) == 1:
        return price_line(rows[0]) + "."
    return "Prices:\n" + "\n".join(f"- {price_line(r)}" for r in rows)


LIST_PAGE = 30  # lines per message: a WhatsApp message holds 4096 characters


def item_list(business_id: str, filter_text: Optional[str] = None, page: Optional[int] = None) -> str:
    """Every product (or those matching filter_text) with stock, selling price and purchase cost, a page at a time."""
    if filter_text:
        skus = find_items(business_id, filter_text)
        if not skus:
            return f'I couldn\'t find "{filter_text}" in your products.'
        rows = items(business_id, skus)
    else:
        with get_conn() as conn:
            rows = list(conn.execute(
                """SELECT p.name, coalesce(i.unit, p.unit) AS unit, p.sell_price, p.landed_cost, i.qty_on_hand
                   FROM products p LEFT JOIN inventory i USING (merchant_id, sku)
                   WHERE p.merchant_id = %s ORDER BY p.name""", (business_id,)).fetchall())
    if not rows:
        return "No products are listed for your shop yet."
    pages = (len(rows) + LIST_PAGE - 1) // LIST_PAGE
    page = min(max(page or 1, 1), pages)
    shown = rows[(page - 1) * LIST_PAGE: page * LIST_PAGE]

    def one(r: dict) -> str:
        sell = rupees(r["sell_price"]) if r["sell_price"] is not None else "-"
        cost = rupees(r["landed_cost"]) if r["landed_cost"] is not None else "-"
        return f"- {r['name']}: {_qty(r)} in stock, sell {sell}, buy {cost}"

    head = f"Your items ({len(rows)})" + (f', matching "{filter_text}"' if filter_text else "") \
        + ": stock, selling price, purchase cost" + (f" (page {page} of {pages})" if pages > 1 else "") + ":"
    tail = [f'Send "list items page {page + 1}" for the next {min(LIST_PAGE, len(rows) - page * LIST_PAGE)}.'] \
        if page < pages else []
    return "\n".join([head, *map(one, shown), *tail])


# Pack sizes in product names and messages: "Aavin Ghee 200ml", "Sunflower Oil 1L", "1 liter", "5 kg".
SIZE = re.compile(r"(\d+(?:\.\d+)?)\s*(ml|millilit\w*|l|lt|ltr|ltrs|litres?|liters?|lit|g|gm|gms|grams?|kg|kgs|"
                  r"kilos?|kilograms?)\b", re.I)


def size_of(text: Optional[str]) -> Optional[tuple[str, Decimal]]:
    """('ml', 1000) for '1 liter', ('g', 200) for '200g'; None if the text has no size."""
    m = SIZE.search(text or "")
    if not m:
        return None
    n, unit = Decimal(m.group(1)), m.group(2).lower()
    if unit.startswith(("ml", "milli")):
        return "ml", n.normalize()
    if unit.startswith("l"):
        return "ml", (n * 1000).normalize()
    if unit.startswith("k"):
        return "g", (n * 1000).normalize()
    return "g", n.normalize()


def answer(kind: str, business_id: str, item: Optional[str]) -> Optional[str]:
    """The reply for a stock question, or None if `kind` isn't one."""
    if kind in ("item_stock", "price") and not item:
        return "Which item? For example: \"how much toor dal is left?\""
    if kind == "item_stock":
        return item_stock(business_id, item)
    if kind == "price":
        return price(business_id, item)
    if kind in ("low_stock", "out_of_stock"):
        return low_stock(business_id, out_only=kind == "out_of_stock")
    if kind == "overview":
        return overview(business_id)
    return None
