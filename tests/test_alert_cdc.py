"""Alerts CDC, offline: Debezium event parsing, metric registry, creation-time checks, fire-once logic.

No Postgres/Kafka: on_change runs against a small fake connection.
"""
import json

import pytest

from workflows.alerts import cdc, threshold
from workflows.alerts.extractor import watch_problem
from workflows.alerts.metrics import METRICS, all_tables, for_table, metric
from workflows.alerts.models import ThresholdRule


# --------------------------------------------------------------------------- Debezium events
def test_parse_event_reads_table_before_after():
    raw = json.dumps({"before": {"sku": "A", "qty_on_hand": "9"}, "after": {"sku": "A", "qty_on_hand": "4"},
                      "source": {"table": "inventory"}, "op": "u"}).encode()
    assert cdc.parse_event("mb.public.inventory", raw) == cdc.Event(
        "inventory", {"sku": "A", "qty_on_hand": "9"}, {"sku": "A", "qty_on_hand": "4"})


def test_parse_event_falls_back_to_topic_and_unwraps_payload():
    raw = json.dumps({"payload": {"before": None, "after": {"merchant_id": "M1"}}}).encode()
    assert cdc.parse_event("mb.public.bank_ledger", raw) == cdc.Event("bank_ledger", None, {"merchant_id": "M1"})


def test_parse_event_keeps_commit_time():
    raw = json.dumps({"before": None, "after": {}, "source": {"table": "inventory", "ts_ms": 1_000_000}}).encode()
    ev = cdc.parse_event("mb.public.inventory", raw)
    assert ev.ts_ms == 1_000_000 and ev.age_s(now=1_060) == 60


# --------------------------------------------------------------------------- routing: stale events, heartbeat
@pytest.fixture
def routed(monkeypatch):
    calls = []
    from workflows.inventory import stock_alerts
    monkeypatch.setattr(stock_alerts.EVALUATOR, "handle", lambda b, a: calls.append("builtin") or [])
    monkeypatch.setattr(threshold, "on_change", lambda t, b, a, use_event_value=True:
                        calls.append(f"threshold:{t}" + ("" if use_event_value else ":current")) or [])
    return calls


def test_fresh_inventory_event_runs_builtins(routed):
    import time
    cdc.handle(cdc.Event("inventory", None, {"merchant_id": "M1"}, int(time.time() * 1000)))
    assert routed == ["builtin"]                 # EVALUATOR.handle calls on_change itself


def test_stale_inventory_event_skips_builtins_but_checks_thresholds(routed):
    cdc.handle(cdc.Event("inventory", None, {"merchant_id": "M1"}, 1_000))      # 1970: very old
    assert routed == ["threshold:inventory:current"]


def test_stale_event_on_any_table_uses_current_value(routed):
    cdc.handle(cdc.Event("bank_ledger", None, {"merchant_id": "M1"}, 1_000))
    assert routed == ["threshold:bank_ledger:current"]


def test_heartbeat_is_ignored(routed):
    assert cdc.handle(cdc.Event("debezium_heartbeat", None, {"id": 1})) == [] and routed == []


def test_transient_errors_are_recognised():
    import psycopg
    assert cdc.is_transient(psycopg.OperationalError("server closed the connection"))
    assert not cdc.is_transient(KeyError("sku"))


# --------------------------------------------------------------------------- consumer loop: retry, never drop
class FakeMsg:
    def __init__(self, offset, value):
        self._o, self._v = offset, value

    def error(self): return None
    def topic(self): return "mb.public.bank_ledger"
    def partition(self): return 0
    def offset(self): return self._o
    def value(self): return self._v


def _run_with(monkeypatch, msgs, handle):
    """Drive cdc.run() with a fake Kafka consumer; returns (handled, committed offsets, seeks)."""
    import confluent_kafka
    log = {"commits": [], "seeks": []}
    queue = list(msgs)

    class FakeConsumer:
        def __init__(self, conf): pass
        def subscribe(self, topics): pass
        def poll(self, timeout): return queue.pop(0) if queue else None
        def commit(self, message, asynchronous): log["commits"].append(message.offset())
        def close(self): pass

        def seek(self, tp):                      # re-deliver the same message next
            log["seeks"].append(tp.offset)
            queue.insert(0, next(m for m in msgs if m.offset() == tp.offset))

    monkeypatch.setattr(confluent_kafka, "Consumer", FakeConsumer)
    monkeypatch.setattr(cdc, "handle", handle)
    monkeypatch.setattr(cdc.time, "sleep", lambda s: None)
    cdc.run(once=True)
    return log


def _ev(o):
    return FakeMsg(o, json.dumps({"before": None, "after": {"merchant_id": "M1"}, "source": {"table": "bank_ledger"}}).encode())


