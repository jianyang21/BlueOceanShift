"""
Stock questions, answered from the inventory workflow's tables (products, inventory) with fixed queries.
Read-only: this module never changes stock. Items are matched with the inventory workflow's own matcher
(workflows.inventory.bill_flow.resolve_item), so "poondu", "garlic" and "K023" all work the same way here.
"""
from __future__ import annotations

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


def price(business_id: str, item_text: str) -> str:
    skus = find_items(business_id, item_text)
    if not skus:
        return f'I couldn\'t find "{item_text}" in your products.'
    rows = items(business_id, skus)

    def one(r: dict) -> str:
        sell = rupees(r["sell_price"]) if r["sell_price"] is not None else "no price set"
        cost = f", cost {rupees(r['landed_cost'])}" if r["landed_cost"] is not None else ""
        return f"{r['name']}: {sell} per {r['unit'] or 'unit'}{cost}"

    return one(rows[0]) + "." if len(rows) == 1 else "Prices:\n" + "\n".join(f"- {one(r)}" for r in rows)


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
