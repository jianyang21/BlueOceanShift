"""
Send WhatsApp text messages through the Vonage Messages API.

Env:
    VONAGE_API_KEY, VONAGE_API_SECRET  - from the top of the Vonage dashboard (required to send)
    VONAGE_FROM_NUMBER                 - sender number, digits only (default: the sandbox number)
    VONAGE_MESSAGES_URL                - default: the sandbox endpoint; for production use
                                         https://api.nexmo.com/v1/messages
"""
import os

import httpx
from dotenv import load_dotenv

load_dotenv()

SANDBOX_URL = "https://messages-sandbox.nexmo.com/v1/messages"
SANDBOX_NUMBER = "14157386102"


def send_text(to: str, text: str) -> bool:
    """Send `text` to WhatsApp number `to` (digits with country code). Returns True on success.

    Never raises: a failed send is logged and reported as False so callers keep running.
    """
    key, secret = os.getenv("VONAGE_API_KEY"), os.getenv("VONAGE_API_SECRET")
    if not key or not secret:
        print("[send] VONAGE_API_KEY / VONAGE_API_SECRET not set - reply not sent", flush=True)
        return False
    payload = {
        "from": os.getenv("VONAGE_FROM_NUMBER", SANDBOX_NUMBER),
        "to": to.lstrip("+"),
        "message_type": "text",
        "text": text,
        "channel": "whatsapp",
    }
    try:
        resp = httpx.post(
            os.getenv("VONAGE_MESSAGES_URL", SANDBOX_URL), json=payload, auth=(key, secret), timeout=10
        )
    except httpx.HTTPError as e:
        print(f"[send] to +{payload['to']} failed: {e!r}", flush=True)
        return False
    if resp.status_code >= 300:
        print(f"[send] to +{payload['to']} failed: HTTP {resp.status_code} {resp.text[:300]}", flush=True)
        return False
    return True
