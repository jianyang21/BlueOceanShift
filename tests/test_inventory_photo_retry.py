"""Bill photos that failed (network / Gemini) are kept and retried: workflows/inventory/photo_retry.py.

Postgres only (the photo_retry table is created on first use). Gemini, WhatsApp and Supabase are faked.
"""
import json

import httpx
import pytest

SENDER = "919800000001"


@pytest.fixture
def retry(seeded_db, monkeypatch, tmp_path):
    from workflows.inventory import photo_retry
    from workflows.inventory.store import db
    photo_retry.ensure_table()
    first = db().execute("SELECT coalesce(max(id), 0) FROM photo_retry").fetchone()[0]
    monkeypatch.delenv("SUPABASE_URL", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    sent = []

    def photo(content=b"bill photo"):
        p = tmp_path / f"bill{len(list(tmp_path.iterdir()))}.jpg"
        p.write_bytes(content)
        return p

    def due():                                    # make every waiting row due now
        db().execute("UPDATE photo_retry SET next_try_at = now() WHERE id > %s", (first,))

    def rows():
        return db().execute("SELECT status, tries, storage_path, local_path FROM photo_retry WHERE id > %s "
                            "ORDER BY id", (first,)).fetchall()

    yield type("R", (), {"m": photo_retry, "photo": staticmethod(photo), "due": staticmethod(due),
                         "rows": staticmethod(rows), "sent": sent,
                         "send": staticmethod(lambda to, text: sent.append((to, text)) or True)})
    db().execute("DELETE FROM photo_retry WHERE id > %s", (first,))


@pytest.mark.integration
def test_failed_photo_is_kept_once_and_the_sender_told_not_to_resend(retry):
    p = retry.photo()
    reply = retry.m.keep(SENDER, TimeoutError("network"), path=p)
    assert "No need to send it again" in reply
    retry.m.keep(SENDER, TimeoutError("network"), path=p)          # sent again while waiting: still one row
    assert retry.rows() == [("waiting", 0, None, str(p))]


@pytest.mark.integration
def test_retry_sends_the_reply_it_would_have_sent(retry, monkeypatch):
    from workflows.inventory import bill_flow
    retry.m.keep(SENDER, TimeoutError("network"), path=retry.photo())
    assert retry.m.run_once(send=retry.send) == 0                  # not due yet
    retry.due()
    monkeypatch.setattr(bill_flow, "process_bill", lambda path, phone: "Saved #7. Stock updated.")
    assert retry.m.run_once(send=retry.send) == 1
    assert retry.sent[0][0] == SENDER and "is done:\nSaved #7" in retry.sent[0][1]
    assert retry.rows()[0][:2] == ("done", 1)


@pytest.mark.integration
def test_still_failing_waits_longer_then_asks_to_resend(retry, monkeypatch):
    from workflows.inventory import bill_flow
    from workflows.inventory.store import db

    def boom(path, phone):
        raise RuntimeError("Gemini daily free quota exhausted")
    monkeypatch.setattr(bill_flow, "process_bill", boom)
    retry.m.keep(SENDER, TimeoutError("network"), path=retry.photo())
    for n in range(1, retry.m.MAX_TRIES):
        retry.due()
        retry.m.run_once(send=retry.send)
        assert retry.rows()[0][:2] == ("waiting", n)
    wait = db().execute("SELECT next_try_at - now() FROM photo_retry ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert wait.total_seconds() > retry.m.RETRY_MINUTES * 60 * 2       # backs off
    assert retry.sent == []
    retry.due()
    retry.m.run_once(send=retry.send)
    assert retry.rows()[0][0] == "given_up" and "Please send it again" in retry.sent[0][1]


@pytest.mark.integration
def test_resent_and_saved_meanwhile_is_not_reported_twice(retry, monkeypatch):
    from workflows.inventory import bill_flow
    retry.m.keep(SENDER, TimeoutError("network"), path=retry.photo())
    retry.due()
    monkeypatch.setattr(bill_flow, "process_bill",
                        lambda path, phone: "This photo was already sent on 14 Nov 10:00 (bill #3, ingested).")
    assert retry.m.run_once(send=retry.send) == 0 and retry.rows()[0][0] == "done"


@pytest.mark.integration
def test_photo_goes_to_supabase_and_comes_back_from_it(retry, monkeypatch, tmp_path):
    """Render's disk is wiped on restart: the retry must work from Supabase alone."""
    store, calls = {}, []

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path))
        assert req.headers["Authorization"] == "Bearer test-key"
        path = req.url.path.removeprefix("/storage/v1")
        if req.method == "POST" and path == "/bucket":
            store["bucket"] = json.loads(req.content)
            return httpx.Response(200, json={"name": "bill-photos"})
        if req.method == "POST" and path.startswith("/object/"):
            if "bucket" not in store:
                return httpx.Response(400, json={"error": "Bucket not found", "message": "Bucket not found"})
            store[path] = req.content
            return httpx.Response(200, json={"Key": path})
        if req.method == "GET" and path in store:
            return httpx.Response(200, content=store[path])
        return httpx.Response(404, json={"message": "not found"})

    monkeypatch.setenv("SUPABASE_URL", "https://demo.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_KEY", "test-key")
    monkeypatch.setattr(retry.m, "_client", lambda: httpx.Client(
        base_url="https://demo.supabase.co/storage/v1", transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer test-key", "apikey": "test-key"}))
    p = retry.photo(b"real bill bytes")
    retry.m.keep(SENDER, TimeoutError("network"), path=p)
    status, _, storage_path, _ = retry.rows()[0]
    assert storage_path and storage_path.startswith(f"{SENDER}/") and store["bucket"]["public"] is False
    p.unlink()                                                     # the server restarted: local copy gone

    from workflows.inventory import bill_flow, whatsapp_bridge
    monkeypatch.setattr(whatsapp_bridge, "INBOX", tmp_path / "inbox")
    got = []
    monkeypatch.setattr(bill_flow, "process_bill", lambda path, phone: got.append(path.read_bytes()) or "Saved #8.")
    retry.due()
    assert retry.m.run_once(send=retry.send) == 1 and got == [b"real bill bytes"]


@pytest.mark.integration
def test_every_photo_is_stashed_then_drained_at_once(retry, monkeypatch):
    from workflows.inventory import bill_flow, whatsapp_bridge as wb
    p = retry.photo()
    monkeypatch.setattr(wb, "download", lambda url, suffix: p)
    monkeypatch.setattr(wb, "send_text", retry.send)
    monkeypatch.setattr(bill_flow, "process_bill", lambda path, phone: "Saved #9. Stock updated.")
    wb.handle_photo(SENDER, "https://media.example/ok", ".jpg")
    assert retry.sent == [(SENDER, "Saved #9. Stock updated.")]   # same instant reply as before
    assert retry.rows() == [("done", 1, None, str(p))]
    retry.due()
    assert retry.m.run_once(send=retry.send) == 0                  # the tick doesn't process it again


@pytest.mark.integration
def test_bridge_keeps_a_photo_that_fails_and_the_tick_retries_it(retry, monkeypatch):
    from workers import jobs
    from workflows.inventory import bill_flow, whatsapp_bridge as wb
    p = retry.photo()
    monkeypatch.setattr(wb, "download", lambda url, suffix: p)
    monkeypatch.setattr(wb, "send_text", retry.send)

    def boom(path, phone):
        raise httpx.ConnectTimeout("Gemini unreachable")
    monkeypatch.setattr(bill_flow, "process_bill", boom)
    wb.handle_photo(SENDER, "https://media.example/abc", ".jpg")
    assert "No need to send it again" in retry.sent[-1][1] and retry.rows()[0][0] == "waiting"
    # /tasks/tick (Render's cron) runs it after the team's jobs; their default_jobs() list is untouched
    ran_retry = []
    monkeypatch.setattr(retry.m, "run_once", lambda: ran_retry.append(1) or 0)
    monkeypatch.setattr(jobs, "_jobs", [jobs.Job("team", 0, lambda: 0)])   # stand-in for the team's jobs
    wb._with_photo_retry()                                         # already wrapped: wrapping again is a no-op
    assert jobs.run_due(clock=lambda: 1e12) == {"team": 0, "photo_retry": 0} and ran_retry
    assert [j.name for j in jobs.default_jobs()] == ["alerts", "reminders", "weekly_report"]
