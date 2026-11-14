"""
WhatsApp (Vonage Messages API sandbox) -> orchestrator bridge.

Vonage POSTs every inbound WhatsApp message to /webhooks/inbound and delivery
receipts to /webhooks/status. For each request we:
  1. check it really comes from Vonage (whatsapp/security.py), else 401
  2. skip Vonage retries we've already seen and apply the rate limit (whatsapp/ratelimit.py)
  3. reply 200 at once (otherwise Vonage retries) and handle the message on a small worker pool

Run from the repo root:  python -m whatsapp.server
"""
import logging
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from flask import Flask, request

import workflows.inventory as inventory
from orchestrator import classify
from rbac import get_principal, normalize_phone
from whatsapp.ratelimit import check_rate, is_duplicate
from whatsapp.security import auth_mode, check_webhook, describe_auth_header, startup_warning
from whatsapp.sender import send_text
from workflows.alerts import process_alert
from workflows.finance import handle as finance_handle
from workflows.finance.handler import answer_if_money_question as finance_if_money
from workflows.shop import answer_if_shop_question as shop_if_question
from workflows.shop import handle as shop_handle
from workflows.shop import handle_command as shop_command
from workflows.alerts.notify import is_stop, stop_latest
from workflows.team import handle_command as handle_team_command

log = logging.getLogger(__name__)
app = Flask(__name__)

# One shared pool instead of a thread per message: at most 8 messages are handled at once.
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wa-worker")
_auth_header_logged = False

HELP_REPLY = (
    "I can answer questions about your UPI sales and your stock, record a sale you tell me about, "
    "and set alerts and reminders.\n"
    "Try:\n"
    '- "How much did I collect today?"\n'
    '- "What\'s running low?"\n'
    '- "Remind me at 6 pm to call the supplier"'
)
ERROR_REPLY = "Sorry, something went wrong on our side. Please try again in a minute."
TOO_MANY_REPLY = "You're sending messages too fast. Please wait a minute and try again."


# --------------------------------------------------------------------------- #
# Workflow handlers: (text, phone) -> reply. Each workflow calls rbac.authorize() itself.
# --------------------------------------------------------------------------- #
def _alerts(text: str, phone: str) -> str:
    result = process_alert(text, phone=phone)
    rule = result.extraction.rule.model_dump_json() if result.extraction and result.extraction.rule else ""
    print(f"[alerts] +{phone} [{result.status}] {result.message} {rule}".rstrip(), flush=True)
    return HELP_REPLY if result.status == "not_alert" else result.message


def _finance(text: str, phone: str) -> str:
    return finance_handle(text, phone)


def _inventory(text: str, phone: str) -> str:
    # Owned by the inventory teammate. Agreed contract: workflows.inventory.handle(text, phone) -> str.
    # Until it exists, stock questions are answered from its tables by workflows.shop.
    handle = getattr(inventory, "handle", None)
    return handle(text, phone) if handle else shop_handle(text, phone)


def _fallback(text: str, phone: str) -> str:
    # The classifier sometimes files money or stock questions under Fallback ("who are my top customers?",
    # Tanglish like "nethu evlo vandhuchu?"), so ask the finance reader, then (for shops with stock data) the
    # stock reader, before sending the help text. Any error there just means the help text.
    try:
        reply = finance_if_money(text, phone) or shop_if_question(text, phone)
    except Exception:
        log.exception("finance/stock check on a Fallback message failed")
        reply = None
    return reply or HELP_REPLY


HANDLERS: dict[str, Callable[[str, str], str]] = {
    "Alerts-workflow": _alerts,
    "Financial-workflow": _finance,
    "Inventory-workflow": _inventory,
    "Fallback": _fallback,
}


@dataclass
class Outcome:
    """What happened to one message. ms holds the time per step (identify, classify, workflow, send)."""

    category: str = "?"
    reply: Optional[str] = None
    sent: bool = False
    error: Optional[str] = None
    ms: dict[str, int] = field(default_factory=dict)


