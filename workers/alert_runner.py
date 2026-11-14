"""
The alert runner: makes saved alerts actually fire (bug 4 is fixed separately in workflows/alerts/notify.py).

    python -m workers.alert_runner           # a plain loop: one tick a minute
    python -m workers.alert_runner --once    # a single tick

Each tick(now):
  * Scheduled   - alerts whose next_run_at <= now fire; "once" ones are then switched off, the others
                  move to their next cron time. Reports on sales/collections use the finance queries;
                  reminders send their subject.
  * Threshold   - finance metrics (sales, collections, failed payments), for today so far:
                  gt/gte/eq fire as soon as the value crosses (at most once a day: daily totals only go up);
                  lt/lte ("daily sales drop below 5000") are checked once a day at ALERT_EOD_TIME.
                  cooldown_minutes is respected via last_fired_at.
                  Inventory metrics use workflows.inventory.metric_value() if it exists, else are skipped.
  * Advisory    - once a day at ADVISORY_TIME (weekly ones every 7 days): due alerts are claimed with
                  SKIP LOCKED (so several runners can share them), their daily history comes from
                  workflows/alerts/series.py (bills / UPI queried directly, stock from nightly readings)
                  and is checked by the pure detectors in
                  workflows/alerts/detectors.py: declining / increasing / anomaly / volatile. Sales = bills;
                  UPI money is "collections". Stock readings are stored every night for watched items.

Every message is built from that alert's own rule and the computed numbers (never invented), and sent
through workflows.alerts.notify.fire_alert, so deliveries and STOP keep working.
"""
from __future__ import annotations

import argparse
import logging
import sys
import os
import time as clock
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Callable, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

import workflows.inventory as inventory
from db import get_conn
from whatsapp.sender import send_text
from workflows.alerts import advisory, series
from workflows.alerts.models import Operator, ScheduledRule, ThresholdRule
from workflows.alerts.notify import fire_alert
from workflows.alerts.schedule import next_run
from workflows.finance import queries
from workflows.finance.handler import answer, counted, payments, rupees
from workflows.finance.models import FinanceQuery

load_dotenv()
log = logging.getLogger(__name__)

TZ = ZoneInfo(os.getenv("ALERT_TZ", "Asia/Kolkata"))
SALES_METRICS = {"sales", "daily sales", "daily_sales", "collections", "collection", "upi collections", "revenue"}
FAILED_METRICS = {"failed_payments", "failed payments", "failed transactions", "failed_transactions"}

Send = Callable[[str, str], bool]
_skipped_once: set[str] = set()  # alert ids we've already logged as "can't evaluate"


@dataclass
class Fired:
    alert_id: str
    text: str
    recipients: int


def _daily_time(name: str, default: str) -> time:
    hh, mm = os.getenv(name, default).split(":")
    return time(int(hh), int(mm))


def _next_daily(at: time, now: datetime) -> datetime:
    """The next time-of-day `at` (IST) that is later than now."""
    candidate = datetime.combine(now.astimezone(TZ).date(), at, tzinfo=TZ)
    return candidate if candidate > now else candidate + timedelta(days=1)


def _skip_once(alert_id: str, why: str) -> None:
    if alert_id not in _skipped_once:
        _skipped_once.add(alert_id)
        log.warning("alert %s skipped: %s", alert_id, why)


def _today_so_far(now: datetime) -> tuple[datetime, datetime]:
    return datetime.combine(now.astimezone(TZ).date(), time.min, tzinfo=TZ), now


def _set(alert_id: str, **cols) -> None:
    """Update a few columns of one alert (fixed column names only)."""
    allowed = {"next_run_at", "last_fired_at", "is_active"}
    assert set(cols) <= allowed
    sets = ", ".join(f"{c} = %({c})s" for c in cols)
    with get_conn() as conn:
        conn.execute(f"UPDATE alerts SET {sets} WHERE alert_id = %(id)s", {**cols, "id": alert_id})


def _fire(row: dict, text: str, now: datetime, send: Send) -> Fired:
    n = fire_alert(row["alert_id"], text, send=send)
    _set(row["alert_id"], last_fired_at=now)
    return Fired(row["alert_id"], text, n)


def _isolated(alert_id: str, work: Callable[[], Optional[Fired]]) -> Optional[Fired]:
    """Run one alert's work. If it fails, log it and carry on, so one bad alert never blocks the others."""
    try:
        return work()
    except Exception:
        log.exception("alert %s failed", alert_id)
        return None


def _active(alert_type: str, business_id: Optional[str]) -> list[dict]:
    with get_conn() as conn:
        return conn.execute(
            """SELECT * FROM alerts WHERE is_active AND alert_type = %(t)s
                 AND (%(b)s::text IS NULL OR business_id = %(b)s) ORDER BY created_at""",
            {"t": alert_type, "b": business_id}).fetchall()


