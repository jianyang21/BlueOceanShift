"""
Shop chat: stock questions and sales reported by message, on the inventory workflow's data.

    handle(text, phone)                       Inventory-workflow messages ("how much rice is left?")
    confirm_pending(text, principal)          a sale waiting for YES (the agent graph's command step)
    handle_command(text, principal)           before the classifier: a sale waiting for YES, or a message that
                                              reports a sale ("Suganya 5 hamam soap vaangunanga for 150")
    answer_if_shop_question(text, phone)      for messages the classifier filed under Fallback

Only for shops with a product list (loaded by `python -m workflows.inventory.setup_db`). Stock questions need
INVENTORY_VIEW; recording a sale needs INVENTORY_WRITE (staff have both). The workflows/inventory package is
used, never changed: if it ever gets its own handle(), the server uses that instead.
"""
from __future__ import annotations

import re
from typing import Optional

from rbac import Permission, Principal, authorize, get_principal
from workflows.shop import sales, stock
from workflows.shop.extractor import extract_shop_message
from workflows.team import state

NO_CATALOG = "Stock tracking isn't set up for your shop yet."
HELP = ('I can answer stock questions like "how much toor dal is left?" or "what\'s running low?", and record a '
        'sale you tell me about, like "Suganya 5 hamam soap for 150".')
# A sale is told, not asked: a buy/sell word, a number, and no question mark. The LLM then decides for sure.
SALE_WORDS = re.compile(r"\b(bought|buy|buys|purchased|sold|vaang\w*|kuduth\w*|vith\w*)\b", re.I)


def looks_like_a_sale(text: str) -> bool:
    return bool(SALE_WORDS.search(text)) and bool(re.search(r"\d", text)) and "?" not in text


def _answer(text: str, principal: Principal, business_id: str) -> Optional[str]:
    msg = extract_shop_message(text)
    if msg.kind is None:
        return None
    if msg.kind == "record_sale":
        return sales.propose(msg, text, principal, business_id)
    decision = authorize(principal.phone, Permission.INVENTORY_VIEW, business_id=business_id)
    if not decision:
        return decision.reason
    return stock.answer(msg.kind, business_id, msg.item)


def handle(text: str, phone: str) -> str:
    principal = get_principal(phone)
    business_id = principal.acting_business_id() if principal else None
    if business_id is None or not stock.has_catalog(business_id):
        return NO_CATALOG
    return _answer(text, principal, business_id) or HELP


def confirm_pending(text: str, principal: Principal) -> Optional[str]:
    """The reply if this message answers a sale waiting for YES, else None. A waiting sale is used by this
    message only, whatever it is."""
    pending = state.take("sale", principal.phone)
    return sales.confirm(text, principal, pending) if pending else None


def handle_command(text: str, principal: Principal) -> Optional[str]:
    reply = confirm_pending(text, principal)
    if reply is not None:
        return reply
    if not looks_like_a_sale(text):
        return None
    business_id = principal.acting_business_id()
    if business_id is None or not stock.has_catalog(business_id):
        return None
    msg = extract_shop_message(text)
    return sales.propose(msg, text, principal, business_id) if msg.kind == "record_sale" else None


def answer_if_shop_question(text: str, phone: str) -> Optional[str]:
    principal = get_principal(phone)
    business_id = principal.acting_business_id() if principal else None
    if business_id is None or not stock.has_catalog(business_id):
        return None  # no extra LLM call for shops without stock data
    return _answer(text, principal, business_id)