def handle_message(sender: str, name: str, text: str) -> Outcome:
    out = Outcome()
    started = last = time.perf_counter()

    def lap(step: str) -> None:
        nonlocal last
        now = time.perf_counter()
        out.ms[step] = round((now - last) * 1000)
        last = now

    registered = False
    try:
        # Identify first: unregistered numbers never reach the LLMs and get no reply.
        principal = get_principal(sender)
        lap("identify")
        if principal is None or not principal.is_active:
            out.category = "DENIED: number not registered / inactive"
        else:
            registered = True
            if is_stop(text):  # reply to an alert notification - no LLM needed
                out.category = "STOP"
                out.reply = stop_latest(sender)
            elif (team_reply := handle_team_command(text, principal)) is not None:
                out.category, out.reply = "Team", team_reply  # business choice / team changes
            elif (sale_reply := shop_command(text, principal)) is not None:
                out.category, out.reply = "Shop", sale_reply  # a sale told by message, or its YES
            else:
                out.category = classify(text)
                lap("classify")
                out.reply = HANDLERS.get(out.category, _fallback)(text, sender) or HELP_REPLY
            lap("workflow")
    except Exception as e:  # keep the server alive on SDK/API/DB errors; never send the details
        log.exception("message from +%s failed", sender)
        out.error = repr(e)
        if registered:
            out.reply = ERROR_REPLY

    if out.reply:
        out.sent = send_text(sender, out.reply)
        lap("send")
    _print_outcome(sender, name, text, out, total_ms=round((time.perf_counter() - started) * 1000))
    return out


def _print_outcome(sender: str, name: str, text: str, out: Outcome, total_ms: int) -> None:
    lines = [f"\n[{datetime.now():%H:%M:%S}] WhatsApp from {name} (+{sender})",
             f"  text     : {text}",
             f"  category : {out.category}"]
    if out.error:
        lines.append(f"  error    : {out.error}")
    if out.reply:
        lines.append(f"  reply    : {out.reply}" + ("" if out.sent else "  (NOT SENT)"))
    steps = " ".join(f"{step}={ms}" for step, ms in out.ms.items())
    lines.append(f"[timing] {steps} total={total_ms} ms ({out.category})")
    print("\n".join(lines), flush=True)


def send_rate_limit_notice(sender: str) -> None:
    """The one 'slow down' reply per window. Only registered users get it."""
    try:
        principal = get_principal(sender)
    except Exception:
        log.exception("rate-limit notice: couldn't look up +%s", sender)
        return
    if principal is not None and principal.is_active:
        send_text(sender, TOO_MANY_REPLY)


@app.before_request
def authenticate_webhook():
    """Every /webhooks/* request must come from Vonage (see whatsapp/security.py)."""
    global _auth_header_logged
    if not request.path.startswith("/webhooks/"):
        return None
    header = request.headers.get("Authorization")
    if not _auth_header_logged:  # tells us once whether this Vonage account/sandbox signs webhooks
        _auth_header_logged = True
        print(f"[auth] first webhook: {describe_auth_header(header)}", flush=True)
    reason = check_webhook(header, request.get_data(), request.args.get("token"))
    if reason:
        print(f"[auth] rejected {request.path}: {reason}", flush=True)
        return "", 401
    return None


@app.post("/webhooks/inbound")
def inbound():
    data = request.get_json(silent=True) or {}
    if data.get("message_type") != "text" or not data.get("text"):
        print(f"[inbound] ignored non-text message: {data.get('message_type')}", flush=True)
        return "", 200

    sender = normalize_phone(data.get("from", ""))
    message_uuid = data.get("message_uuid")
    if is_duplicate(message_uuid):
        print(f"[inbound] skipped Vonage retry of {message_uuid}", flush=True)
        return "", 200

    verdict = check_rate(sender, member=message_uuid)
    if verdict == "allow":
        name = (data.get("profile") or {}).get("name", "unknown")
        _pool.submit(handle_message, sender, name, data["text"])
    elif verdict == "warn":
        print(f"[inbound] +{sender} is over the rate limit: one warning sent", flush=True)
        _pool.submit(send_rate_limit_notice, sender)
    else:
        print(f"[inbound] +{sender} is over the rate limit: message dropped", flush=True)
    return "", 200


@app.post("/webhooks/status")
def status():
    # Delivery receipts (submitted/delivered/read) - acknowledge and ignore.
    return "", 200


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="replace")  # replies contain "₹", which a Windows console may not have
    print(f"Webhook auth mode: {auth_mode()}", flush=True)
    warning = startup_warning()
    if warning:
        print(f"\n{'!' * 78}\n{warning}\n{'!' * 78}\n", flush=True)
    print("Listening on http://localhost:3000  (inbound: /webhooks/inbound)", flush=True)
    app.run(host="0.0.0.0", port=3000)