# --------------------------------------------------------------------------- #
# Scheduled
# --------------------------------------------------------------------------- #
def scheduled_text(rule: ScheduledRule, business_id: str, now: datetime) -> str:
    if rule.action == "reminder":
        return f"Reminder: {rule.subject}"
    subject = rule.subject.lower()
    if "sale" in subject or "collect" in subject:
        period, compare_to = {"weekly": ("this_week", "previous_period"),
                              "monthly": ("this_month", "previous_period")}.get(
                                  rule.frequency.value, ("today", "same_day_last_week"))
        return answer(FinanceQuery(metric="compare", period=period, compare_to=compare_to), business_id, now)
    return f"Your scheduled report on {rule.subject}: I don't have the data for this report yet."


def run_scheduled(now: datetime, send: Send, business_id: Optional[str] = None) -> list[Fired]:
    with get_conn() as conn:
        due = conn.execute(
            """SELECT * FROM alerts WHERE is_active AND alert_type = 'scheduled' AND next_run_at <= %(now)s
                 AND (%(b)s::text IS NULL OR business_id = %(b)s) ORDER BY next_run_at""",
            {"now": now, "b": business_id}).fetchall()
    fired = []
    for row in due:
        alert_id = row["alert_id"]
        try:
            rule = ScheduledRule.model_validate(row["rule"])
            following = None if rule.frequency.value == "once" else next_run(rule, now)
        except Exception:
            # A rule we can't read or schedule: pause it (still active, but never due) rather than
            # failing on it every minute.
            log.exception("scheduled alert %s can't be scheduled; pausing it", alert_id)
            _set(alert_id, next_run_at=None)
            continue
        # Move the schedule before firing, so a failure while firing can't leave it due every minute.
        # Missed runs (runner was down) fire once, then move to the next future time. A "once" alert
        # stays active until after it fires, since fire_alert only sends active alerts.
        _set(alert_id, next_run_at=following)
        got = _isolated(alert_id, lambda: _fire(row, scheduled_text(rule, row["business_id"], now), now, send))
        if following is None:
            _set(alert_id, is_active=False)
        if got:
            fired.append(got)
    return fired


# --------------------------------------------------------------------------- #
# Threshold
# --------------------------------------------------------------------------- #
_OPS = {Operator.lt: lambda v, t: v < t, Operator.lte: lambda v, t: v <= t, Operator.gt: lambda v, t: v > t,
        Operator.gte: lambda v, t: v >= t, Operator.eq: lambda v, t: v == t}
_OP_TEXT = {Operator.lt: "below", Operator.lte: "at or below", Operator.gt: "above", Operator.gte: "at or above",
            Operator.eq: "exactly"}


def _finance_value(rule: ThresholdRule, business_id: str, now: datetime) -> Optional[tuple[float, str]]:
    """(value, text) for today so far, or None if this metric isn't one we can compute."""
    start, end = _today_so_far(now)
    if rule.entity:  # item-level ("maggi sales") isn't in UPI data
        return None
    if rule.metric in SALES_METRICS:
        t = queries.sales(business_id, start, end, now)
        return float(t.amount), f"Today's sales so far: {rupees(t.amount)} from {counted(t)}"
    if rule.metric in FAILED_METRICS:
        t = queries.failed_payments(business_id, start, end, now)
        return float(t.count), f"{payments(t.count).capitalize()} failed today ({rupees(t.amount)})"
    return None


def _threshold_text(rule: ThresholdRule, value_text: str) -> str:
    target = rupees(rule.value) if rule.metric in SALES_METRICS else f"{rule.value:g}"
    return f"{value_text}, {_OP_TEXT[rule.operator]} your {target} alert."


def _threshold_one(row: dict, now: datetime, send: Send) -> Optional[Fired]:
    eod = _daily_time("ALERT_EOD_TIME", "21:30")
    today = now.astimezone(TZ).date()
    rule = ThresholdRule.model_validate(row["rule"])
    alert_id, last = row["alert_id"], row["last_fired_at"]
    if last and now - last < timedelta(minutes=rule.cooldown_minutes):
        return None
    falling = rule.operator in (Operator.lt, Operator.lte)
    if falling:  # a daily total "below X" is only meaningful at the end of the day
        if row["next_run_at"] is None:
            _set(alert_id, next_run_at=_next_daily(eod, now))
            return None
        if row["next_run_at"] > now:
            return None
        _set(alert_id, next_run_at=_next_daily(eod, now))
    elif last and last.astimezone(TZ).date() == today:
        return None  # rising daily totals stay crossed: once a day is enough

    if row["domain"] == "inventory":
        metric_value = getattr(inventory, "metric_value", None)
        if metric_value is None:
            _skip_once(alert_id, "workflows.inventory.metric_value() doesn't exist yet")
            return None
        value = metric_value(row["business_id"], rule.entity, rule.metric, now)
        if value is None:
            return None
        value_text = f"{(rule.entity or rule.metric).capitalize()} {rule.metric}: {value:g}"
    else:
        got = _finance_value(rule, row["business_id"], now)
        if got is None:
            _skip_once(alert_id, f"can't compute metric {rule.metric!r} (entity {rule.entity!r}) yet")
            return None
        value, value_text = got
    if _OPS[rule.operator](value, rule.value):
        return _fire(row, _threshold_text(rule, value_text), now, send)
    return None


