"""
WhatsApp (Vonage Messages API sandbox) -> orchestrator bridge.

Vonage POSTs every inbound WhatsApp message to /webhooks/inbound and delivery
receipts to /webhooks/status. For each request we:
  1. check it really comes from Vonage (whatsapp/security.py), else 401
  2. skip Vonage retries we've already seen and apply the rate limit (the shared rate_limiter/)
  3. reply 200 at once (otherwise Vonage retries) and handle the message on a small worker pool:
     the agent graph (agent/) decides what to do and which workflows to run

Voice notes (message_type "audio") are transcribed by Sarvam (whatsapp/voice.py), answered in text and then
spoken back in the language they used (whatsapp/speech.py); otherwise they are handled exactly like
the same words typed.

Run from the repo root:  python -m whatsapp.server   (port: $PORT, default 3000)
The full bot (with bill photos and the shop dashboard) is python -m workflows.inventory.whatsapp_bridge.

/tasks/tick runs the background jobs once (workers/jobs.py), for hosts with no always-on worker (Render's
free plan): an outside cron calls it with TICK_TOKEN. See README "Deploying on Render".
"""
import hmac
import logging
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import redis
from flask import Flask, request

from agent import ERROR_REPLY, HELP_REPLY  # noqa: F401  (HELP_REPLY: kept importable from here)
from agent import run as run_agent
from rate_limiter import GLOBAL_KEY, RateLimiter, redis_client
from rbac import get_principal, normalize_phone
from whatsapp.security import auth_mode, check_webhook, describe_auth_header, startup_warning
from whatsapp.sender import send_text
from whatsapp import speech
from whatsapp.voice import MAX_SECONDS, VoiceError, VoiceTooLong, transcribe_url_with_language

log = logging.getLogger(__name__)
app = Flask(__name__)
app.register_blueprint(speech.bp)  # /media/voice/<token>.mp3: spoken replies Vonage fetches

# Replies and LLM text contain characters a Windows console may not have ("₹", narrow no-break spaces).
# Done on import, so every entry point (this server, the inventory bridge, scripts) logs without crashing.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")

# One shared pool instead of a thread per message: at most 8 messages are handled at once.
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wa-worker")
_auth_header_logged = False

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


@dataclass
class Outcome:
    """What happened to one message. ms holds the time per graph step (identify, commands, plan, each task)
    and send."""

    category: str = "?"
    reply: Optional[str] = None
    sent: bool = False
    error: Optional[str] = None
    ms: dict[str, int] = field(default_factory=dict)


def handle_message(sender: str, name: str, text: str) -> Outcome:
    """Run the message through the agent graph (agent/graph.py) and send its reply, if any."""
    out = Outcome()
    started = time.perf_counter()
    try:
        result = run_agent(sender, text)
        out.category, out.reply, out.error, out.ms = result.category, result.reply, result.error, dict(result.ms)
    except Exception as e:  # the graph handles its own errors; this is a bug in it, so stay silent and log
        log.exception("message from +%s failed", sender)
        out.error = repr(e)

    if out.reply:
        send_started = time.perf_counter()
        out.sent = send_text(sender, out.reply)
        out.ms["send"] = round((time.perf_counter() - send_started) * 1000)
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
        text, language = transcribe_url_with_language(url)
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
    print(f"[voice] +{sender}: transcribed in {ms} ms ({language or 'language unknown'}): {shown(text)}", flush=True)
    out = handle_message(sender, name, text)
    reply = getattr(out, "reply", None)
    if reply and getattr(out, "sent", False):   # they spoke, so the answer is spoken too (after the text)
        speech.speak_reply(sender, reply, language)
    return out


def log_message_text() -> bool:
    """Write message text and replies to the logs? They hold balances, sales and customer names, so only in
    local development by default (APP_ENV=dev); LOG_MESSAGE_TEXT=1 / 0 overrides."""
    setting = os.getenv("LOG_MESSAGE_TEXT", "").strip()
    return setting == "1" if setting else os.getenv("APP_ENV") == "dev"


def shown(text: str) -> str:
    """Text as it may appear in the logs."""
    return text if log_message_text() else f"<{len(text)} chars hidden; LOG_MESSAGE_TEXT=1 to show>"


def _print_outcome(sender: str, name: str, text: str, out: Outcome, total_ms: int) -> None:
    lines = [f"\n[{datetime.now():%H:%M:%S}] WhatsApp from {name} (+{sender})",
             f"  text     : {shown(text)}",
             f"  category : {out.category}"]
    if out.error:
        lines.append(f"  error    : {out.error}")
    if out.reply:
        lines.append(f"  reply    : {shown(out.reply)}" + ("" if out.sent else "  (NOT SENT)"))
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


@app.get("/healthz")
def healthz():
    return "ok", 200


# One tick at a time: a call that arrives while the last one is still running is answered "busy" and skipped.
_tick_lock = threading.Lock()
_tick_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="tick")


def _run_tick() -> None:
    from workers.jobs import run_due  # imported here so the webhook server starts without the jobs
    try:
        ran = run_due()
        print(f"[tick] {' '.join(f'{name}={n}' for name, n in ran.items())}", flush=True)
    except Exception:
        log.exception("tick failed")
    finally:
        _tick_lock.release()


def tick_token_ok(given: str) -> bool:
    secret = os.getenv("TICK_TOKEN", "")
    return bool(secret) and hmac.compare_digest(given.encode(), secret.encode())


@app.route("/tasks/tick", methods=["GET", "POST"])
def tick():
    """Starts the background jobs once (workers/jobs.py) and answers at once. Needs TICK_TOKEN as ?token=... or
    "Authorization: Bearer ..."; with no TICK_TOKEN set the route doesn't exist."""
    if not os.getenv("TICK_TOKEN"):
        return "", 404
    given = request.args.get("token") or request.headers.get("Authorization", "").removeprefix("Bearer ")
    if not tick_token_ok(given):
        return "", 401
    if not _tick_lock.acquire(blocking=False):
        return "busy", 200
    _tick_pool.submit(_run_tick)
    return "started", 202


if __name__ == "__main__":
    print(f"Webhook auth mode: {auth_mode()}", flush=True)
    warning = startup_warning()
    if warning:
        print(f"\n{'!' * 78}\n{warning}\n{'!' * 78}\n", flush=True)
    port = int(os.getenv("PORT", "3000"))
    print(f"Listening on http://localhost:{port}  (inbound: /webhooks/inbound)", flush=True)
    app.run(host="0.0.0.0", port=port)
