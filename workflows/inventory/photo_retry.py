"""Every bill photo goes to Supabase Storage first, then is drained from there into the database.

    1. stash(): the photo goes to Supabase Storage (bucket/<sender>/<date>/<sha256>.<ext>) so it survives a server
       restart (Render's disk is wiped on every deploy and sleep), and a row goes into photo_retry (our Postgres).
    2. drain(): straight away, bill_flow.process_bill runs on it and the sender gets the usual reply in seconds.
       The row is leased for PHOTO_RETRY_MINUTES meanwhile, so a crash half-way is picked up by step 3.
       If it fails (network error, Gemini down or out of quota) the sender is told "got it, I'll process it in a
       few minutes - no need to send it again".
    3. run_once(): every few minutes (the /tasks/tick cron on Render, a thread locally) it takes the waiting
       photos, runs the same process_bill on each, and sends the reply it would have sent at once.
       Still failing: tried again later (5, 10, 15... minutes). After PHOTO_RETRY_MAX tries the sender is asked
       to send the photo again.

If Supabase isn't set up (no SUPABASE_URL / SUPABASE_SERVICE_KEY) or is down, the photo is kept on the local
disk instead; if even the download from WhatsApp failed, keep() queues the media link and downloads it on retry.
The local copy is read first while it is still there (same bytes, no round trip); after a restart it comes back
from Supabase. Only photos go to Supabase - every table stays in the team's Postgres.

Env:
    SUPABASE_URL           https://<project>.supabase.co
    SUPABASE_SERVICE_KEY   the project's service_role key (server only; never in code or the browser)
    SUPABASE_BUCKET        default bill-photos (created private on first use)
    PHOTO_RETRY_MINUTES    default 5: wait before the first retry (then 2x, 3x ...)
    PHOTO_RETRY_MAX        default 6 tries
"""
from __future__ import annotations

import hashlib
import os
import threading
import time
from datetime import datetime
from pathlib import Path

import httpx

from workflows.inventory.store import db

BUCKET = os.environ.get("SUPABASE_BUCKET") or "bill-photos"
RETRY_MINUTES = float(os.environ.get("PHOTO_RETRY_MINUTES") or 5)
MAX_TRIES = int(os.environ.get("PHOTO_RETRY_MAX") or 6)
BATCH = 10
CHECK_S = 60                       # how often the local loop looks; rows say when they are due
KEPT_REPLY = ("Got your bill photo 👍 The network is slow right now, so I'll process it in a few minutes and "
              "message you here. No need to send it again.")
CONTENT_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".pdf": "application/pdf",
                 ".webp": "image/webp"}
_table_ready = threading.Event()


def ensure_table() -> None:
    """Created on first use, so no migration step (and CI's fresh database works too)."""
    if _table_ready.is_set():
        return
    db().execute("""
        CREATE TABLE IF NOT EXISTS photo_retry (
          id            bigserial PRIMARY KEY,
          sender        varchar(32) NOT NULL,
          sha256        char(64),                -- null when even the download from WhatsApp failed
          media_url     text,                    -- the WhatsApp media link (expires; last resort)
          storage_path  text,                    -- Supabase Storage path inside the bucket
          local_path    text,                    -- the file on this server's disk (lost on a Render restart)
          suffix        varchar(8) NOT NULL DEFAULT '.jpg',
          status        varchar(12) NOT NULL DEFAULT 'waiting',   -- waiting / done / given_up
          tries         int NOT NULL DEFAULT 0,
          last_error    text,
          received_at   timestamptz NOT NULL DEFAULT now(),
          next_try_at   timestamptz NOT NULL DEFAULT now(),
          done_at       timestamptz
        )""")
    db().execute("CREATE INDEX IF NOT EXISTS photo_retry_due ON photo_retry (next_try_at) WHERE status = 'waiting'")
    db().execute("CREATE UNIQUE INDEX IF NOT EXISTS photo_retry_once ON photo_retry (sender, sha256) "
                 "WHERE status = 'waiting' AND sha256 IS NOT NULL")
    _table_ready.set()


# ---------------------------------------------------------------- Supabase Storage (REST, no extra package)

