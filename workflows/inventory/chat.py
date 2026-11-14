"""The inventory workflow's text entry point: workflows.inventory.handle(text, phone) -> reply.

whatsapp/server.py calls it for messages the classifier files under "Inventory-workflow" (the agreed contract;
before it existed, the server used workflows.shop directly). The whatsapp_bridge calls it too, for the messages
it takes before the classifier.

    1. bill_flow   a bill waiting for answers ("1a 2b", "2 poondu", OK, CANCEL), UNDO, STOCK <item> <qty>,
                   NOTIFY <item>
    2. ask         stock questions answered from the database with fixed rules, no LLM: item stock with days
                   left and what to order, the reorder list by supplier, top sellers, slow movers
    3. shop        workflows.shop (xGTSentiVil's, used as it is): its LLM understands looser wording, and it
                   also answers prices and the stock summary, and records sales told by message
"""
from __future__ import annotations


def handle(text: str, phone: str) -> str:
    from workflows.inventory import ask, bill_flow
    from workflows.shop import handle as shop_handle
    from workflows.shop.stock import has_catalog

    # No shop data for this business (e.g. the dev seed, or CI without setup_db): our tables may not even exist,
    # so don't touch them. The shop workflow gives its "stock tracking isn't set up" reply.
    business_id = bill_flow.acting_business(phone)
    if business_id is None or not has_catalog(business_id):
        return shop_handle(text, phone)
    return bill_flow.handle_message(phone, text) or ask.answer(phone, text) or shop_handle(text, phone)
