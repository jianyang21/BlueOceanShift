"""
Recording a sale from a message ("Suganya 5 hamam soap vaangunanga for 150"):

    propose(msg, text, principal, business_id) -> the "Reply YES" question (or what's missing)
    confirm(text, principal, pending)          -> saves it on YES; None if the message is about something else

Saved exactly like a sale bill from a photo: a `sales` row and its `sale_items`, so the inventory workflow's
trigger takes the items out of stock and its stock warnings fire. Never invents a quantity, price or name:
numbers must be in the message; a missing amount uses the shop's own list price (and says so).
"""
from __future__ import annotations

import os
import re
import uuid
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional
from zoneinfo import ZoneInfo

from db import get_conn
from rbac import Permission, Principal, authorize
from workflows.finance.handler import rupees
from workflows.shop.models import SaleLine, ShopMessage
from workflows.shop.stock import SIZE, find_items, items, size_of
from workflows.team import state
from workflows.team.members import is_no, is_yes

TZ = ZoneInfo(os.getenv("ALERT_TZ", "Asia/Kolkata"))
EXAMPLE = 'e.g. "Suganya 5 hamam soap for 150"'
PAYMENT_TEXT = {"cash": "paid in cash", "upi": "paid by UPI", "card": "paid by card", "khata": "on credit (khata)"}


UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                    "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if i > 1}
WORD_NUMBER = re.compile(rf"\b(?:({'|'.join(TENS)})(?:[\s-]+({'|'.join(UNITS)}))?|({'|'.join(UNITS)}))\b", re.I)
EXTRA_WORDS = {"a dozen": 12, "dozen": 12, "half": 0.5}


def _spoken(m: re.Match) -> str:
    tens, unit, alone = (g.lower() if g else None for g in m.groups())
    return str(TENS[tens] + UNITS.get(unit, 0)) if tens else str(UNITS[alone])


def numbers_in(text: str) -> set[Decimal]:
    """Every number written in the message. Voice notes come back with small numbers as words ("five Hamam
    soaps", "twenty five"), so those count too; anything else the LLM returns is not in the message."""
    text = re.sub(r"(?<=\d),(?=\d)", "", text)  # "1,200" and "1,02,500" are one number, not "1" and "200"
    found = {Decimal(n) for n in re.findall(r"\d+(?:\.\d+)?", text)}
    found |= {Decimal(_spoken(m)) for m in WORD_NUMBER.finditer(text)}
    found |= {Decimal(str(v)) for w, v in EXTRA_WORDS.items() if re.search(rf"\b{w}\b", text, re.I)}
    return found


def _num(x: float | None, written: set[Decimal]) -> Optional[Decimal]:
    """The model's number, only if it's written in the message."""
    if x is None:
        return None
    d = Decimal(str(x)).normalize()
    return d if d in {w.normalize() for w in written} else None


def _qty_text(q: Decimal, unit: Optional[str]) -> str:
    return f"{q.normalize():f} {unit or ''}".strip()


