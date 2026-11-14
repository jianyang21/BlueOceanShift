"""The alert runner, with time frozen: each test gets its own business with known payments."""
import uuid
from datetime import date, datetime, timedelta

import pytest
from psycopg.types.json import Jsonb

import workers.alert_runner as runner
import workflows.alerts.notify as notify
from db import get_conn
from rbac import invalidate_user
from workflows.alerts.models import ScheduledRule
from workflows.alerts.schedule import next_run
from workflows.finance.queries import TZ

FRI = date(2026, 11, 13)  # a Friday
PHONE = "919800000040"


def at(hh, mm=0, day=FRI):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=TZ)


class FakeSender:
    def __init__(self):
        self.sent = []

    def __call__(self, to, text):
        self.sent.append((to, text))
        return True


class Shop:
    def __init__(self, business_id, user_id):
        self.business_id, self.user_id, self.sender = business_id, user_id, FakeSender()

    def sale(self, when: datetime, amount: int):
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO transactions (txn_id, business_id, ts, amount, direction, status, payer_vpa,
                                             payer_name, counterparty_type, is_synthetic)
                   VALUES (%s, %s, %s, %s, 'credit', 'success', 'test@okdemo', 'Test', 'customer', FALSE)""",
                (f"T{uuid.uuid4().hex[:20]}", self.business_id, when, amount))

    def alert(self, rule: dict, domain="finance", next_run_at=None, source="test alert"):
        alert_id = f"test-{uuid.uuid4()}"
        with get_conn() as conn:
            conn.execute(
                """INSERT INTO alerts (alert_id, business_id, created_by, alert_type, domain, scope, rule,
                                       source_text, next_run_at)
                   VALUES (%s, %s, %s, %s, %s, 'personal', %s, %s, %s)""",
                (alert_id, self.business_id, self.user_id, rule["alert_type"], domain, Jsonb(rule), source,
                 next_run_at))
        return alert_id

    def tick(self, now):
        return runner.tick(now, send=self.sender, business_id=self.business_id)

    def row(self, alert_id):
        with get_conn() as conn:
            return conn.execute("SELECT * FROM alerts WHERE alert_id = %s", (alert_id,)).fetchone()


@pytest.fixture
def shop(seeded_db, monkeypatch):
    monkeypatch.setenv("ALERT_EOD_TIME", "21:30")
    monkeypatch.setenv("ADVISORY_TIME", "22:00")
    business_id, user_id = f"biz_test_{uuid.uuid4().hex[:8]}", f"u_test_{uuid.uuid4().hex[:8]}"
    with get_conn() as conn:
        conn.execute("INSERT INTO businesses (business_id, name) VALUES (%s, 'Test Runner Store')", (business_id,))
        conn.execute("INSERT INTO users (user_id, phone, name) VALUES (%s, %s, 'Runner Test')", (user_id, PHONE))
        conn.execute("INSERT INTO memberships (user_id, business_id, role) VALUES (%s, %s, 'owner')",
                     (user_id, business_id))
    invalidate_user(PHONE)
    yield Shop(business_id, user_id)
    with get_conn() as conn:
        conn.execute("DELETE FROM businesses WHERE business_id = %s", (business_id,))  # cascades the rest
        conn.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
    invalidate_user(PHONE)


def scheduled(**kw):
    return ScheduledRule(**kw).model_dump(mode="json")


@pytest.mark.integration
def test_once_alert_fires_exactly_once(shop):
    rule = scheduled(action="reminder", subject="call the bank", frequency="once", run_at="2026-11-13T18:00:00+05:30")
    a = shop.alert(rule, domain="general", next_run_at=next_run(ScheduledRule(**rule), at(9)))
    assert shop.tick(at(17, 59)) == []
    fired = shop.tick(at(18, 1))
    assert [(f.text, f.recipients) for f in fired] == [("Reminder: call the bank", 1)]
    assert shop.sender.sent[0][0] == PHONE and "Reminder: call the bank" in shop.sender.sent[0][1]
    assert shop.row(a)["is_active"] is False
    assert shop.tick(at(18, 2)) == []


@pytest.mark.integration
def test_daily_report_fires_at_its_time_and_moves_to_the_next_day(shop):
    shop.sale(at(10), 1000)
    shop.sale(at(10, day=FRI - timedelta(days=7)), 800)  # last Friday
    rule = scheduled(action="report", subject="sales", frequency="daily", time_of_day="22:00")
    a = shop.alert(rule, next_run_at=next_run(ScheduledRule(**rule), at(9)))
    assert shop.row(a)["next_run_at"] == at(22)
    assert shop.tick(at(21, 59)) == []
    fired = shop.tick(at(22))
    assert fired[0].text == ("Sales today: ₹1,000 from 1 payment. "
                             "That's 25% more than last Friday (₹800).")
    assert shop.row(a)["next_run_at"] == at(22, day=FRI + timedelta(days=1))
    assert shop.tick(at(22, 5)) == []


@pytest.mark.integration
def test_below_threshold_is_checked_only_at_end_of_day(shop):
    shop.sale(at(10), 3000)
    a = shop.alert({"alert_type": "threshold", "metric": "sales", "operator": "lt", "value": 5000})
    assert shop.tick(at(12)) == []                       # morning: of course sales are still low
    assert shop.row(a)["next_run_at"] == at(21, 30)
    assert shop.tick(at(21)) == []
    fired = shop.tick(at(21, 31))
    assert fired[0].text == "Today's sales so far: ₹3,000 from 1 payment, below your ₹5,000 alert."
    assert shop.tick(at(21, 45)) == []                   # once a day


@pytest.mark.integration
def test_above_threshold_fires_when_crossed_once_a_day(shop):
    a = shop.alert({"alert_type": "threshold", "metric": "sales", "operator": "gt", "value": 2000})
    shop.sale(at(10), 1500)
    assert shop.tick(at(10, 30)) == []
    shop.sale(at(11), 1000)
    assert shop.tick(at(11, 5))[0].text == "Today's sales so far: ₹2,500 from 2 payments, above your ₹2,000 alert."
    assert shop.tick(at(13)) == []                       # still above, but already told today
    tomorrow = FRI + timedelta(days=1)
    shop.sale(at(10, day=tomorrow), 2500)
    assert len(shop.tick(at(12, day=tomorrow))) == 1
    assert shop.row(a)["last_fired_at"] == at(12, day=tomorrow)


@pytest.mark.integration
def test_cooldown_is_respected(shop):
    shop.alert({"alert_type": "threshold", "metric": "sales", "operator": "lt", "value": 5000,
                "cooldown_minutes": 2 * 24 * 60})
    shop.tick(at(12))
    assert len(shop.tick(at(21, 31))) == 1
    sat = FRI + timedelta(days=1)
    shop.tick(at(12, day=sat))
    assert shop.tick(at(21, 31, day=sat)) == []          # within the 2-day cooldown


@pytest.mark.integration
def test_failed_payments_threshold(shop):
    with get_conn() as conn:
        for _ in range(3):
            conn.execute(
                """INSERT INTO transactions (txn_id, business_id, ts, amount, direction, status, payer_vpa,
                                             payer_name, counterparty_type, is_synthetic)
                   VALUES (%s, %s, %s, 100, 'credit', 'failed', 'x@okdemo', 'X', 'customer', FALSE)""",
                (f"T{uuid.uuid4().hex[:20]}", shop.business_id, at(10)))
    shop.alert({"alert_type": "threshold", "metric": "failed_payments", "operator": "gt", "value": 2})
    assert shop.tick(at(11))[0].text == "3 payments failed today (₹300), above your 2 alert."


@pytest.mark.integration
def test_declining_sales_advisory_at_advisory_time(shop):
    for n in range(8, 15):
        shop.sale(at(10, day=FRI - timedelta(days=n)), 1000)
    for n in range(1, 8):
        shop.sale(at(10, day=FRI - timedelta(days=n)), 800)
    shop.alert({"alert_type": "advisory", "metric": "collections", "pattern": "declining"})
    shop.alert({"alert_type": "advisory", "metric": "collections", "pattern": "increasing"})  # mustn't fire
    assert shop.tick(at(21)) == []                       # sets the first check for 22:00
    fired = shop.tick(at(22, 1))
    assert [f.text for f in fired] == [
        "UPI collections are slipping: the last 7 days brought ₹5,600, 20% less than the 7 days before (₹7,000)."]
    assert shop.tick(at(22, 30)) == []                   # next check tomorrow


@pytest.mark.integration
def test_weekly_advisory_is_checked_every_7_days(shop):
    a = shop.alert({"alert_type": "advisory", "metric": "collections", "pattern": "declining", "evaluation": "weekly"})
    shop.tick(at(21))                                    # sets the first check for 22:00
    shop.tick(at(22, 1))
    assert shop.row(a)["next_run_at"] == at(22, day=FRI + timedelta(days=7))


@pytest.mark.integration
def test_a_failing_scheduled_alert_does_not_block_the_others(shop):
    rule = scheduled(action="reminder", subject="pay rent", frequency="daily", time_of_day="18:00")
    broken = shop.alert({"alert_type": "scheduled", "frequency": "sometimes"}, domain="general",
                        next_run_at=at(17))              # a rule that can't be read
    failing = shop.alert(scheduled(action="reminder", subject="boom", frequency="daily", time_of_day="18:00"),
                         domain="general", next_run_at=at(17, 30))
    good = shop.alert(rule, domain="general", next_run_at=at(18))

    def send(to, text):
        if "boom" in text:
            raise RuntimeError("Vonage is down")
        return shop.sender(to, text)

    fired = runner.tick(at(18, 1), send=send, business_id=shop.business_id)
    assert [f.alert_id for f in fired] == [good]
    assert shop.row(broken)["next_run_at"] is None       # paused, not retried every minute
    assert shop.row(failing)["next_run_at"] == at(18, day=FRI + timedelta(days=1))  # moved on regardless
    assert runner.tick(at(18, 2), send=send, business_id=shop.business_id) == []


@pytest.mark.integration
def test_anomaly_advisory(shop):
    for k, amount in enumerate([950, 1000, 1050, 1000, 980, 1020, 990, 1010], start=1):
        shop.sale(at(10, day=FRI - timedelta(days=7 * k)), amount)
    shop.sale(at(10), 5000)
    shop.alert({"alert_type": "advisory", "metric": "upi payments", "pattern": "anomaly"})
    shop.tick(at(21))
    assert shop.tick(at(22, 1))[0].text == (
        "Unusual day: UPI collections so far today are ₹5,000, against ₹1,000 on a usual Friday (last 8 weeks).")


@pytest.mark.integration
def test_inventory_thresholds_wait_for_the_inventory_workflow(shop, monkeypatch):
    rule = {"alert_type": "threshold", "metric": "stock", "entity": "maggi", "operator": "gt", "value": 25}
    shop.alert(rule, domain="inventory")
    monkeypatch.delattr(runner.inventory, "metric_value", raising=False)
    assert shop.tick(at(12)) == []                       # skipped (logged once), nothing breaks
    monkeypatch.setattr(runner.inventory, "metric_value", lambda b, entity, metric, now=None: 30.0, raising=False)
    assert shop.tick(at(12, 5))[0].text == "Maggi stock: 30, above your 25 alert."


@pytest.mark.integration
def test_saving_a_scheduled_alert_sets_next_run_at(shop):
    from rbac import Decision, Scope
    from workflows.alerts.extractor import save_alert
    from workflows.alerts.models import AlertExtraction

    extraction = AlertExtraction(is_alert=True, domain="finance", rule=scheduled(
        action="report", subject="sales", frequency="weekly", time_of_day="09:30", days_of_week=["mon"]))
    decision = Decision(allowed=True, reason="Allowed.", permission="alerts.create", user_id=shop.user_id,
                        business_id=shop.business_id, scope=Scope.PERSONAL)
    with get_conn() as conn:
        alert_id = save_alert(conn, extraction, decision, "sales every monday 9:30", now=at(12))
    assert shop.row(alert_id)["next_run_at"] == at(9, 30, day=date(2026, 11, 16))


@pytest.mark.integration
def test_manual_fire_uses_the_alerts_own_words(shop, monkeypatch, capsys):
    fired = []
    monkeypatch.setattr(notify, "fire_alert", lambda alert_id, text: fired.append((alert_id, text)) or 1)
    a = shop.alert({"alert_type": "threshold", "metric": "sales", "operator": "lt", "value": 5000},
                   source="tell me if daily sales drop below 5000")
    notify.main(["--latest", PHONE])
    assert fired[-1] == (a, "tell me if daily sales drop below 5000")
    notify.main(["--id", a, "Sales are at 4,200"])
    assert fired[-1] == (a, "Sales are at 4,200")
    assert '("tell me if daily sales drop below 5000")' in capsys.readouterr().out  # mismatch is visible


# --------------------------------------------------------------------------- #
# The planted Megamart decline (data/synthetic/SCENARIOS.md #5) triggers an advisory
# --------------------------------------------------------------------------- #
@pytest.mark.integration
def test_planted_megamart_decline_triggers_an_advisory(seeded_db):
    from data.synthetic.generate import generate, load

    now = datetime.now(TZ)
    txns, planned = generate("biz_megamart", 60, 42, now)  # scenarios are planted from 35 days of history
    with get_conn() as conn:
        load(conn, "biz_megamart", txns, planned, reset=True)
    shop = Shop("biz_megamart", "u_priya")
    a = shop.alert({"alert_type": "advisory", "metric": "collections", "pattern": "declining"},
                   next_run_at=now - timedelta(minutes=1))
    try:
        fired = shop.tick(now)
        assert len(fired) == 1 and fired[0].text.startswith("UPI collections are slipping")
        assert "20% less than the 7 days before" in fired[0].text
        assert shop.sender.sent[0][0] == "919800000010"  # Priya, the owner who set it
    finally:
        with get_conn() as conn:
            conn.execute("DELETE FROM alerts WHERE alert_id = %s", (a,))
