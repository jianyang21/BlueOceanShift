"""
WhatsApp (Vonage Messages API sandbox) -> orchestrator bridge.

Vonage POSTs every inbound WhatsApp message to /webhooks/inbound.
We reply 200 immediately (otherwise Vonage retries), then classify
the text in a background thread and print the result to this terminal.

Run from the repo root:  python -m whatsapp.server
"""
import threading
from datetime import datetime

from flask import Flask, request

from workflows.alerts import process_alert
from workflows.alerts.notify import is_stop, stop_latest
from orchestrator import classify
from rbac import get_principal
from whatsapp.sender import send_text

app = Flask(__name__)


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


@app.post("/webhooks/inbound")
def inbound():
    data = request.get_json(silent=True) or {}
    if data.get("message_type") == "text" and data.get("text"):
        sender = data.get("from", "?")
        name = (data.get("profile") or {}).get("name", "unknown")
        threading.Thread(
            target=handle_message, args=(sender, name, data["text"]), daemon=True
        ).start()
    else:
        print(f"[inbound] ignored non-text message: {data.get('message_type')}", flush=True)
    return "", 200


@app.post("/webhooks/status")
def status():
    # Delivery receipts (submitted/delivered/read) - acknowledge and ignore.
    return "", 200


if __name__ == "__main__":
    print("Listening on http://localhost:3000  (inbound: /webhooks/inbound)", flush=True)
    app.run(host="0.0.0.0", port=3000)