def _customer(business_id: str, name: Optional[str]) -> Optional[dict]:
    """The shop's customer with this name, if exactly one matches (full name, then first name)."""
    if not name:
        return None
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT customer_id, name FROM customers WHERE merchant_id = %(b)s
                 AND (lower(name) = lower(%(n)s) OR lower(split_part(name, ' ', 1)) = lower(%(n)s))""",
            {"b": business_id, "n": name.strip()}).fetchall()
    return rows[0] if len(rows) == 1 else None


def written_size(ln: SaleLine, text: Optional[str], written: set[Decimal]) -> Optional[tuple[tuple, str]]:
    """The pack size or measure the user wrote for this line ("1 liter"): from the LLM's size field, the item, or
    (one-line sales) the whole message, and only if its number is in the message. ((unit, amount), as written)."""
    for source in (ln.size, ln.item, text):
        m = SIZE.search(source or "")
        if m and Decimal(m.group(1)).normalize() in {w.normalize() for w in written}:
            return size_of(m.group(0)), m.group(0)
    return None


def by_size(business_id: str, skus: list[str], size: tuple[tuple, str], item_text: str) -> tuple[list[str], Optional[str]]:
    """Keep the products of the size the user wrote. Products with no size in their name (loose items sold by
    the kg) are kept too: there "2 kg" is the quantity. If every candidate is a different pack size, the sale is
    not proposed: the reply says which packs there are (never swap "1 liter" for a 200ml pack)."""
    (want, shown), rows = size, items(business_id, skus)
    same = [r["sku"] for r in rows if size_of(r["name"]) == want]
    if same:
        return same, None
    loose = [r["sku"] for r in rows if size_of(r["name"]) is None]
    if loose:
        return loose, None
    names = ", ".join(r["name"] for r in rows[:6])
    return [], (f'You said {shown} of "{item_text}", but your products are: {names}. Send the sale again with the '
                f'pack you sold and how many, like "2 {rows[0]["name"]}".')


def qty_from_size(row: dict, size: tuple[str, Decimal]) -> Optional[Decimal]:
    """No count, only a measure: "2 kg toor dal" = 2 kg of a loose item; "aavin ghee 200ml" = one 200ml pack.
    None when the measure doesn't fit how the item is sold (then we ask how many)."""
    kind, amount = size
    if size_of(row["name"]) == size:
        return Decimal(1)
    if size_of(row["name"]) is not None:
        return None
    unit = (row["unit"] or "").lower()
    base = {"kg": ("g", 1000), "kgs": ("g", 1000), "g": ("g", 1), "gm": ("g", 1), "l": ("ml", 1000),
            "ltr": ("ml", 1000), "litre": ("ml", 1000), "liter": ("ml", 1000), "ml": ("ml", 1)}.get(unit)
    if base is None or base[0] != kind:
        return None
    return (amount / base[1]).normalize()


def propose(msg: ShopMessage, text: str, principal: Principal, business_id: str) -> str:
    if not msg.lines:
        return msg.clarification or f"What was sold? Please send it like this, {EXAMPLE}."
    written = numbers_in(text)
    lines = []
    for ln in msg.lines:
        item_text = SIZE.sub("", ln.item).strip() or ln.item
        skus = find_items(business_id, item_text)
        if not skus:
            return f'I couldn\'t find "{ln.item}" in your products. Send the sale again with the name as you sell it.'
        size = written_size(ln, text if len(msg.lines) == 1 else None, written)
        if size:
            skus, wrong = by_size(business_id, skus, size, item_text)
            if wrong:
                return wrong
        if len(skus) > 1:
            options = ", ".join(f"{r['name']} ({r['sku']})" for r in items(business_id, skus)[:6])
            return f'Which "{ln.item}"? {options}. Send the sale again with the full name or the code.'
        row = items(business_id, skus)[0]
        qty = _num(ln.qty, written)
        if qty is None and size:
            qty = qty_from_size(row, size[0])
        if qty is None:
            return f'How many {ln.item}? Please send the sale again with the quantity, {EXAMPLE}.'
        lines.append({"sku": row["sku"], "name": row["name"], "unit": row["unit"], "qty": qty,
                      "amount": _num(ln.amount, written), "list_price": row["sell_price"],
                      "in_stock": row["qty_on_hand"]})

    total = _num(msg.total, written)
    if len(lines) == 1 and lines[0]["amount"] is None:
        lines[0]["amount"] = total
    priced_from_list = []
    for ln in lines:
        if ln["amount"] is None:
            if ln["list_price"] is None:
                return f"How much was the {ln['name']}? Please send the sale again with the amount, {EXAMPLE}."
            ln["amount"] = (Decimal(ln["list_price"]) * ln["qty"]).quantize(Decimal("0.01"))
            priced_from_list.append(ln["name"])
    if total is not None and len(lines) > 1 and sum(ln["amount"] for ln in lines) != total:
        # the customer paid `total` for everything: share it across the lines by their value
        scale = total / sum(ln["amount"] for ln in lines)
        for ln in lines:
            ln["amount"] = (ln["amount"] * scale).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        lines[-1]["amount"] += total - sum(ln["amount"] for ln in lines)
    total = sum(ln["amount"] for ln in lines)

    customer = _customer(business_id, msg.customer)
    payment = msg.payment or "cash"
    if payment == "khata" and customer is None:
        return ("A credit (khata) sale needs a customer from your customer list. Send it again with their name "
                "as saved, or say how it was paid.")

    decision = authorize(principal.phone, Permission.INVENTORY_WRITE, business_id=business_id)  # audited
    if not decision:
        return decision.reason

    parts = []
    for ln in lines:
        part = f"{_qty_text(ln['qty'], ln['unit'])} {ln['name']} = {rupees(ln['amount'])}"
        if ln["list_price"] is not None and ln["name"] not in priced_from_list:
            part += f" (your list price: {rupees(ln['list_price'])} each)"
        parts.append(part)
    who = customer["name"] if customer else (msg.customer or "A customer")
    notes = []
    if priced_from_list:
        notes.append(f"No amount was given for {', '.join(priced_from_list)}, so your list price is used.")
    if msg.customer and not customer:
        notes.append(f"{msg.customer} isn't in your customer list, so the sale is saved without a customer name.")
    for ln in lines:
        if ln["in_stock"] is not None and ln["qty"] > ln["in_stock"]:
            notes.append(f"Stock shows only {_qty_text(Decimal(ln['in_stock']), ln['unit'])} of {ln['name']}; "
                         "it will go to 0.")
    pending = {"business_id": business_id, "customer_id": customer["customer_id"] if customer else None,
               "payment": payment, "total": str(total),
               "lines": [{"sku": ln["sku"], "name": ln["name"], "unit": ln["unit"], "qty": str(ln["qty"]),
                          "amount": str(ln["amount"])} for ln in lines]}
    if not state.put("sale", principal.phone, pending):
        return "Sorry, I couldn't hold that sale for confirmation just now. Please send it again in a minute."
    return "\n".join([f"Record this sale? {who}: " + "; ".join(parts) + f". Total {rupees(total)}, "
                      f"{PAYMENT_TEXT[payment]}.", *notes, "Reply YES to save it."])


