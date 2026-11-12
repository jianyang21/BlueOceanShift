"""Daily "still below" reminders, on the local DB with the shop data. WhatsApp is stubbed; no stock rows change."""
import json
import uuid

import pytest

pytestmark = pytest.mark.integration

M, SKU, OWNER_ID = "M002", "B004", "E004"          # Lakshmi Bakery, Milk Bread, its owner


@pytest.fixture
def alert(seeded_db):
    from db import get_conn
    with get_conn() as conn:
        if conn.execute("SELECT to_regclass('public.alert_state') IS NULL AS missing").fetchone()["missing"]:
            pytest.skip("shop data / cdc.sql not loaded - run python -m workflows.inventory.setup_db")
        qty = float(conn.execute("SELECT qty_on_hand FROM inventory WHERE merchant_id=%s AND sku=%s",
                                 (M, SKU)).fetchone()["qty_on_hand"])
        alert_id = f"test-rem-{uuid.uuid4()}"
        rule = {"alert_type": "threshold", "metric": "stock", "entity": SKU, "operator": "lt", "value": qty + 5}
        conn.execute("INSERT INTO alerts (alert_id, business_id, created_by, alert_type, domain, scope, rule, "
                     "source_text) VALUES (%s,%s,%s,'threshold','inventory','personal',%s,'test reminder')",
                     (alert_id, M, OWNER_ID, json.dumps(rule)))
        conn.execute("INSERT INTO alert_state (alert_id, is_true, last_value) VALUES (%s, TRUE, %s)", (alert_id, qty))
        conn.execute("INSERT INTO alert_deliveries (alert_id, user_id, sent_at) "
                     "VALUES (%s, %s, now() - interval '25 hours')", (alert_id, OWNER_ID))
    sent = []

    def run():
        from workflows.alerts.reminders import run_once
        return [r for r in run_once(send=lambda to, t: sent.append((to, t)) or True) if r["alert_id"] == alert_id]

    yield type("A", (), {"id": alert_id, "sent": sent, "run": staticmethod(run), "qty": qty})
    with get_conn() as conn:
        conn.execute("DELETE FROM alerts WHERE alert_id=%s", (alert_id,))     # cascades state + deliveries


def _sql(q, *args):
    from db import get_conn
    with get_conn() as conn:
        conn.execute(q, args)


def test_reminds_once_a_day_while_still_true(alert):
    out = alert.run()                                        # last message 25 h ago, still below: remind
    assert len(out) == 1 and out[0]["kind"] == "reminder"
    assert "Still below your limit" in alert.sent[0][1] and "Milk Bread" in alert.sent[0][1]
    assert "Reply STOP" in alert.sent[0][1]
    assert alert.run() == []                                 # just reminded: not again on the next pass


def test_no_reminder_within_24h_of_a_message(alert):
    _sql("UPDATE alert_deliveries SET sent_at = now() - interval '2 hours' WHERE alert_id=%s", alert.id)
    assert alert.run() == [] and alert.sent == []


def test_recovered_value_is_not_reminded_and_resets_state(alert):
    from db import get_conn
    _sql("UPDATE alerts SET rule = jsonb_set(rule, '{value}', to_jsonb(%s::numeric)) WHERE alert_id=%s",
         alert.qty - 1, alert.id)                            # limit now below the current stock: recovered
    assert alert.run() == [] and alert.sent == []
    with get_conn() as conn:
        assert conn.execute("SELECT is_true FROM alert_state WHERE alert_id=%s", (alert.id,)).fetchone()["is_true"] is False


def test_concurrent_runner_holding_the_lock_is_skipped(alert):
    from db import get_conn
    with get_conn() as other:                                # another runner is mid-send on this alert
        other.execute("SELECT 1 FROM alert_state WHERE alert_id=%s FOR UPDATE", (alert.id,))
        assert alert.run() == []
    assert len(alert.run()) == 1                             # lock released: now it goes out, once


def test_stopped_alert_is_not_reminded(alert):
    _sql("UPDATE alerts SET is_active = FALSE WHERE alert_id=%s", alert.id)
    assert alert.run() == []
