"""Advisory alerts on bills and stock, end to end through the alert runner, with time frozen.

Each test gets its own throwaway shop (merchant + business + owner + one product), so the real shop data is
never touched. Needs the shop tables (python -m workflows.inventory.setup_db --dataset <path>).
"""
import uuid
from datetime import date, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

import workers.alert_runner as runner
from db import get_conn
from rbac import invalidate_user
from workflows.alerts import series
from workflows.alerts.advisory_metrics import metric
from workflows.finance.queries import TZ

pytestmark = pytest.mark.integration

FRI = date(2026, 11, 13)
PHONE = "919800000041"
SKU = "TMAG"


def at(hh, mm=0, day=FRI):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=TZ)


class Sender:
    def __init__(self):
        self.sent = []

    def __call__(self, to, text):
        self.sent.append((to, text))
        return True


class Shop:
    def __init__(self, business_id, user_id):
        self.business_id, self.user_id, self.sender = business_id, user_id, Sender()

    def bill(self, day: date, total: float, qty: float = 0, status="completed"):
        sale_id = f"TS{uuid.uuid4().hex[:16]}"
        with get_conn() as conn:
            conn.execute("INSERT INTO sales (sale_id, merchant_id, ts, payment_mode, total, item_count, status) "
                         "VALUES (%s, %s, %s, 'cash', %s, 1, %s)",
                         (sale_id, self.business_id, datetime.combine(day, datetime.min.time()).replace(hour=10),
                          total, status))
            if qty:
                conn.execute("INSERT INTO sale_items (sale_id, line_no, sku, qty, unit_price, amount) "
                             "VALUES (%s, 1, %s, %s, %s, %s)", (sale_id, SKU, qty, total / qty, total))
        return sale_id

    def set_stock(self, qty):
        with get_conn() as conn:
            conn.execute("UPDATE inventory SET qty_on_hand = %s WHERE merchant_id = %s AND sku = %s",
                         (qty, self.business_id, SKU))

    def alert(self, rule: dict, next_run_at=None):
        alert_id = f"test-{uuid.uuid4()}"
        domain = "inventory" if rule.get("metric") == "stock" else "finance"
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO alerts (alert_id, business_id, created_by, alert_type, domain, scope, rule,
                                       source_text, next_run_at)
                   VALUES (%s, %s, %s, 'advisory', %s, 'personal', %s, 'test', %s)""",
                (alert_id, self.business_id, self.user_id, domain, Jsonb({"alert_type": "advisory", **rule}),
                 next_run_at))
        return alert_id

    def tick(self, now):
        return runner.tick(now, send=self.sender, business_id=self.business_id)

    def stored(self, name, entity=""):
        with get_conn() as conn:
            rows = conn.execute("SELECT day, value FROM daily_metrics WHERE business_id = %s AND metric = %s "
                                "AND entity = %s ORDER BY day", (self.business_id, name, entity)).fetchall()
        return {r["day"]: float(r["value"]) for r in rows}


@pytest.fixture
def shop(seeded_db, monkeypatch):
    with get_conn() as conn:
        if not conn.execute("SELECT to_regclass('public.sales') IS NOT NULL AS ok").fetchone()["ok"]:
            pytest.skip("shop data not loaded - run python -m workflows.inventory.setup_db --dataset <path>")
    monkeypatch.setenv("ADVISORY_TIME", "22:00")
    b, u = f"TM{uuid.uuid4().hex[:8]}", f"u_test_{uuid.uuid4().hex[:8]}"
    with get_conn() as conn:
        conn.execute("INSERT INTO merchants (merchant_id, name) VALUES (%s, 'Test Advisory Store')", (b,))
        conn.execute("INSERT INTO businesses (business_id, name) VALUES (%s, 'Test Advisory Store')", (b,))
        conn.execute("INSERT INTO users (user_id, phone, name) VALUES (%s, %s, 'Advisory Test')", (u, PHONE))
        conn.execute("INSERT INTO memberships (user_id, business_id, role) VALUES (%s, %s, 'owner')", (u, b))
        conn.execute("INSERT INTO products (merchant_id, sku, name, unit) VALUES (%s, %s, 'Maggi Noodles 70g', 'pcs')",
                     (b, SKU))
        conn.execute("INSERT INTO inventory (merchant_id, sku, qty_on_hand, unit, reorder_level) "
                     "VALUES (%s, %s, 1000, 'pcs', 0)", (b, SKU))
    invalidate_user(PHONE)
    yield Shop(b, u)
    with get_conn() as conn:
        conn.execute("DELETE FROM sale_items WHERE sale_id IN (SELECT sale_id FROM sales WHERE merchant_id = %s)", (b,))
        for table in ("sales", "inventory_movements", "inventory", "products"):
            conn.execute(f"DELETE FROM {table} WHERE merchant_id = %s", (b,))
        conn.execute("DELETE FROM businesses WHERE business_id = %s", (b,))   # cascades alerts, daily_metrics
        conn.execute("DELETE FROM merchants WHERE merchant_id = %s", (b,))
        conn.execute("DELETE FROM users WHERE user_id = %s", (u,))
    invalidate_user(PHONE)


def two_weeks(shop, before, last, qty_before=0, qty_last=0):
    for n in range(8, 15):
        shop.bill(FRI - timedelta(days=n), before, qty_before)
    for n in range(1, 8):
        shop.bill(FRI - timedelta(days=n), last, qty_last)


def test_sales_means_bills(shop):
    two_weeks(shop, 1000, 800)
    shop.bill(FRI - timedelta(days=2), 5000, status="cancelled")           # cancelled bills don't count
    shop.alert({"metric": "sales", "pattern": "declining"}, next_run_at=at(22))
    shop.alert({"metric": "sales", "pattern": "increasing"}, next_run_at=at(22))
    fired = shop.tick(at(22, 1))
    assert [f.text for f in fired] == [
        "Sales are slipping: the last 7 days brought ₹5,600, 20% less than the 7 days before (₹7,000)."]
    [(to, text)] = shop.sender.sent
    assert to == PHONE and fired[0].text in text
    assert shop.tick(at(22, 2)) == []                                      # claimed: next check tomorrow


def test_item_sales(shop):
    two_weeks(shop, 300, 200, qty_before=30, qty_last=20)
    shop.alert({"metric": "sales", "entity": SKU, "pattern": "declining"}, next_run_at=at(22))
    [f] = shop.tick(at(22, 1))
    assert f.text == ("Maggi Noodles 70g sales are slipping: 140 pcs in the last 7 days, 33% fewer than the "
                      "7 days before (210 pcs).")
    assert shop.stored("sales", SKU)[FRI - timedelta(days=1)] == 20


def test_history_is_computed_once_and_only_recent_days_are_recomputed(shop):
    two_weeks(shop, 1000, 1000)
    mt = metric("sales")
    with series.connect() as conn:
        first = series.history(conn, mt, shop.business_id, None, FRI - timedelta(days=14), FRI)
    assert len(first) == 15 and first[FRI - timedelta(days=3)] == 1000 and first[FRI] == 0
    assert shop.stored("sales") == first                                   # all 15 days stored

    shop.bill(FRI - timedelta(days=3), 500)                                # late bill on an old (final) day
    shop.bill(FRI - timedelta(days=1), 500)                                # ... and on yesterday
    with series.connect() as conn:
        again = series.history(conn, mt, shop.business_id, None, FRI - timedelta(days=14), FRI)
    assert again[FRI - timedelta(days=1)] == 1500                          # yesterday is always recomputed
    assert again[FRI - timedelta(days=3)] == 1000                          # an old day is read, not rescanned

    series.invalidate(shop.business_id, FRI - timedelta(days=3))           # what a back-dated bill does
    with series.connect() as conn:
        fixed = series.history(conn, mt, shop.business_id, None, FRI - timedelta(days=14), FRI)
    assert fixed[FRI - timedelta(days=3)] == 1500


def test_stock_history_starts_today_and_then_trends(shop):
    a = shop.alert({"metric": "stock", "entity": SKU, "pattern": "declining"}, next_run_at=at(22))
    shop.set_stock(25)
    assert shop.tick(at(22, 1)) == []                                      # no history yet: nothing to compare
    assert shop.stored("stock", SKU) == {FRI: 25}                          # but tonight's reading is kept

    with get_conn() as conn:                                               # two weeks of nightly readings later
        for n in range(1, 15):
            day = FRI + timedelta(days=n)
            conn.execute("INSERT INTO daily_metrics (business_id, metric, entity, day, value) "
                         "VALUES (%s, 'stock', %s, %s, %s)", (shop.business_id, SKU, day, 40 if n <= 7 else 20))
        conn.execute("UPDATE alerts SET next_run_at = %s WHERE alert_id = %s", (at(22, day=FRI + timedelta(15)), a))
    [f] = shop.tick(at(22, 1, day=FRI + timedelta(days=15)))
    assert f.text == ("Maggi Noodles 70g stock is falling: it averaged 20 pcs over the last 7 days, 50% lower "
                      "than the 7 days before (40 pcs).")


def test_weekly_stock_alert_still_gets_a_reading_every_night(shop):
    shop.alert({"metric": "stock", "entity": SKU, "pattern": "declining", "evaluation": "weekly"},
               next_run_at=at(22))
    shop.set_stock(30)
    shop.tick(at(22, 1))
    shop.set_stock(28)
    shop.tick(at(22, 1, day=FRI + timedelta(days=1)))                      # not due, but still read
    assert shop.stored("stock", SKU) == {FRI: 30, FRI + timedelta(days=1): 28}


def test_a_claimed_alert_is_skipped_by_other_runners(shop):
    a = shop.alert({"metric": "sales", "pattern": "declining"}, next_run_at=at(22))
    with get_conn() as other:                                              # another runner is busy with it
        other.execute("SELECT 1 FROM alerts WHERE alert_id = %s FOR UPDATE", (a,))
        assert runner._claim_advisories(at(22, 1), runner.time(22), shop.business_id) == []
    [row] = runner._claim_advisories(at(22, 1), runner.time(22), shop.business_id)
    assert row["alert_id"] == a and row["next_run_at"] == at(22, day=FRI + timedelta(days=1))
