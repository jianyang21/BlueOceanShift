"""
WhatsApp (Vonage Messages API sandbox) -> orchestrator bridge.

Vonage POSTs every inbound WhatsApp message to /webhooks/inbound.
We reply 200 immediately (otherwise Vonage retries), then classify
the text in a background thread and print the result to this terminal.
"""
import threading
from datetime import datetime

from flask import Flask, request

from orchestrator import classify

app = Flask(__name__)


def handle_message(sender: str, name: str, text: str) -> None:
    try:
        category = classify(text)
    except Exception as e:  # keep the server alive on SDK/API errors
        category = f"ERROR: {e!r}"
    ts = datetime.now().strftime("%H:%M:%S")
    print(
        f"\n[{ts}] WhatsApp from {name} (+{sender})\n"
        f"  text     : {text}\n"
        f"  category : {category}",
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