def test_db_outage_is_retried_not_committed(monkeypatch):
    import psycopg
    fails = {"n": 3}

    def handle(ev):
        if fails["n"]:
            fails["n"] -= 1
            raise psycopg.OperationalError("connection refused")
        return []
    log = _run_with(monkeypatch, [_ev(0), _ev(1)], handle)
    assert log["seeks"] == [0, 0, 0]             # same event retried 3 times
    assert log["commits"] == [0, 1]              # committed only once it succeeded, then the next one


def test_poison_event_is_skipped_after_max_attempts(monkeypatch):
    def handle(ev):
        if ev.after.get("merchant_id") == "M1":
            raise KeyError("bad row")
        return []
    log = _run_with(monkeypatch, [_ev(0)], handle)
    assert len(log["seeks"]) == cdc.MAX_ATTEMPTS - 1 and log["commits"] == [0]


@pytest.mark.parametrize("raw", [None, b"", b"not json", b'{"schema": {}}'])
def test_parse_event_ignores_tombstones_and_junk(raw):
    assert cdc.parse_event("mb.public.inventory", raw) is None


# --------------------------------------------------------------------------- registry
def test_metric_aliases_and_tables():
    assert metric("Stock").name == "stock" and metric("bank balance").name == "balance"
    assert metric("revenue").name == "sales" and metric("selling price").name == "price"
    assert metric("footfall") is None
    assert {m.name for m in for_table("products")} == {"price", "cost"}
    assert all_tables() == {"inventory", "products", "sales", "sale_items", "bank_ledger"}


def test_aliases_are_unique():
    names = [n for m in METRICS for n in m.names]
    assert len(names) == len(set(names))


def _rule(**kw):
    return ThresholdRule.model_validate({"alert_type": "threshold", "operator": "lt", "value": 20, **kw})


def test_watch_problem_asks_instead_of_saving_unwatchable_alerts():
    assert watch_problem(_rule(metric="stock", entity="maggi")) is None
    assert watch_problem(_rule(metric="balance")) is None
    assert watch_problem(_rule(metric="sales")) is None
    assert "Which item" in watch_problem(_rule(metric="stock"))
    assert "can't watch" in watch_problem(_rule(metric="footfall"))


# --------------------------------------------------------------------------- on_change with a fake DB
class FakeDB:
    def __init__(self, alerts, values):
        self.alerts, self.values, self.state, self.deliveries = alerts, values, {}, []
        self.recently_sent = set()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=()):
        rows = []
        if "FROM alerts WHERE business_id" in sql:
            m, names = args
            rows = [a for a in self.alerts if a["business"] == m and a["rule"]["metric"] in names]
        elif "INSERT INTO alert_state" in sql and "TRUE, %s" in sql:     # claim: only false/missing -> true
            if self.state.get(args[0]) is not True:
                rows = [{"alert_id": args[0]}]
            self.state[args[0]] = True
        elif "INSERT INTO alert_state" in sql:
            self.state[args[0]] = False
        elif "UPDATE alert_state SET is_true = FALSE" in sql:
            self.state[args[0]] = False
        elif "FROM alert_deliveries" in sql:          # (alert_id, cooldown minutes)
            rows = [(1,)] if args[0] in self.recently_sent and args[1] > 0 else []
        elif "FROM inventory" in sql:
            rows = [(self.values["stock"],)]
        elif "FROM bank_ledger" in sql:
            rows = [(self.values["balance"],)]
        elif "SELECT unit FROM products" in sql:
            rows = [{"unit": "pcs"}]
        elif "SELECT name FROM products" in sql:
            rows = [{"name": "Maggi"}]
        return type("R", (), {"fetchone": lambda s: rows[0] if rows else None, "fetchall": lambda s: rows})()


@pytest.fixture
def fake(monkeypatch):
    alerts = [
        {"alert_id": "a-stock", "business": "M1",
         "rule": {"alert_type": "threshold", "metric": "stock", "entity": "maggi", "operator": "lt", "value": 20}},
        {"alert_id": "a-bal", "business": "M1",
         "rule": {"alert_type": "threshold", "metric": "balance", "entity": None, "operator": "lt", "value": 10000}},
    ]
    db = FakeDB(alerts, {"stock": 25, "balance": 50000})
    fired = []
    monkeypatch.setattr(threshold, "get_conn", lambda **kw: db)
    monkeypatch.setattr(threshold, "resolve_entity", lambda m, e: {"maggi": "K1"}.get(e))
    import workflows.alerts.notify as notify
    monkeypatch.setattr(notify, "fire_alert", lambda aid, text, send=None: fired.append((aid, text)) or 1)
    return db, fired


def test_fires_once_when_condition_becomes_true(fake):
    db, fired = fake
    row = {"merchant_id": "M1", "sku": "K1"}
    assert threshold.on_change("inventory", None, row) == []          # 25: not below 20
    db.values["stock"] = 15
    out = threshold.on_change("inventory", None, row)                 # crosses: fires
    assert [o["alert_id"] for o in out] == ["a-stock"]
    assert fired[-1][1] == "Maggi stock is now 15 pcs (you asked to know when it is below 20 pcs)."
    db.values["stock"] = 12
    assert threshold.on_change("inventory", None, row) == []          # still below: no repeat
    db.values["stock"] = 30
    threshold.on_change("inventory", None, row)                       # recovers
    db.values["stock"] = 5
    assert len(threshold.on_change("inventory", None, row)) == 1      # crosses again: fires again


