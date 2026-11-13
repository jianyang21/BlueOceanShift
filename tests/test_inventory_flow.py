"""
Inventory workflow end to end on the local DB: RBAC gate -> bill -> stock -> alerts, and the WhatsApp routing.

Needs the shop data (python -m workflows.inventory.setup_db --dataset ...). The vision model is never called:
each test bill is a generated image whose "read" is put in the cache first. Every row a test creates is removed
and every stock quantity it touched is put back.
"""
import json
import random
import uuid

import pytest

pytestmark = pytest.mark.integration

M = "M002"                                   # Lakshmi Bakery & Sweets (shop data)
OWNER, STAFF = "919841556677", "919003341209"
SHARMA_OWNER = "919800000001"                # dev seed business without stock data
UNKNOWN = "919999999999"
BREAD, RUSK = "B004", "B023"


@pytest.fixture
def shop_data(seeded_db):
    """Skip unless setup_db loaded the shop data (its products, and the shop people like OWNER as RBAC users)."""
    from workflows.inventory.store import db

    if not db().execute("SELECT to_regclass('public.products') IS NOT NULL").fetchone()[0]:
        pytest.skip("shop data not loaded - run python -m workflows.inventory.setup_db --dataset <path>")


@pytest.fixture
def shop(shop_data, tmp_path, monkeypatch):
    from workflows.inventory import stock_alerts
    from workflows.inventory.store import db

    sent = []
    monkeypatch.setattr(stock_alerts, "SEND", lambda to, text: sent.append((to, text)) or True)
    monkeypatch.setattr(stock_alerts, "MODE", "inline")
    monkeypatch.setattr(stock_alerts, "REPEAT_HOURS", 0)      # earlier runs' alerts must not suppress these
    monkeypatch.setattr(stock_alerts, "EVALUATOR", stock_alerts.Evaluator())
    first = db().execute("SELECT coalesce(max(extraction_id), 0) FROM bill_extractions").fetchone()[0]
    t0 = db().execute("SELECT localtimestamp").fetchone()[0]
    qty = dict(db().execute("SELECT sku, qty_on_hand FROM inventory WHERE merchant_id=%s AND sku IN (%s, %s)",
                            (M, BREAD, RUSK)).fetchall())

    def set_qty(sku, q):
        cur = db().execute("SELECT qty_on_hand FROM inventory WHERE merchant_id=%s AND sku=%s", (M, sku)).fetchone()[0]
        db().execute("SELECT inv_recalc(%s, %s, %s::numeric)", (M, sku, q - float(cur)))
        db().execute("UPDATE inventory SET shortfall=0 WHERE merchant_id=%s AND sku=%s", (M, sku))

    def bill(items, seller="Lakshmi Bakery"):
        """A photo the cache already knows: items = [(name, qty, rate)]."""
        from PIL import Image
        from workflows.inventory.vision import seed_cache
        import hashlib
        p = tmp_path / f"{uuid.uuid4().hex}.png"
        Image.frombytes("L", (16, 16), random.randbytes(256)).save(p)
        lines = [{"name_as_written": n, "qty_as_written": str(q), "qty": q, "unit": None, "rate": r, "amount": q * r,
                  "batch": None, "expiry": None} for n, q, r in items]
        seed_cache(hashlib.sha256(p.read_bytes()).hexdigest(),
                   {"seller": seller, "bill_no": None, "date": None, "items": lines, "lines": [],
                    "subtotal": None, "discount": None, "tax_total": None,
                    "total": sum(q * r for _, q, r in items), "payment_note": None}, "test")
        return p

    yield type("Shop", (), {"sent": sent, "set_qty": staticmethod(set_qty), "bill": staticmethod(bill),
                            "qty": staticmethod(lambda sku: float(db().execute(
                                "SELECT qty_on_hand FROM inventory WHERE merchant_id=%s AND sku=%s", (M, sku)).fetchone()[0])),
                            "shortfall": staticmethod(lambda sku: float(db().execute(
                                "SELECT shortfall FROM inventory WHERE merchant_id=%s AND sku=%s", (M, sku)).fetchone()[0]))})

    refs = []
    for eid, st, ref in db().execute("SELECT extraction_id, status, ingested_ref FROM bill_extractions "
                                     "WHERE extraction_id > %s", (first,)).fetchall():
        if st == "ingested":
            db().execute("SELECT undo_bill(%s)", (eid,))
        if ref:
            refs.append(ref)
    for sku, q in qty.items():
        set_qty(sku, float(q))
    for t, col in (("sale_items", "sale_id"), ("sales", "sale_id"), ("purchase_items", "purchase_id"),
                   ("purchases", "purchase_id")):
        db().execute(f"DELETE FROM {t} WHERE {col} = ANY(%s)", (refs,))
    db().execute("DELETE FROM inventory_movements WHERE ref_id = ANY(%s) OR (ref_id IN ('whatsapp') AND merchant_id=%s "
                 "AND sku IN (%s, %s) AND date = current_date)", (refs, M, BREAD, RUSK))
    db().execute("DELETE FROM bill_extractions WHERE extraction_id > %s", (first,))
    db().execute("DELETE FROM shop_memory WHERE first_seen >= %s", (t0,))
    db().execute("DELETE FROM stock_alerts WHERE created_at >= %s", (t0,))


