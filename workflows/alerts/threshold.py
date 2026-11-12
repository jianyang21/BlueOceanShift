"""Threshold alerts: a row changed in a watched table -> which alerts does it touch -> fire the ones that became true.

    from workflows.alerts.threshold import on_change
    on_change("inventory", before_row, after_row)      # called by the Kafka consumer (cdc.py) or inline

For each Metric that lives in `table` (workflows/alerts/metrics.py):
  1. place the row: (merchant_id, sku or None)
  2. load that business's active threshold alerts on the metric (name or alias)
  3. per-item alerts: resolve the alert's entity ("maggi") to a sku; skip if it is another item
  4. read the CURRENT value from the database (CDC events arrive after commit, so the whole transaction is
     visible - e.g. a bill's sale_items are already there when the `sales` event is handled)
  5. compare; fire only on false -> true (alert_state), honour cooldown_minutes, deliver with fire_alert
"""
from __future__ import annotations

import operator
from typing import Callable, Optional

from db import get_conn
from workflows.alerts.metrics import Metric, for_table

OPS = {"lt": operator.lt, "lte": operator.le, "gt": operator.gt, "gte": operator.ge, "eq": operator.eq}
WORDS = {"lt": "below", "lte": "at or below", "gt": "above", "gte": "at or above", "eq": "at"}

_sku_cache: dict[tuple[str, str], Optional[str]] = {}


def resolve_entity(merchant_id: str, entity: str) -> Optional[str]:
    """'maggi' -> sku for this shop (same matcher as bill lines), cached."""
    key = (merchant_id, entity)
    if key not in _sku_cache:
        try:
            from workflows.inventory.bill_flow import resolve_item
            _sku_cache[key] = resolve_item(entity, merchant_id)
        except Exception:                  # shop has no catalogue (e.g. dev seed business)
            _sku_cache[key] = None
    return _sku_cache[key]


def _default_send(merchant_id, sku, kind):
    def send(to, text):
        from workflows.inventory.stock_alerts import deliver   # logs to wa:outbox too
        return deliver(to, text, merchant_id=merchant_id, kind=kind, sku=sku)
    return send


def _item_name(conn, merchant_id, sku) -> str:
    r = conn.execute("SELECT name FROM products WHERE merchant_id=%s AND sku=%s", (merchant_id, sku)).fetchone()
    return r["name"] if r else sku


def message(conn, mt: Metric, rule, merchant_id, sku, value, still: bool = False) -> str:
    unit = rule.unit or mt.unit(conn, merchant_id, sku)
    fmt = (lambda v: f"₹{v:,.2f}".rstrip("0").rstrip(".")) if unit == "₹" else (lambda v: f"{v:g} {unit}".strip())
    what = {"stock": "stock", "price": "selling price", "cost": "cost price", "sales": "sales today",
            "balance": "bank balance"}.get(mt.name, mt.name)
    subject = f"{_item_name(conn, merchant_id, sku)} {what}" if sku else what.capitalize()
    if mt.name == "sales" and sku:
        subject = f"{_item_name(conn, merchant_id, sku)} sold today"
    if still:
        return (f"Still {WORDS[rule.operator.value]} your limit: {subject} is {fmt(value)} "
                f"(limit {fmt(rule.value)}). I'll remind you once a day until it changes.")
    return f"{subject} is now {fmt(value)} (you asked to know when it is {WORDS[rule.operator.value]} {fmt(rule.value)})."


SKIP = object()


def target_sku(mt: Metric, rule, merchant_id):
    """The sku a rule is about, None for business-level, or SKIP when it can't be evaluated."""
    if rule.entity and mt.entity != "none":
        return resolve_entity(merchant_id, rule.entity) or SKIP
    return SKIP if mt.entity == "required" else None


def event_value(mt: Metric, after: Optional[dict], sku: Optional[str]) -> Optional[float]:
    """The value as of THIS change, when the changed row carries it (and is about the alert's item)."""
    if not after or not mt.row_column or after.get(mt.row_column) is None:
        return None
    if sku and after.get("sku") and after["sku"] != sku:
        return None
    try:
        return float(after[mt.row_column])
    except (TypeError, ValueError):
        return None


