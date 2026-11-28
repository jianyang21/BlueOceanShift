"""WhatsApp server WITH the inventory workflow: whatsapp/server.py, plus bill photos and bill replies.

    python -m workflows.inventory.whatsapp_bridge        # instead of: python -m whatsapp.server (same port, same URL)

whatsapp/server.py is used as it is. This adds one check in front of its /webhooks/inbound handler:
    photo / PDF from a registered number          -> inventory bill flow (the orchestrator never sees it)
    text the inventory workflow is waiting for    -> inventory  ("1a 2b", "2 poondu", OK, CANCEL while a bill
       or one of its commands                                     has questions; UNDO; STOCK <item> <qty>;
                                                                  NOTIFY <item>)
    a stock question (ask.py)                     -> inventory  ("how much poondu left?", "what should I order",
                                                                  "top selling this week") - answered from the DB
    anything else                                -> whatsapp/server.py exactly as before (STOP, orchestrator,
                                                                  alerts workflow)
GET /d/<token> serves the shop dashboard linked from the Sunday report (dashboard.py).
INVENTORY_ALERTS=cdc also starts the Debezium stream reader (stock_alerts.run_cdc) in this process.

Hosted (Render): gunicorn serves `app` from this module, and the background loops started below are replaced by
an outside cron calling /tasks/tick (whatsapp/server.py, workers/jobs.py). See README "Deploying on Render".
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import httpx
from flask import request

from whatsapp import server as wa          # the team's server, unchanged
from whatsapp.sender import send_text
from rbac import normalize_phone
from workflows.inventory import ask, bill_flow, chat, dashboard, photo_retry, stock_alerts, weekly_report
from workflows.inventory.vision import CACHE

app = wa.app
app.register_blueprint(dashboard.bp)      # /d/<token>: the shop dashboard (owners, from the weekly report)
INBOX = CACHE.parent / "inbox"
MEDIA_TYPES = {"image": ".jpg", "file": ".pdf"}


def _with_photo_retry():
    """Adds the failed-photo retry to what /tasks/tick runs (workers/jobs.run_due), without editing that file:
    when the tick calls run_due() for the default jobs, the retry job runs after them. Calls with their own job
    list, and default_jobs(), are exactly as before."""
    from workers import jobs
    team_run_due = jobs.run_due
    if getattr(team_run_due, "with_photo_retry", False):
        return
    retry_job = jobs.Job("photo_retry", photo_retry.CHECK_S, lambda: photo_retry.run_once())

    def run_due(jobs_=None, clock=time.monotonic):
        ran = team_run_due(jobs_, clock)
        if jobs_ is None:
            ran.update(team_run_due([retry_job], clock))
        return ran
    run_due.with_photo_retry = True
    jobs.run_due = run_due


_with_photo_retry()


def download(url: str, suffix: str) -> Path:
    """Vonage media URL -> local file. Tries without auth first, then with the API key (some accounts need it)."""
    r = httpx.get(url, timeout=30, follow_redirects=True)
    if r.status_code in (401, 403) and os.getenv("VONAGE_API_KEY"):
        r = httpx.get(url, timeout=30, follow_redirects=True,
                      auth=(os.environ["VONAGE_API_KEY"], os.environ.get("VONAGE_API_SECRET", "")))
    r.raise_for_status()
    INBOX.mkdir(parents=True, exist_ok=True)
    ctype = r.headers.get("content-type", "")
    ext = ".pdf" if "pdf" in ctype else ".png" if "png" in ctype else suffix
    path = INBOX / f"{datetime.now():%Y%m%d_%H%M%S}_{uuid.uuid4().hex[:6]}{ext}"
    path.write_bytes(r.content)
    return path


def _log(sender, what, reply):
    print(f"\n[{datetime.now():%H:%M:%S}] WhatsApp from +{sender}\n  {what}\n  category : Inventory-workflow"
          f"\n  reply    : {reply}", flush=True)


def handle_photo(sender: str, url: str, suffix: str) -> None:
    path = None
    try:
        path = download(url, suffix)
        reply = photo_retry.drain(photo_retry.stash(sender, path, media_url=url, suffix=suffix))  # Supabase -> DB
    except Exception as e:  # download / database failed: keep what we have and retry it later (photo_retry.py)
        print(f"[inventory] photo from +{sender} failed: {e!r}", flush=True)
        try:
            reply = photo_retry.keep(sender, e, path=path, media_url=url, suffix=suffix)
        except Exception as e2:
            print(f"[inventory] could not keep it for a retry either: {e2!r}", flush=True)
            reply = "Sorry, I couldn't read that photo just now. Please send it again in a minute."
    sent = send_text(sender, reply)
    _log(sender, f"photo    : {url}", reply + ("" if sent else "  (NOT SENT)"))


def handle_text(sender: str, text: str) -> None:
    try:
        reply = chat.handle(text, sender)
    except Exception as e:
        reply = "Sorry, something went wrong. Please try again."
        print(f"[inventory] text from +{sender} failed: {e!r}", flush=True)
    if reply:
        sent = send_text(sender, reply)
        _log(sender, f"text     : {text}", reply + ("" if sent else "  (NOT SENT)"))


@app.before_request
def inventory_first():
    if request.method != "POST" or request.path != "/webhooks/inbound":
        return None
    data = request.get_json(silent=True) or {}
    kind, sender = data.get("message_type"), normalize_phone(str(data.get("from") or ""))
    try:
        if kind in MEDIA_TYPES and (data.get(kind) or {}).get("url"):
            job = (handle_photo, (sender, data[kind]["url"], MEDIA_TYPES[kind]))
        elif kind == "text" and data.get("text") and (bill_flow.wants(sender, data["text"])
                                                      or ask.wants(sender, data["text"])):
            job = (handle_text, (sender, data["text"]))
        else:
            return None                      # not ours: whatsapp/server.py handles it as before
    except Exception as e:  # never block the team's handler because of us
        print(f"[inventory] routing check failed, passing on: {e!r}", flush=True)
        return None
    # Ours from here on, so the server's own guards apply here (they record the message, so they must only run
    # for messages we take): skip Vonage retries, and the same per-phone / bot-wide rate limit.
    message_uuid = data.get("message_uuid")
    if wa.is_duplicate(message_uuid):
        print(f"[inventory] skipped Vonage retry of {message_uuid}", flush=True)
        return "", 200
    verdict = wa.check_rate(sender, member=message_uuid)
    if verdict == "allow":
        threading.Thread(target=job[0], args=job[1], daemon=True).start()
    elif verdict == "warn":
        threading.Thread(target=wa.send_rate_limit_notice, args=(sender,), daemon=True).start()
    else:
        print(f"[inventory] +{sender} is over the rate limit: message dropped", flush=True)
    return "", 200


def _cdc_forever():
    while True:
        try:
            stock_alerts.run_cdc()
        except Exception as e:
            print("[inventory] cdc reader error:", e, flush=True)
            time.sleep(3)


if __name__ == "__main__":
    from workflows.alerts import reminders
    reminders.start_background()            # daily "still below" reminders (inline and cdc mode)
    weekly_report.start_background()        # Sunday-night shop report to owners
    photo_retry.start_background()          # bill photos that failed (network / Gemini): tried again
    if stock_alerts.MODE == "cdc":
        threading.Thread(target=_cdc_forever, daemon=True).start()
    port = int(os.getenv("PORT", "3000"))
    print(f"Listening on http://localhost:{port}  (inbound: /webhooks/inbound)  inventory alerts: {stock_alerts.MODE}",
          flush=True)
    app.run(host="0.0.0.0", port=port)
