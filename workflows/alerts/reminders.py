"""Daily "still below" reminders for threshold alerts.

A threshold alert fires once when its condition becomes true (workflows/alerts/threshold.py). If it then
STAYS true - Maggi sits at 12 for three days - no change crosses the line again, so nothing would be sent.
This job closes that gap:

    every REMINDER_CHECK_S (15 min), for each active threshold alert that is currently true (alert_state):
      - nothing was sent, and no reminder was tried, within the rule's cooldown_minutes (default 24 h)
      - re-read the live value; if it recovered, mark the alert false and send nothing
      - otherwise send "Still below your limit: Maggi stock is 12 pcs (limit 20) ..." with fire_alert
        (same recipients, STOP works)

Safe to run in several processes: each alert's alert_state row is locked FOR UPDATE SKIP LOCKED for the
check + send, so a second runner skips it and a CDC event for the same alert waits until it is done.
`reminded_at` is set even if WhatsApp refuses the message, so a bad number is retried daily, not every 15 min.
cooldown_minutes = 0 means "no repeat limit" for crossings and no reminders (they would come every 15 min).

    python -m workflows.alerts.reminders          # standalone loop
    python -m workflows.alerts.reminders --once   # one pass (e.g. from cron)

Also started in the background by `python -m workflows.alerts.cdc` and by the WhatsApp bridge.
"""
from __future__ import annotations

import os
import sys
import threading
import time
from typing import Callable, Optional

from db import get_conn
from workflows.alerts import threshold
from workflows.alerts.metrics import metric

CHECK_S = int(os.environ.get("REMINDER_CHECK_S", "900"))

DUE_SQL = """
SELECT s.alert_id, a.business_id, a.rule
FROM alert_state s JOIN alerts a USING (alert_id)
WHERE s.is_true AND a.is_active AND a.alert_type = 'threshold'
  AND coalesce((a.rule->>'cooldown_minutes')::int, 1440) > 0
  AND (s.reminded_at IS NULL
       OR s.reminded_at < now() - make_interval(mins => coalesce((a.rule->>'cooldown_minutes')::int, 1440)))
  AND NOT EXISTS (SELECT 1 FROM alert_deliveries d WHERE d.alert_id = a.alert_id
                  AND d.sent_at > now() - make_interval(mins => coalesce((a.rule->>'cooldown_minutes')::int, 1440)))
"""


def run_once(send: Optional[Callable[[str, str], bool]] = None) -> list[dict]:
    """One pass over due alerts. Returns the reminders sent."""
    from workflows.alerts.models import ThresholdRule
    from workflows.alerts.notify import fire_alert

    out = []
    with get_conn() as conn:
        due = conn.execute(DUE_SQL).fetchall()
        conn.commit()
        for a in due:
            try:
                with conn.transaction():
                    locked = conn.execute(
                        "SELECT 1 FROM alert_state WHERE alert_id = %s AND is_true FOR UPDATE SKIP LOCKED",
                        (a["alert_id"],)).fetchone()
                    if not locked:
                        continue                    # another runner has it, or a CDC event just reset it
                    rule = ThresholdRule.model_validate(a["rule"])
                    mt = metric(rule.metric)
                    sku = threshold.target_sku(mt, rule, a["business_id"]) if mt else threshold.SKIP
                    if sku is threshold.SKIP:
                        continue
                    value = mt.value(conn, a["business_id"], sku)
                    if value is None:
                        continue
                    if not threshold.OPS[rule.operator.value](value, rule.value):
                        conn.execute("UPDATE alert_state SET is_true = FALSE, last_value = %s, checked_at = now() "
                                     "WHERE alert_id = %s", (value, a["alert_id"]))
                        continue                    # recovered without a change event reaching us
                    conn.execute("UPDATE alert_state SET reminded_at = now(), last_value = %s, checked_at = now() "
                                 "WHERE alert_id = %s", (value, a["alert_id"]))
                    text = threshold.message(conn, mt, rule, a["business_id"], sku, value, still=True)
                    n = fire_alert(a["alert_id"], text, send=send or threshold._default_send(
                        a["business_id"], sku, f"reminder:{mt.name}"))
                    out.append({"kind": "reminder", "metric": mt.name, "alert_id": a["alert_id"], "sku": sku,
                                "value": value, "sent": n, "text": text})
            except Exception as e:                  # rolled back: reminded_at unchanged, tried again next pass
                print(f"[reminders] {a['alert_id']}: {e!r}", flush=True)
    return out


def run_forever(interval_s: int = CHECK_S) -> None:
    while True:
        try:
            for r in run_once():
                print(f"[reminder] {r}", flush=True)
        except Exception as e:                      # e.g. database restarting
            print(f"[reminders] pass failed: {e!r}", flush=True)
        time.sleep(interval_s)


def start_background(interval_s: int = CHECK_S) -> threading.Thread:
    t = threading.Thread(target=run_forever, args=(interval_s,), name="alert-reminders", daemon=True)
    t.start()
    return t


if __name__ == "__main__":
    if "--once" in sys.argv:
        for r in run_once():
            print(r)
    else:
        print(f"alert reminders: checking every {CHECK_S}s", flush=True)
        run_forever()