def run_thresholds(now: datetime, send: Send, business_id: Optional[str] = None) -> list[Fired]:
    fired = []
    for row in _active("threshold", business_id):
        got = _isolated(row["alert_id"], lambda: _threshold_one(row, now, send))
        if got:
            fired.append(got)
    return fired


# --------------------------------------------------------------------------- #
# Advisory (detection lives in workflows/alerts/advisory.py; history in workflows/alerts/series.py)
# --------------------------------------------------------------------------- #
ADVISORY_BATCH = 500
_snapshot_day: Optional[date] = None  # the day this process last stored the nightly stock readings


def _next_advisory(at: time, now: datetime, weekly: bool) -> datetime:
    """The next check after one done now: ADVISORY_TIME the next day, or a week on for weekly ones.
    _next_daily() already moves to the next day, so a week on is 6 more days, not 7."""
    return _next_daily(at, now + timedelta(days=6) if weekly else now)


def _claim_advisories(now: datetime, at: time, business_id: Optional[str]) -> list[dict]:
    """Take up to ADVISORY_BATCH due advisory alerts and move each to its next check in the same statement.
    SKIP LOCKED lets several runners share the work: each alert is claimed by exactly one of them."""
    with get_conn() as conn:
        return conn.execute(
            """UPDATE alerts a
                  SET next_run_at = CASE WHEN a.rule->>'evaluation' = 'weekly' THEN %(weekly)s ELSE %(daily)s END
                WHERE a.alert_id IN (
                      SELECT alert_id FROM alerts
                       WHERE is_active AND alert_type = 'advisory' AND next_run_at <= %(now)s
                         AND (%(b)s::text IS NULL OR business_id = %(b)s)
                       ORDER BY next_run_at LIMIT %(n)s
                       FOR UPDATE SKIP LOCKED)
            RETURNING a.*""",
            {"now": now, "b": business_id, "n": ADVISORY_BATCH, "daily": _next_advisory(at, now, False),
             "weekly": _next_advisory(at, now, True)}).fetchall()


def run_advisories(now: datetime, send: Send, business_id: Optional[str] = None) -> list[Fired]:
    global _snapshot_day
    at = _daily_time("ADVISORY_TIME", "22:00")
    with get_conn() as conn:  # new alerts: first check at the next ADVISORY_TIME
        conn.execute(
            """UPDATE alerts SET next_run_at = %(first)s
                WHERE is_active AND alert_type = 'advisory' AND next_run_at IS NULL
                  AND (%(b)s::text IS NULL OR business_id = %(b)s)""",
            {"first": _next_daily(at, now), "b": business_id})
    today = now.date()
    if now.time() >= at and _snapshot_day != today:
        # one stock reading per watched item per day, also on days a weekly alert isn't checked
        with series.connect() as conn:
            series.snapshot_levels(conn, today, business_id)
        _snapshot_day = today if business_id is None else _snapshot_day
    fired = []
    while rows := _claim_advisories(now, at, business_id):
        for row, text in advisory.evaluate(rows, now):
            got = _isolated(row["alert_id"], lambda: _fire(row, text, now, send))
            if got:
                fired.append(got)
    return fired


# --------------------------------------------------------------------------- #
# Loop
# --------------------------------------------------------------------------- #
def tick(now: Optional[datetime] = None, send: Send = send_text, business_id: Optional[str] = None) -> list[Fired]:
    """Check every kind of alert once (or only one business's). One failing kind never stops the others."""
    now = (now or datetime.now(TZ)).astimezone(TZ)
    fired: list[Fired] = []
    for run in (run_scheduled, run_thresholds, run_advisories):
        try:
            fired += run(now, send, business_id)
        except Exception:
            log.exception("%s failed", run.__name__)
    return fired


def main(argv: Optional[list[str]] = None) -> None:
    ap = argparse.ArgumentParser(description="Fire saved alerts: one tick a minute.")
    ap.add_argument("--once", action="store_true", help="run a single tick and exit")
    ap.add_argument("--business", help="only this business's alerts (e.g. for a demo)")
    args = ap.parse_args(argv)
    sys.stdout.reconfigure(errors="replace")  # a Windows console may not have "₹"; never crash on it
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    while True:
        for f in tick(business_id=args.business):
            print(f"[{datetime.now(TZ):%H:%M:%S}] alert {f.alert_id} -> {f.recipients} recipient(s): {f.text}",
                  flush=True)
        if args.once:
            return
        clock.sleep(60 - datetime.now().second)  # wake at the start of each minute


if __name__ == "__main__":
    main()