def test_unregistered_and_unset_up_shops_are_refused(shop):
    from workflows.inventory.bill_flow import process_bill
    p = shop.bill([("Milk Bread", 1, 40)])
    assert "isn't registered" in process_bill(p, UNKNOWN)
    assert "isn't set up" in process_bill(p, SHARMA_OWNER)


def test_sale_saves_and_moves_stock(shop):
    from workflows.inventory.bill_flow import process_bill
    shop.set_qty(RUSK, 10)
    reply = process_bill(shop.bill([("Rusk", 2, 52)]), STAFF)
    assert reply.startswith("Saved #")
    assert shop.qty(RUSK) == 8


def test_overselling_stops_at_zero_and_asks_owner_to_recount(shop):
    from workflows.inventory.bill_flow import process_bill
    shop.set_qty(BREAD, 0)
    assert process_bill(shop.bill([("Milk Bread", 1, 40)]), STAFF).startswith("Saved #")
    assert shop.qty(BREAD) == 0 and shop.shortfall(BREAD) == 1
    recount = [(to, t) for to, t in shop.sent if t.startswith("Recount needed: Milk Bread")]
    assert [to for to, _ in recount] == [OWNER]


def test_same_photo_twice_is_not_saved_twice(shop):
    from workflows.inventory.bill_flow import process_bill
    shop.set_qty(RUSK, 10)
    p = shop.bill([("Rusk", 1, 52)])
    process_bill(p, STAFF)
    assert "already sent" in process_bill(p, STAFF)
    assert shop.qty(RUSK) == 9


def test_only_owner_corrects_stock(shop):
    from workflows.inventory.bill_flow import handle_message
    shop.set_qty(BREAD, 0)
    assert "Only the owner" in handle_message(STAFF, f"STOCK {BREAD} 12")
    assert "set to 12" in handle_message(OWNER, f"STOCK {BREAD} 12")
    assert shop.qty(BREAD) == 12


def test_staff_undo_puts_stock_back(shop):
    from workflows.inventory.bill_flow import handle_message, process_bill
    shop.set_qty(RUSK, 10)
    process_bill(shop.bill([("Rusk", 3, 52)]), STAFF)
    assert shop.qty(RUSK) == 7
    assert "undone" in handle_message(STAFF, "UNDO")
    assert shop.qty(RUSK) == 10


