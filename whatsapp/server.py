"""
WhatsApp (Vonage Messages API sandbox) -> orchestrator bridge.

Vonage POSTs every inbound WhatsApp message to /webhooks/inbound and delivery
receipts to /webhooks/status. For each request we:
  1. check it really comes from Vonage (whatsapp/security.py), else 401
  2. skip Vonage retries we've already seen and apply the rate limit (the shared rate_limiter/)
  3. reply 200 at once (otherwise Vonage retries) and handle the message on a small worker pool

Voice notes (message_type "audio") are transcribed by Sarvam (whatsapp/voice.py) and then handled exactly like
the same words typed.

Run from the repo root:  python -m whatsapp.server
"""
import logging
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

import redis
from flask import Flask, request

import workflows.inventory as inventory
from orchestrator import classify
from rate_limiter import GLOBAL_KEY, RateLimiter, redis_client
from rbac import get_principal, normalize_phone
from whatsapp.security import auth_mode, check_webhook, describe_auth_header, startup_warning
from whatsapp.sender import send_text
from whatsapp.voice import MAX_SECONDS, VoiceError, VoiceTooLong, transcribe_url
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

# Replies and LLM text contain characters a Windows console may not have ("₹", narrow no-break spaces).
# Done on import, so every entry point (this server, the inventory bridge, scripts) logs without crashing.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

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
VOICE_EMPTY_REPLY = "I couldn't hear anything in that voice note. Please try again, or type your message."
VOICE_ERROR_REPLY = "Sorry, I couldn't listen to that voice note. Please try again, or type your message."
VOICE_TOO_LONG_REPLY = (f"That voice note is too long for me. Please keep it under {MAX_SECONDS} seconds, "
                        "or type your message.")


# --------------------------------------------------------------------------- #
# Inbound guards: Vonage retries and rate limits (Redis). If Redis is down, messages are processed
# anyway and a line is logged: a while without dedupe or limits beats a bot that ignores everyone.
# --------------------------------------------------------------------------- #
GUARD_PREFIX = "wa:"        # dedupe and warning keys; tests switch this to their own prefix
DEDUPE_TTL_SECONDS = 86400  # Vonage retries arrive well within a day
PER_PHONE = RateLimiter("wa:phone", limit=10, window_seconds=60)
GLOBAL = RateLimiter("wa:global", limit=100, window_seconds=60)  # the bot has one WhatsApp number


def is_duplicate(message_uuid: Optional[str]) -> bool:
    """True if this message_uuid was seen in the last day (a Vonage retry). The first call records it."""
    if not message_uuid:
        return False
    try:
        first_time = redis_client().set(f"{GUARD_PREFIX}seen:{message_uuid}", 1, nx=True, ex=DEDUPE_TTL_SECONDS)
    except redis.RedisError as e:
        log.warning("dedupe skipped, Redis unavailable: %r", e)
        return False
    return not first_time


def check_rate(phone: str, member: Optional[str] = None, now: Optional[datetime] = None) -> str:
    """'allow', 'warn' (first message over a limit: reply once) or 'drop' (stay silent for the window).
    member identifies this message in the window (use the message_uuid); a random id if not given."""
    member = member or uuid.uuid4().hex
    # Per phone first, so one person's flood doesn't use up the bot-wide budget.
    if PER_PHONE.hit(phone, member, now) and GLOBAL.hit(GLOBAL_KEY, member, now):
        return "allow"
    try:
        first_warning = redis_client().set(f"{GUARD_PREFIX}rl:warned:{phone}", 1, nx=True,
                                           ex=int(PER_PHONE.window_seconds))
    except redis.RedisError as e:
        log.warning("rate-limit warning skipped, Redis unavailable: %r", e)
        return "drop"
    return "warn" if first_warning else "drop"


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


def handle_voice(sender: str, name: str, url: str) -> Optional[Outcome]:
    """A voice note: transcribe it, then handle the text like a typed message.
    Returns handle_message's Outcome, or None if there was no text to handle."""
    started = time.perf_counter()
    try:
        # Identify first, as for text: unregistered numbers cost no download or Gemini call, and get no reply.
        principal = get_principal(sender)
        if principal is None or not principal.is_active:
            print(f"[voice] +{sender}: number not registered / inactive, ignored", flush=True)
            return None
        text = transcribe_url(url)
    except VoiceError as e:  # download or transcription failed; the sender is registered, so tell them
        print(f"[voice] +{sender}: failed: {e}", flush=True)
        send_text(sender, VOICE_TOO_LONG_REPLY if isinstance(e, VoiceTooLong) else VOICE_ERROR_REPLY)
        return None
    except Exception:  # e.g. Redis/DB down while identifying: we can't tell if they're registered
        log.exception("voice note from +%s failed", sender)
        return None
    ms = round((time.perf_counter() - started) * 1000)
    if not text:
        print(f"[voice] +{sender}: no speech ({ms} ms)", flush=True)
        send_text(sender, VOICE_EMPTY_REPLY)
        return None
    print(f"[voice] +{sender}: transcribed in {ms} ms: {text}", flush=True)
    return handle_message(sender, name, text)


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
    kind = data.get("message_type")
    if kind == "text" and data.get("text"):
        handler, content = handle_message, data["text"]
    elif kind == "audio" and (data.get("audio") or {}).get("url"):
        handler, content = handle_voice, data["audio"]["url"]  # transcribed, then handled as text
    else:
        print(f"[inbound] ignored {kind} message", flush=True)
        return "", 200

    sender = normalize_phone(data.get("from", ""))
    message_uuid = data.get("message_uuid")
    if is_duplicate(message_uuid):
        print(f"[inbound] skipped Vonage retry of {message_uuid}", flush=True)
        return "", 200

    verdict = check_rate(sender, member=message_uuid)
    if verdict == "allow":
        name = (data.get("profile") or {}).get("name", "unknown")
        _pool.submit(handler, sender, name, content)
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
