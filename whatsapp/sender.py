"""
Send WhatsApp text messages through the Vonage Messages API.

Env:
    VONAGE_API_KEY, VONAGE_API_SECRET  - from the top of the Vonage dashboard (required to send)
    VONAGE_FROM_NUMBER                 - sender number, digits only (default: the sandbox number)
    VONAGE_MESSAGES_URL                - default: the sandbox endpoint; for production use
                                         https://api.nexmo.com/v1/messages
    SEND_RATE_LIMIT / SEND_RATE_WINDOW - messages per window (seconds) across every process, via Redis
                                         (default 1 per second: the sandbox answers 429 to more)

Sends are paced by the shared rate limiter, and a 429 from Vonage is retried after a short wait, so two replies
in the same second (e.g. messages Vonage held during a restart) both arrive.
"""
import os
import time
from typing import Callable, Optional

import httpx
from dotenv import load_dotenv

from rate_limiter import RateLimited, env_limiter

load_dotenv()

LIMITER = env_limiter("vonage:send", "SEND", limit=1, window_seconds=1)
WAIT_SECONDS = 20      # longest a reply waits for a free slot before trying anyway
RETRIES_ON_429 = 3     # extra attempts after a 429

SANDBOX_URL = "https://messages-sandbox.nexmo.com/v1/messages"
SANDBOX_NUMBER = "14157386102"


def send_text(to: str, text: str) -> bool:
    """Send `text` to WhatsApp number `to` (digits with country code). Returns True on success.

    Never raises: a failed send is logged and reported as False so callers keep running.
    """
    return _send(to, {"message_type": "text", "text": text})


def send_audio(to: str, audio_url: str) -> bool:
    """Send the audio file at `audio_url` (public, e.g. an MP3 this server serves) as a WhatsApp audio message.
    Used for spoken replies to voice notes (whatsapp/speech.py). Never raises, like send_text."""
    return _send(to, {"message_type": "audio", "audio": {"url": audio_url}})


def _send(to: str, message: dict) -> bool:
    """One Vonage Messages API call for any message type, paced and with 429 retries."""
    key, secret = os.getenv("VONAGE_API_KEY"), os.getenv("VONAGE_API_SECRET")
    if not key or not secret:
        print("[send] VONAGE_API_KEY / VONAGE_API_SECRET not set - reply not sent", flush=True)
        return False
    payload = {
        "from": os.getenv("VONAGE_FROM_NUMBER", SANDBOX_NUMBER),
        "to": to.lstrip("+"),
        **message,
        "channel": "whatsapp",
    }
    url = os.getenv("VONAGE_MESSAGES_URL", SANDBOX_URL)
    for attempt in range(RETRIES_ON_429 + 1):
        try:
            LIMITER.acquire(timeout=WAIT_SECONDS)
        except RateLimited:
            pass  # very busy: try anyway, a 429 below is retried
        try:
            resp = httpx.post(url, json=payload, auth=(key, secret), timeout=10)
        except httpx.HTTPError as e:
            print(f"[send] to +{payload['to']} failed: {e!r}", flush=True)
            return False
        if resp.status_code == 429 and attempt < RETRIES_ON_429:
            wait = _retry_after(resp, attempt)
            print(f"[send] to +{payload['to']}: HTTP 429, retrying in {wait:g}s", flush=True)
            _sleep(wait)
            continue
        break
    if resp.status_code >= 300:
        print(f"[send] to +{payload['to']} failed: HTTP {resp.status_code} {resp.text[:300]}", flush=True)
        return False
    return True


_sleep: Callable[[float], None] = time.sleep  # tests replace it


def _retry_after(resp: httpx.Response, attempt: int) -> float:
    """Vonage's Retry-After (seconds) if it gives a sensible one, else 1 s, 2 s, 4 s."""
    header: Optional[str] = resp.headers.get("Retry-After")
    try:
        wait = float(header) if header else 0
    except ValueError:
        wait = 0
    return min(wait, 10) if wait > 0 else float(2 ** attempt)