def test_threshold_alert_from_alerts_workflow_fires_when_crossed(shop):
    """'tell me when milk bread goes below 5' (saved by workflows/alerts) is checked on stock changes."""
    from db import get_conn
    from workflows.inventory.bill_flow import handle_message
    alert_id = f"test-{uuid.uuid4()}"
    rule = {"alert_type": "threshold", "metric": "stock", "entity": "milk bread", "operator": "lt", "value": 5,
            "unit": None, "cooldown_minutes": 60}
    with get_conn() as conn:
        conn.execute("INSERT INTO alerts (alert_id, business_id, created_by, alert_type, domain, scope, rule, source_text) "
                     "VALUES (%s,%s,'E004','threshold','inventory','personal',%s,'tell me when milk bread goes below 5')",
                     (alert_id, M, json.dumps(rule)))
    shop.set_qty(BREAD, 10)
    handle_message(OWNER, f"STOCK {BREAD} 8")                       # still above 5: nothing
    assert not any("you asked" in t for _, t in shop.sent)
    handle_message(OWNER, f"STOCK {BREAD} 3")                       # crosses below 5: fires once
    fired = [(to, t) for to, t in shop.sent if "you asked" in t]
    assert len(fired) == 1 and fired[0][0] == OWNER
    assert "Milk Bread" in fired[0][1] and "Reply STOP" in fired[0][1]
    handle_message(OWNER, f"STOCK {BREAD} 2")                       # stays below: no repeat
    assert len([t for _, t in shop.sent if "you asked" in t]) == 1


# --------------------------------------------------------------------------- #
# WhatsApp routing: photos and bill replies come to us, everything else to whatsapp/server.py
# --------------------------------------------------------------------------- #
@pytest.fixture
def bridge(monkeypatch):
    from whatsapp import server as wa
    from workflows.inventory import whatsapp_bridge as wb
    calls = []
    monkeypatch.setattr(wb, "handle_photo", lambda s, url, suf: calls.append(("photo", s, url)))
    monkeypatch.setattr(wb, "handle_text", lambda s, t: calls.append(("inventory", s, t)))
    monkeypatch.setattr(wa, "handle_message", lambda s, n, t: calls.append(("team", s, t)))
    # Webhook auth: open dev mode, so unsigned test posts aren't rejected with 401 before routing.
    for name in ("VONAGE_SIGNATURE_SECRET", "WEBHOOK_TOKEN", "VONAGE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("APP_ENV", "dev")
    # whatsapp/server.py's Redis guards: every message is new and within the rate limit.
    monkeypatch.setattr(wa, "is_duplicate", lambda uuid: False)
    monkeypatch.setattr(wa, "check_rate", lambda phone, member=None: "allow")

    class RunNow:                                   # run the bridge's handler inline instead of in a thread
        def __init__(self, target, args=(), daemon=None, **_):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    class InlinePool:                               # and the server's worker pool too
        def submit(self, fn, *args):
            fn(*args)

    monkeypatch.setattr(wb.threading, "Thread", RunNow)
    monkeypatch.setattr(wa, "_pool", InlinePool())
    return wb.app.test_client(), calls


def test_photo_goes_to_inventory(seeded_db, bridge):
    client, calls = bridge
    client.post("/webhooks/inbound", json={"message_type": "image", "from": STAFF, "image": {"url": "https://x/y"}})
    assert calls == [("photo", STAFF, "https://x/y")]


def test_commands_go_to_inventory_other_text_to_the_team_server(shop_data, bridge):
    # OWNER is a shop-data user: without setup_db that number isn't in RBAC, so bill_flow.wants() rightly says "not ours"
    client, calls = bridge
    client.post("/webhooks/inbound", json={"message_type": "text", "from": OWNER, "text": "STOCK B004 12"})
    client.post("/webhooks/inbound", json={"message_type": "text", "from": OWNER, "text": "remind me at 5pm"})
    client.post("/webhooks/inbound", json={"message_type": "text", "from": OWNER, "text": "stop"})
    assert [c[0] for c in calls] == ["inventory", "team", "team"]