def _save(p: dict, principal: Principal) -> str:
    from workflows.inventory import stock_alerts  # stock warnings, same as for a bill photo

    sale_id = f"WA-T{uuid.uuid4().hex[:10]}"
    ts = datetime.now(TZ).replace(tzinfo=None)    # sales.ts is a local time without zone, like the bill flow
    skus = [ln["sku"] for ln in p["lines"]]
    with stock_alerts.watch(p["business_id"], skus), get_conn() as conn:
        emp = conn.execute("SELECT employee_id FROM employees WHERE employee_id = %s", (principal.user_id,)).fetchone()
        conn.execute(
            """INSERT INTO sales (sale_id, merchant_id, ts, customer_id, employee_id, payment_mode, total,
                                  item_count, status)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'completed')""",
            (sale_id, p["business_id"], ts, p["customer_id"], emp["employee_id"] if emp else None, p["payment"],
             Decimal(p["total"]), len(p["lines"])))
        for n, ln in enumerate(p["lines"], 1):
            qty, amount = Decimal(ln["qty"]), Decimal(ln["amount"])
            conn.execute(  # the inventory workflow's trigger takes this out of stock
                """INSERT INTO sale_items (sale_id, line_no, sku, qty, unit_price, amount)
                   VALUES (%s, %s, %s, %s, %s, %s)""",
                (sale_id, n, ln["sku"], qty, (amount / qty).quantize(Decimal("0.01")), amount))
        if p["payment"] == "khata":
            last = conn.execute(
                """SELECT balance_after FROM khata_entries WHERE merchant_id = %s AND customer_id = %s
                   ORDER BY ts DESC LIMIT 1""", (p["business_id"], p["customer_id"])).fetchone()
            conn.execute(
                """INSERT INTO khata_entries (entry_id, merchant_id, customer_id, ts, type, amount, sale_id, method,
                                              balance_after)
                   VALUES (%s, %s, %s, %s, 'credit_sale', %s, %s, 'whatsapp', %s)""",
                (f"{sale_id}-K", p["business_id"], p["customer_id"], ts, Decimal(p["total"]), sale_id,
                 (last["balance_after"] if last else 0) + Decimal(p["total"])))
    return sale_id


def confirm(text: str, principal: Principal, pending: dict) -> Optional[str]:
    if is_no(text):
        return "OK, not saved."
    if not is_yes(text):
        return None
    decision = authorize(principal.phone, Permission.INVENTORY_WRITE, business_id=pending["business_id"])
    if not decision:
        return decision.reason
    _save(pending, principal)
    left = items(pending["business_id"], [ln["sku"] for ln in pending["lines"]])
    stock = "; ".join(f"{r['name']} {_qty_text(Decimal(r['qty_on_hand']), r['unit'])}" for r in left
                      if r["qty_on_hand"] is not None)
    return f"Saved: {rupees(Decimal(pending['total']))} sale." + (f" Stock now: {stock}." if stock else "")