def storage_ready() -> bool:
    return bool(os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_KEY"))


def _client() -> httpx.Client:
    key = os.environ["SUPABASE_SERVICE_KEY"]
    return httpx.Client(base_url=os.environ["SUPABASE_URL"].rstrip("/") + "/storage/v1", timeout=30,
                        headers={"Authorization": f"Bearer {key}", "apikey": key})


def upload(path: Path, dest: str) -> None:
    """Photo -> bucket/dest. Creates the (private) bucket the first time."""
    data = path.read_bytes()
    ctype = CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
    with _client() as c:
        for attempt in (1, 2):
            r = c.post(f"/object/{BUCKET}/{dest}", content=data,
                       headers={"Content-Type": ctype, "x-upsert": "true"})
            if r.status_code < 300:
                return
            if attempt == 1 and ("not found" in r.text.lower() or r.status_code == 404):
                c.post("/bucket", json={"id": BUCKET, "name": BUCKET, "public": False})
                continue
            r.raise_for_status()


def fetch(dest: str, to: Path) -> Path:
    with _client() as c:
        r = c.get(f"/object/{BUCKET}/{dest}")
        r.raise_for_status()
    to.parent.mkdir(parents=True, exist_ok=True)
    to.write_bytes(r.content)
    return to


# ---------------------------------------------------------------- 1. stash every photo

def stash(sender: str, path: Path | None = None, media_url: str | None = None, suffix: str = ".jpg",
          error: Exception | None = None) -> int:
    """Photo -> Supabase + a queue row leased for RETRY_MINUTES (drain() or a later run_once() takes it)."""
    ensure_table()
    sha = hashlib.sha256(path.read_bytes()).hexdigest() if path and path.exists() else None
    if sha and (hit := db().execute("SELECT id FROM photo_retry WHERE sender=%s AND sha256=%s AND status='waiting'",
                                    (sender, sha)).fetchone()):
        return hit[0]                                       # sent again while still waiting: one row is enough
    storage_path = None
    if path and storage_ready():
        dest = f"{sender}/{datetime.now():%Y-%m-%d}/{sha}{path.suffix.lower()}"
        try:
            upload(path, dest)
            storage_path = dest
        except Exception as e:                              # Supabase down: the local copy still works here
            print(f"[photo retry] Supabase upload failed, keeping it on disk: {e!r}", flush=True)
    return db().execute(
        "INSERT INTO photo_retry (sender, sha256, media_url, storage_path, local_path, suffix, last_error, "
        "next_try_at) VALUES (%s,%s,%s,%s,%s,%s,%s, now() + make_interval(secs => %s)) RETURNING id",
        (sender, sha, media_url, storage_path, str(path) if path else None, suffix,
         repr(error)[:500] if error else None, RETRY_MINUTES * 60)).fetchone()[0]


def keep(sender: str, error: Exception, path: Path | None = None, media_url: str | None = None,
         suffix: str = ".jpg") -> str:
    """Queue a photo for a later retry only (e.g. the WhatsApp download failed). Returns what to tell the sender."""
    stash(sender, path, media_url, suffix, error=error)
    print(f"[photo retry] kept photo from +{sender}, retry in {RETRY_MINUTES:g} min: {error!r}", flush=True)
    return KEPT_REPLY


# ---------------------------------------------------------------- 2. / 3. drain into the database

COLS = ("id", "sender", "media_url", "storage_path", "local_path", "suffix", "tries", "received_at")


def _rows(where: str, params: tuple) -> list[dict]:
    return [dict(zip(COLS, r)) for r in db().execute(
        f"SELECT {', '.join(COLS)} FROM photo_retry WHERE status='waiting' AND {where} ORDER BY id LIMIT %s",
        params).fetchall()]


def _when(row: dict) -> str:
    return f"{row['received_at'].astimezone():%d %b %I:%M %p}"


def _process(row: dict) -> str | None:
    """process_bill on a queued photo -> its reply. On failure: rescheduled, or given up -> None."""
    from workflows.inventory import bill_flow
    try:
        reply = bill_flow.process_bill(_photo_file(row), row["sender"])
    except Exception as e:
        tries = row["tries"] + 1
        print(f"[photo retry] #{row['id']} try {tries}/{MAX_TRIES} failed: {e!r}", flush=True)
        if tries >= MAX_TRIES:
            db().execute("UPDATE photo_retry SET status='given_up', tries=%s, last_error=%s, done_at=now() "
                         "WHERE id=%s", (tries, repr(e)[:500], row["id"]))
            return None
        db().execute("UPDATE photo_retry SET tries=%s, last_error=%s, "
                     "next_try_at = now() + make_interval(secs => %s) WHERE id=%s",
                     (tries, repr(e)[:500], RETRY_MINUTES * 60 * (tries + 1), row["id"]))
        return KEPT_REPLY
    db().execute("UPDATE photo_retry SET status='done', tries=tries+1, done_at=now() WHERE id=%s", (row["id"],))
    return reply


def _resend(row: dict) -> str:
    return f"Sorry, I still couldn't read your bill photo from {_when(row)}. Please send it again."


def drain(row_id: int) -> str:
    """Process a just-stashed photo now. Returns what to tell the sender."""
    rows = _rows("id = %s", (row_id, 1))
    if not rows:
        return KEPT_REPLY                                   # a tick already has it and will reply itself
    reply = _process(rows[0])
    return _resend(rows[0]) if reply is None else reply


def _photo_file(row: dict) -> Path:
    from workflows.inventory.whatsapp_bridge import INBOX, download
    if row["local_path"] and Path(row["local_path"]).exists():
        return Path(row["local_path"])
    if row["storage_path"] and storage_ready():
        return fetch(row["storage_path"], INBOX / f"retry_{row['id']}{row['suffix']}")
    if row["media_url"]:
        return download(row["media_url"], row["suffix"])
    raise FileNotFoundError("the photo is gone (not on disk, not in Supabase, no WhatsApp link)")


def run_once(send=None, limit: int = BATCH) -> int:
    """Retry the photos that are due. Returns how many messages were sent."""
    if send is None:
        from whatsapp.sender import send_text as send
    ensure_table()
    sent = 0
    for row in _rows("next_try_at <= now()", (limit,)):
        reply = _process(row)
        if reply is None:
            sent += send(row["sender"], _resend(row)) is not False
        elif reply is KEPT_REPLY or "was already sent" in reply:
            continue                                        # retried later / they resent it and it went through
        else:
            sent += send(row["sender"], f"Your bill photo from {_when(row)} is done:\n{reply}") is not False
    return sent


def run_forever() -> None:
    while True:
        try:
            run_once()
        except Exception as e:
            print(f"[photo retry] error: {e!r}", flush=True)
        time.sleep(CHECK_S)


def start_background() -> threading.Thread:
    t = threading.Thread(target=run_forever, name="photo-retry", daemon=True)
    t.start()
    return t
