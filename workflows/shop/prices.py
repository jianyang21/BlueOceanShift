"""
Changing an item's selling price by message ("change price of coca cola to 100"):

    propose(msg, text, principal, business_id) -> the "Reply YES" question (or what's missing)
    confirm(text, principal, pending)          -> saves it on YES; None if the message is about something else

Only owners and managers (INVENTORY_PRICE, audited). The new price must be written in the message; the LLM
never picks it. Only products.sell_price changes, so the next sale told by message uses the new list price.
"""
from __future__ import annotations

from decimal import Decimal
from typing import Optional

from db import get_conn
from rbac import Permission, Principal, authorize
from workflows.finance.handler import rupees
from workflows.shop.models import ShopMessage
from workflows.shop.sales import _num, numbers_in
from workflows.shop.stock import find_items, items, margin, per
from workflows.team import state

EXAMPLE = 'e.g. "change Coca-Cola price to 45"'


def propose(msg: ShopMessage, text: str, principal: Principal, business_id: str) -> str:
    if not msg.item:
        return f"Which item's price should I change? Send it like this, {EXAMPLE}."
    new = _num(msg.new_price, numbers_in(text))
    if new is None or new <= 0:
        return f"What should the new price of {msg.item} be? Send it like this, {EXAMPLE}."
    skus = find_items(business_id, msg.item)
    if not skus:
        return f'I couldn\'t find "{msg.item}" in your products.'
    if len(skus) > 1:
        options = ", ".join(f"{r['name']} ({r['sku']})" for r in items(business_id, skus)[:6])
        return f'Which "{msg.item}"? {options}. Send it again with the full name or the code.'

    decision = authorize(principal.phone, Permission.INVENTORY_PRICE, business_id=business_id)  # audited
    if not decision:
        return decision.reason
    r = items(business_id, skus)[0]
    old = r["sell_price"]
    if old is not None and Decimal(old) == new:
        return f"{r['name']} already sells at {rupees(new)} {per(r['unit'])}."

    lines = [f"Change the selling price of {r['name']} from "
             f"{rupees(old) if old is not None else 'no price'} to {rupees(new)} {per(r['unit'])}?"]
    if r["landed_cost"] is not None:
        lines.append(f"You buy it at {rupees(r['landed_cost'])}, so that's {margin(new, r['landed_cost'])}.")
    pending = {"business_id": business_id, "sku": r["sku"], "name": r["name"], "unit": r["unit"],
               "old": None if old is None else str(old), "new": str(new)}
    if not state.put("price", principal.phone, pending):
        return "Sorry, I couldn't hold that change for confirmation just now. Please send it again in a minute."
    return "\n".join([*lines, "Reply YES to save it."])


def confirm(text: str, principal: Principal, pending: dict) -> Optional[str]:
    from workflows.team.members import is_no, is_yes

    if is_no(text):
        return "OK, the price is unchanged."
    if not is_yes(text):
        return None
    decision = authorize(principal.phone, Permission.INVENTORY_PRICE, business_id=pending["business_id"])
    if not decision:
        return decision.reason
    old = None if pending["old"] is None else Decimal(pending["old"])
    with get_conn() as conn:
        # Only if nobody changed it since we asked (the YES confirms the change we showed, from that price).
        done = conn.execute(
            """UPDATE products SET sell_price = %s
               WHERE merchant_id = %s AND sku = %s AND sell_price IS NOT DISTINCT FROM %s""",
            (Decimal(pending["new"]), pending["business_id"], pending["sku"], old)).rowcount
    if not done:
        return f"The price of {pending['name']} was changed by someone else in the meantime, so I didn't save it."
    return f"Saved: {pending['name']} now sells at {rupees(Decimal(pending['new']))} {per(pending['unit'])}."
