"""The tools the agent can call: the existing workflows, each (request, phone) -> reply.

Every tool checks the sender's permissions itself (rbac.authorize), so the graph never needs to. A tool returns
None when it has nothing to say about the request; the graph then leaves it out of the reply.
The descriptions are what the planner sees when it splits a message (agent/planner.py).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger(__name__)

HELP_REPLY = (
    "I can answer questions about your UPI sales and your stock, record a sale you tell me about, "
    "and set alerts and reminders.\n"
    "Try:\n"
    '- "How much did I collect today?"\n'
    '- "What\'s running low?"\n'
    '- "Remind me at 6 pm to call the supplier"'
)

SALES_QUERY = "sales_query"
STOCK_QUERY = "stock_query"
RECORD_SALE = "record_sale"
CREATE_ALERT = "create_alert"
HELP = "help"


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    run: Callable[[str, str], Optional[str]]


# The workflows are imported inside each tool, so importing the agent (and its tests) stays light.
def _sales_query(request: str, phone: str) -> Optional[str]:
    from workflows.finance import handle
    return handle(request, phone)


def _stock_query(request: str, phone: str) -> Optional[str]:
    # Owned by the inventory teammate (agreed contract: workflows.inventory.handle(text, phone) -> str).
    # Without it, stock questions are answered from its tables by workflows.shop.
    import workflows.inventory as inventory
    from workflows.shop import handle as shop_handle
    handle = getattr(inventory, "handle", None)
    return handle(request, phone) if handle else shop_handle(request, phone)


def _record_sale(request: str, phone: str) -> Optional[str]:
    from workflows.shop import handle  # proposes the sale; the user's YES is handled by the command step
    return handle(request, phone)


def _create_alert(request: str, phone: str) -> Optional[str]:
    from workflows.alerts import process_alert
    result = process_alert(request, phone=phone)
    rule = result.extraction.rule.model_dump_json() if result.extraction and result.extraction.rule else ""
    print(f"[alerts] +{phone} [{result.status}] {result.message} {rule}".rstrip(), flush=True)
    return None if result.status == "not_alert" else (result.message or None)


def _help(request: str, phone: str) -> Optional[str]:
    # The planner sometimes files money or stock questions here ("who are my top customers?", Tanglish like
    # "nethu evlo vandhuchu?"), so ask the finance reader, then (for shops with stock data) the stock reader,
    # before the help text. Any error there just means the help text.
    from workflows.finance.handler import answer_if_money_question
    from workflows.shop import answer_if_shop_question
    try:
        reply = answer_if_money_question(request, phone) or answer_if_shop_question(request, phone)
    except Exception:
        log.exception("finance/stock check on a help request failed")
        reply = None
    return reply or HELP_REPLY


TOOLS: dict[str, Tool] = {t.name: t for t in (
    Tool(SALES_QUERY,
         "Questions about money: UPI sales, collections, payments, failed payments, top customers, comparisons "
         "with earlier days ('how much did I collect today?', 'nethu evlo vandhuchu?').",
         _sales_query),
    Tool(STOCK_QUERY,
         "Questions about stock: how much of an item is left, what is running low or out of stock, item "
         "prices, the list of items with their prices, changing an item's price, stock updates and deliveries "
         "('how much toor dal is left?', 'what's running low?', 'list my items', 'change coke price to 45').",
         _stock_query),
    Tool(RECORD_SALE,
         "The user tells you about a sale that happened ('Suganya bought 5 hamam soap for 150'). Put every "
         "sale in the message into ONE record_sale part.",
         _record_sale),
    Tool(CREATE_ALERT,
         "Set up an alert or reminder: thresholds, scheduled reports, reminders, trend or anomaly warnings "
         "('alert me if sales drop below 5000', 'remind me at 6 pm to call the supplier', 'tell me if Maggi "
         "sales keep falling', 'rice 10 kg ku keezha pona sollu'). A message asking to be told WHEN something "
         "happens is an alert, not a question.",
         _create_alert),
    Tool(HELP,
         "Greetings, thanks, questions about what the bot can do, or anything not covered above.",
         _help),
)}
