"""Stock alerts: every stock change -> built-in warnings + the merchant's own threshold alerts.

Two kinds of alert are checked on each change of an `inventory` row:

1. Built-in (no setup needed), sent to the owner and the inventory dept_manager(s):
       low           fewer days of stock than the shop's low_stock rule (default 2 days) or below reorder level
       critical      "dangerously low": it runs out BEFORE the supplier can deliver
                     (next order weekday + supplier lead days), so someone must order today
       out_of_stock  0 on the shelf
       recount       a bill sold more than the system had: stock stopped at 0, the shelf count is wrong
       back_in_stock stock arrived for an item customers asked for (open wishlists)
   Sent only when an item gets WORSE, and the same item+level is not repeated within REPEAT_HOURS.

2. Threshold alerts people created with the Alerts workflow ("tell me when Maggi stock goes below 20",
   alerts table, metric=stock). The entity ("maggi") is matched to a product the same way bill lines are.
   Fires when the condition becomes true (not on every change while it stays true), respects the rule's
   cooldown_minutes, and is delivered with workflows.alerts.notify.fire_alert (so STOP works on it).

Where the changes come from (INVENTORY_ALERTS):
    inline (default)  checked right after this workflow writes stock (no extra services)
    cdc               Debezium streams every `inventory` change to Redis; run_cdc() reads it, so stock changed
                      by anything (an ERP sync, a manual SQL fix) is checked too
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import math
import os
import time

from workflows.inventory.catalog import load_catalog, suppliers_of
from workflows.inventory.store import db

MODE = os.environ.get("INVENTORY_ALERTS", "inline")
STREAM, GROUP, OUTBOX = "mb.public.inventory", "inventory-alerts", "wa:outbox"
RANK = {"ok": 0, "low": 1, "critical": 2, "out_of_stock": 3}
REPEAT_HOURS = 12
COVER_TARGET_DAYS = 5           # suggested order lasts this many days after it arrives
STOCK_METRICS = ("stock", "quantity", "qty", "inventory", "units", "count")
ROW_COLS = ("merchant_id", "sku", "qty_on_hand", "unit", "reorder_level", "avg_daily_sales_14d", "days_of_cover",
            "status", "shortfall", "updated_at")


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- delivery

def _send_whatsapp(to: str, text: str) -> bool:
    from whatsapp.sender import send_text
    return send_text(to, text)


SEND = _send_whatsapp       # tests and the demo page swap this


def deliver(to: str, text: str, **meta) -> bool:
    """Send one WhatsApp message, and log it on the Redis list wa:outbox (the demo page shows it)."""
    ok = bool(to) and SEND(to, text)
    try:
        import redis
        redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379/0"), socket_timeout=1).rpush(
            OUTBOX, json.dumps({"to": to, "text": text, "sent": ok, "ts": dt.datetime.now().isoformat(timespec="seconds"),
                                **meta}, ensure_ascii=False, default=str))
    except Exception:  # the log must never block an alert
        pass
    return ok


def stock_team(merchant_id: str) -> list[tuple[str, str]]:
    """(user_id, phone) of the owner(s) and inventory dept_managers, resolved live from memberships."""
    return db().execute(
        """SELECT DISTINCT u.user_id, u.phone FROM memberships m JOIN users u USING (user_id)
           LEFT JOIN departments d ON d.department_id = m.department_id
           WHERE m.business_id=%s AND m.is_active AND u.is_active AND (m.valid_until IS NULL OR m.valid_until > now())
             AND (m.role='owner' OR (m.role='dept_manager' AND d.domain='inventory'))""", (merchant_id,)).fetchall()


# ---------------------------------------------------------------- built-in levels

class Evaluator:
    def __init__(self):
        self._low_days, self._rules_sku = {}, {}

    def low_days(self, m):
        if m not in self._low_days:
            row = db().execute("SELECT params FROM alert_rules WHERE merchant_id=%s AND code='low_stock' AND enabled",
                               (m,)).fetchone()
            self._low_days[m] = float((row[0] if row else {}).get("days_of_cover_below", 2))
        return self._low_days[m]

    def restock(self, m, sku, today=None):
        """-> (days until a delivery can arrive, supplier name, order day, arrival day) or None (made in-house)."""
        p = load_catalog(m).get(sku)
        sup = next((s for s in suppliers_of(m) if p and s["supplier_id"] == p.supplier_id), None)
        if not sup:
            return None
        today = today or dt.date.today()
        days = [int(d) for d in (sup["order_weekdays"] or "").split(",") if d.strip().isdigit()] or list(range(7))
        wait = min((d - today.weekday()) % 7 for d in days)
        lead = int(sup["lead_days"] or 1)
        order_day = today + dt.timedelta(days=wait)
        return wait + lead, sup["name"], order_day, order_day + dt.timedelta(days=lead)

    def level(self, m, row):
        qty, cover = _f(row.get("qty_on_hand")) or 0.0, _f(row.get("days_of_cover"))
        if qty <= 0:
            return "out_of_stock"
        rs = self.restock(m, row["sku"])
        if rs and cover is not None and cover < rs[0]:
            return "critical"
        if row.get("status") == "low" or (cover is not None and cover < self.low_days(m)):
            return "low"
        return "ok"

    def text(self, m, row, level):
        p = load_catalog(m).get(row["sku"])
        name = f"{p.name} ({p.tamil_name})" if p else row["sku"]
        qty, unit = _f(row.get("qty_on_hand")) or 0.0, row.get("unit") or ""
        avg, cover = _f(row.get("avg_daily_sales_14d")) or 0.0, _f(row.get("days_of_cover"))
        if level == "recount":
            return (f"Recount needed: {name}. A bill sold {_f(row['shortfall']):g} {unit} more than the system had, "
                    f"so stock is set to 0. Please count the shelf and reply \"STOCK {row['sku']} <qty>\".")
        cov = f" (about {cover:g} days of sales)" if cover is not None else ""
        head = {"out_of_stock": f"OUT OF STOCK: {name}.",
                "critical": f"Dangerously low: {name} - only {qty:g} {unit} left{cov}.",
                "low": f"Running low: {name} - {qty:g} {unit} left{cov}."}[level]
        rs = self.restock(m, row["sku"])
        if not rs:
            return head + (f" You make this in-house; plan about {math.ceil(avg * COVER_TARGET_DAYS):g} {unit}." if avg else "")
        wait_lead, sup, order_day, arrive = rs
        need = max(0.0, avg * (wait_lead + COVER_TARGET_DAYS) - qty)
        if p and p.pack and p.pack > 1:
            packs = math.ceil(need / p.pack)
            sug = f"{packs} x {p.pack:g} {unit} pack{'s' if packs > 1 else ''}"
        else:
            sug = f"{math.ceil(need):g} {unit}"
        when = "today" if order_day == dt.date.today() else order_day.strftime("%a %d %b")
        tail = f" Order from {sup} {when} -> arrives {arrive:%a %d %b}."
        if level == "critical" and cover is not None and cover < wait_lead:
            tail += " It will run out before then."
        return head + tail + (f" Suggested order: {sug}." if need > 0 else "")

    def send_builtin(self, m, sku, level, qty, text):
        if not text or db().execute("SELECT 1 FROM stock_alerts WHERE merchant_id=%s AND sku=%s AND level=%s AND "
                                    "created_at > now() - make_interval(hours => %s)",
                                    (m, sku, level, REPEAT_HOURS)).fetchone():
            return None
        team = stock_team(m)
        db().execute("INSERT INTO stock_alerts (merchant_id, sku, level, qty, message, sent_to) VALUES (%s,%s,%s,%s,%s,%s)",
                     (m, sku, level, qty, text, ",".join(p for _, p in team)))
        for _, phone in team:
            deliver(phone, text, merchant_id=m, kind=level, sku=sku)
        return {"kind": level, "sku": sku, "to": [p for _, p in team], "text": text}

    def back_in_stock(self, m, sku, row):
        waiting = db().execute("SELECT count(*) FROM wishlists WHERE merchant_id=%s AND sku=%s AND status='open'",
                               (m, sku)).fetchone()[0]
        if not waiting:
            return None
        p = load_catalog(m).get(sku)
        name = f"{p.name} ({p.tamil_name})" if p else sku
        return self.send_builtin(m, sku, "back_in_stock", _f(row.get("qty_on_hand")),
                                 f"{name} is back in stock ({_f(row['qty_on_hand']):g} {row.get('unit') or ''}). "
                                 f"{waiting} customer{'s' if waiting > 1 else ''} asked for it - reply NOTIFY {sku} "
                                 f"to message them.")

    # ------------------------------------------------------------ threshold alerts from the Alerts workflow
    def rule_sku(self, m, entity):
        if (m, entity) not in self._rules_sku:
            from workflows.inventory.bill_flow import resolve_item
            self._rules_sku[(m, entity)] = resolve_item(entity, m)
        return self._rules_sku[(m, entity)]

    def threshold_rules(self, m, sku, before, after) -> list:
        from workflows.alerts.models import ThresholdRule
        rows = db().execute("SELECT alert_id, rule FROM alerts WHERE business_id=%s AND alert_type='threshold' "
                            "AND is_active AND rule->>'metric' = ANY(%s)", (m, list(STOCK_METRICS))).fetchall()
        out = []
        for alert_id, raw in rows:
            rule = ThresholdRule.model_validate(raw)
            if not rule.entity or self.rule_sku(m, rule.entity) != sku:
                continue
            ops = {"lt": float.__lt__, "lte": float.__le__, "gt": float.__gt__, "gte": float.__ge__, "eq": float.__eq__}
            cond = ops[rule.operator.value]
            qa, qb = _f(after.get("qty_on_hand")), _f(before.get("qty_on_hand")) if before else None
            if qa is None or not cond(qa, rule.value) or (qb is not None and cond(qb, rule.value)):
                continue                                        # only when it BECOMES true
            if db().execute("SELECT 1 FROM alert_deliveries WHERE alert_id=%s AND sent_at > now() - make_interval(mins => %s)",
                            (alert_id, rule.cooldown_minutes)).fetchone():
                continue
            out.append((alert_id, rule, qa))
        return out

    def fire_threshold(self, m, sku, after, alert_id, rule, qty):
        from workflows.alerts.notify import fire_alert
        p = load_catalog(m).get(sku)
        word = {"lt": "below", "lte": "at or below", "gt": "above", "gte": "at or above", "eq": "at"}[rule.operator.value]
        text = (f"{p.name if p else sku} stock is now {qty:g} {after.get('unit') or ''} "
                f"(you asked to know when it is {word} {rule.value:g}{' ' + rule.unit if rule.unit else ''}).")
        n = fire_alert(alert_id, text, send=lambda to, t: deliver(to, t, merchant_id=m, kind="threshold", sku=sku))
        return {"kind": "threshold", "alert_id": alert_id, "sku": sku, "sent": n, "text": text}

    # ------------------------------------------------------------ one change
    def handle(self, before: dict | None, after: dict | None) -> list:
        before, after = before or {}, after or {}
        if not after:
            return []
        m, sku = after["merchant_id"], after["sku"]
        out = []
        if (_f(after.get("shortfall")) or 0) > 0 and after.get("updated_at") != before.get("updated_at"):
            out.append(self.send_builtin(m, sku, "recount", 0, self.text(m, after, "recount")))
        lb, la = (self.level(m, before) if before else "ok"), self.level(m, after)
        if RANK[la] > RANK[lb]:
            out.append(self.send_builtin(m, sku, la, _f(after.get("qty_on_hand")), self.text(m, after, la)))
        if (_f(before.get("qty_on_hand")) or 0) <= 0 < (_f(after.get("qty_on_hand")) or 0):
            out.append(self.back_in_stock(m, sku, after))
        for alert_id, rule, qty in self.threshold_rules(m, sku, before, after):
            out.append(self.fire_threshold(m, sku, after, alert_id, rule, qty))
        return [o for o in out if o]


EVALUATOR = Evaluator()


# ---------------------------------------------------------------- inline mode

def _rows(m, skus) -> dict:
    rows = db().execute(f"SELECT {', '.join(ROW_COLS)} FROM inventory WHERE merchant_id=%s AND sku = ANY(%s)",
                        (m, list(skus))).fetchall()
    return {r[1]: dict(zip(ROW_COLS, r)) for r in rows}


@contextlib.contextmanager
def watch(merchant_id: str, skus):
    """Wrap a stock write: in inline mode, compare the rows before/after and alert on what changed."""
    skus = sorted(set(skus))
    if MODE != "inline" or not skus:
        yield
        return
    before = _rows(merchant_id, skus)
    yield
    after = _rows(merchant_id, skus)
    for sku, a in after.items():
        if before.get(sku) != a:
            try:
                EVALUATOR.handle(before.get(sku), a)
            except Exception as e:  # an alert failure must never undo a saved bill
                print(f"[inventory alerts] {sku}: {e!r}", flush=True)


# ---------------------------------------------------------------- cdc mode (Debezium -> Redis stream)

def run_cdc(block_ms: int = 5000, once: bool = False) -> None:
    import redis
    r = redis.Redis.from_url(os.environ.get("REDIS_URL", "redis://localhost:6379/0"), decode_responses=True)
    try:
        r.xgroup_create(STREAM, GROUP, id="$", mkstream=True)
    except redis.ResponseError as e:
        if "BUSYGROUP" not in str(e):
            raise
    while True:
        for _, entries in r.xreadgroup(GROUP, "w1", {STREAM: ">"}, count=50, block=block_ms) or []:
            for eid, fields in entries:
                for v in fields.values():          # Debezium redis sink: {key_json: value_json}
                    try:
                        ev = json.loads(v) if v else {}
                    except ValueError:
                        continue
                    ev = ev.get("payload", ev)
                    try:
                        for msg in EVALUATOR.handle(ev.get("before"), ev.get("after")):
                            print(f"[inventory alert] {msg}", flush=True)
                    except Exception as e:
                        print(f"[inventory alerts] event failed: {e!r}", flush=True)
                r.xack(STREAM, GROUP, eid)
        if once:
            return


if __name__ == "__main__":
    print(f"inventory alerts: reading {STREAM}", flush=True)
    while True:
        try:
            run_cdc()
        except Exception as e:  # e.g. Redis restarted
            print("cdc reader error:", e, flush=True)
            time.sleep(3)
