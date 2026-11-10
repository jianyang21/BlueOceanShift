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
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from flask import Flask, request

from orchestrator import classify
from rbac import get_principal, normalize_phone
from whatsapp.ratelimit import check_rate, is_duplicate
from whatsapp.security import auth_mode, check_webhook, describe_auth_header, startup_warning
from whatsapp.sender import send_text
from workflows.alerts import process_alert
from workflows.alerts.notify import is_stop, stop_latest

log = logging.getLogger(__name__)
app = Flask(__name__)

# One shared pool instead of a thread per message: at most 8 messages are handled at once.
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wa-worker")
_auth_header_logged = False

TOO_MANY_REPLY = "You're sending messages too fast. Please wait a minute and try again."


def handle_message(sender: str, name: str, text: str) -> None:
    detail = ""
    try:
        # Identify first: unregistered numbers never reach the LLMs.
        principal = get_principal(sender)
        if principal is None or not principal.is_active:
            category = "DENIED: number not registered / inactive"
        elif is_stop(text):
            # Reply to an alert notification - no LLM needed.
            category = "STOP"
            reply = stop_latest(sender)
            sent = send_text(sender, reply)
            detail = f"\n  reply    : {reply}" + ("" if sent else "  (NOT SENT)")
        else:
            category = classify(text)
            if category == "Alerts-workflow":
                result = process_alert(text, phone=sender)
                detail = f"\n  alert    : [{result.status}] {result.message}"
                if result.extraction and result.extraction.rule:
                    detail += f"\n  rule     : {result.extraction.rule.model_dump_json()}"
                if result.message and not send_text(sender, result.message):
                    detail += "\n  reply    : (NOT SENT)"
    except Exception as e:  # keep the server alive on SDK/API/DB errors
        category = f"ERROR: {e!r}"
    ts = datetime.now().strftime("%H:%M:%S")
    print(
        f"\n[{ts}] WhatsApp from {name} (+{sender})\n"
        f"  text     : {text}\n"
        f"  category : {category}{detail}",
        flush=True,
    )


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
    print(f"Webhook auth mode: {auth_mode()}", flush=True)
    warning = startup_warning()
    if warning:
        print(f"\n{'!' * 78}\n{warning}\n{'!' * 78}\n", flush=True)
    print("Listening on http://localhost:3000  (inbound: /webhooks/inbound)", flush=True)
    app.run(host="0.0.0.0", port=3000)