def test_change_to_other_item_or_table_does_not_touch_alert(fake):
    db, fired = fake
    db.values["stock"] = 1
    assert threshold.on_change("inventory", None, {"merchant_id": "M1", "sku": "OTHER"}) == []
    assert threshold.on_change("purchases", None, {"merchant_id": "M1"}) == []      # not an alert table
    assert threshold.on_change("inventory", None, {"merchant_id": "M2", "sku": "K1"}) == []
    assert fired == []


def test_business_level_metric(fake):
    db, fired = fake
    db.values["balance"] = 8000
    out = threshold.on_change("bank_ledger", None, {"merchant_id": "M1", "amount": "-42000"})
    assert [o["alert_id"] for o in out] == ["a-bal"]
    assert fired[-1][1] == "Bank balance is now ₹8,000 (you asked to know when it is below ₹10,000)."


def test_failed_send_releases_the_claim_so_a_retry_can_fire(fake, monkeypatch):
    db, fired = fake
    import workflows.alerts.notify as notify
    monkeypatch.setattr(notify, "fire_alert", lambda *a, **k: (_ for _ in ()).throw(ConnectionError("vonage down")))
    db.values["stock"] = 15
    with pytest.raises(ConnectionError):
        threshold.on_change("inventory", None, {"merchant_id": "M1", "sku": "K1"})
    assert db.state["a-stock"] is False          # released
    monkeypatch.setattr(notify, "fire_alert", lambda aid, text, send=None: fired.append((aid, text)) or 1)
    assert len(threshold.on_change("inventory", None, {"merchant_id": "M1", "sku": "K1"})) == 1


def test_second_crossing_within_24h_is_not_sent(fake):
    db, fired = fake
    row = {"merchant_id": "M1", "sku": "K1"}
    assert _rule(metric="stock").cooldown_minutes == 1440                   # default: once a day
    db.values["stock"] = 15
    assert len(threshold.on_change("inventory", None, row)) == 1            # 15 < 20: alert sent
    db.recently_sent.add("a-stock")                                         # ...and it was sent < 24 h ago
    db.values["stock"] = 25
    threshold.on_change("inventory", None, row)                             # back above 20
    db.values["stock"] = 10
    assert threshold.on_change("inventory", None, row) == []                # below again within 24 h: quiet
    db.recently_sent.clear()                                                # 24 h later
    db.values["stock"] = 30
    threshold.on_change("inventory", None, row)
    db.values["stock"] = 5
    assert len(threshold.on_change("inventory", None, row)) == 1            # new crossing: sent again


def test_item_problem_asks_when_the_shop_does_not_sell_the_item(monkeypatch):
    from workflows.alerts.extractor import item_problem
    import workflows.inventory.catalog as catalog
    monkeypatch.setattr(catalog, "load_catalog", lambda m: {"B004": object()} if m == "M1" else {})
    monkeypatch.setattr(threshold, "resolve_entity", lambda m, e: {"milk bread": "B004"}.get(e))
    assert item_problem(_rule(metric="stock", entity="milk bread"), "M1") is None
    assert "couldn't find \"football\"" in item_problem(_rule(metric="stock", entity="football"), "M1")
    assert item_problem(_rule(metric="balance"), "M1") is None                       # not an item metric
    assert item_problem(_rule(metric="stock", entity="football"), "DEV1") is None    # no catalogue: not checked


def test_backlog_is_judged_event_by_event_not_by_final_value(fake):
    """After an outage both a recovery and a new dip sit in Kafka. With the event's own value the recovery is
    seen, so the dip fires; reading the DB (already at the final value) would have hidden it."""
    db, fired = fake
    db.values["balance"] = 8000                                        # DB already at the FINAL value
    threshold.on_change("bank_ledger", None, {"merchant_id": "M1", "balance_after": "8000"})   # fires
    n = len(fired)
    threshold.on_change("bank_ledger", None, {"merchant_id": "M1", "balance_after": "13000"})  # recovered
    out = threshold.on_change("bank_ledger", None, {"merchant_id": "M1", "balance_after": "8000"})
    assert [o["value"] for o in out] == [8000.0] and len(fired) == n + 1


def test_event_value_ignores_rows_about_another_item():
    from workflows.alerts.metrics import metric
    assert threshold.event_value(metric("stock"), {"sku": "K1", "qty_on_hand": "4.000"}, "K1") == 4.0
    assert threshold.event_value(metric("stock"), {"sku": "K2", "qty_on_hand": "4.000"}, "K1") is None
    assert threshold.event_value(metric("sales"), {"total": "500"}, None) is None      # total: needs the DB