def _record_false(conn, alert_id, value) -> None:
    conn.execute(
        """INSERT INTO alert_state (alert_id, is_true, last_value, checked_at) VALUES (%s, FALSE, %s, now())
           ON CONFLICT (alert_id) DO UPDATE SET is_true = FALSE, last_value = EXCLUDED.last_value,
                                                checked_at = EXCLUDED.checked_at""", (alert_id, value))


def _claim_true(conn, alert_id, value) -> bool:
    """Atomically flip the alert to true. True only for the ONE caller that made the false -> true change
    (or created the row): concurrent consumers block on the row lock and then see is_true already TRUE."""
    row = conn.execute(
        """INSERT INTO alert_state (alert_id, is_true, last_value, checked_at) VALUES (%s, TRUE, %s, now())
           ON CONFLICT (alert_id) DO UPDATE SET is_true = TRUE, last_value = EXCLUDED.last_value,
                                                checked_at = EXCLUDED.checked_at
           WHERE alert_state.is_true = FALSE
           RETURNING alert_id""", (alert_id, value)).fetchone()
    return row is not None


def _release(conn, alert_id) -> None:
    """Sending failed after the claim: put it back so the retried event can fire it."""
    conn.execute("UPDATE alert_state SET is_true = FALSE WHERE alert_id = %s", (alert_id,))


def _in_cooldown(conn, alert_id, minutes) -> bool:
    return minutes > 0 and conn.execute(
        "SELECT 1 FROM alert_deliveries WHERE alert_id=%s AND sent_at > now() - make_interval(mins => %s)",
        (alert_id, minutes)).fetchone() is not None


def on_change(table: str, before: Optional[dict], after: Optional[dict],
              send: Optional[Callable[[str, str], bool]] = None, use_event_value: bool = True) -> list[dict]:
    """Evaluate every threshold alert that a change to `table` can affect. Returns what was fired.

    use_event_value=False (stale/replayed events): judge by the CURRENT DB value instead, so re-walking old
    history can't re-fire an old crossing."""
    from workflows.alerts.models import ThresholdRule
    from workflows.alerts.notify import fire_alert

    row = after or before
    metrics = for_table(table)
    if not row or not metrics:
        return []
    fired = []
    with get_conn(autocommit=True) as conn:
        for mt in metrics:
            where = mt.locate(conn, table, row)
            if not where:
                continue
            merchant_id, changed_sku = where
            alerts = conn.execute(
                "SELECT alert_id, rule FROM alerts WHERE business_id=%s AND alert_type='threshold' AND is_active "
                "AND lower(trim(rule->>'metric')) = ANY(%s)", (merchant_id, list(mt.names))).fetchall()
            for a in alerts:
                rule = ThresholdRule.model_validate(a["rule"])
                sku = target_sku(mt, rule, merchant_id)
                if sku is SKIP or (sku and changed_sku and sku != changed_sku):
                    continue                        # unknown item / no item, or this change is about another item
                value = event_value(mt, after, sku) if use_event_value else None
                if value is None:
                    value = mt.value(conn, merchant_id, sku)
                if value is None:
                    continue
                if not OPS[rule.operator.value](value, rule.value):
                    _record_false(conn, a["alert_id"], value)
                    continue
                if not _claim_true(conn, a["alert_id"], value):
                    continue                        # already true (or another consumer just claimed it)
                if _in_cooldown(conn, a["alert_id"], rule.cooldown_minutes):
                    continue                        # crossed again too soon: stays true, no message
                try:
                    text = message(conn, mt, rule, merchant_id, sku, value)
                    n = fire_alert(a["alert_id"], text,
                                   send=send or _default_send(merchant_id, sku, f"threshold:{mt.name}"))
                except Exception:
                    _release(conn, a["alert_id"])
                    raise
                fired.append({"kind": "threshold", "metric": mt.name, "alert_id": a["alert_id"], "sku": sku,
                              "value": value, "sent": n, "text": text})
    return fired
