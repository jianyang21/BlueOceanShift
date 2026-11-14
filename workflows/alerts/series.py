"""Daily history for advisory alerts.

    history(conn, mt, business_id, sku, first, today) -> {day: value}

This is the only code that knows where advisory history comes from; detectors just get the numbers.

  * Flow metrics (sales, collections, failed payments) are computed straight from the bills / UPI payments
    each time: one grouped query per watched series, on indexed columns. Nothing is stored, so editing or
    back-dating a bill needs no extra step.
  * Level metrics (stock) can't be read back in time, so each night's reading is kept in daily_metrics.
    A reading never goes stale, so it needs no upkeep either. The table creates itself on first use.

If raw queries ever get too slow, caching belongs here (behind history()) and nothing else changes.
"""
from __future__ import annotations

import logging
import os
from collections import defaultdict
from datetime import date, timedelta
from typing import Optional

from db import get_conn
from workflows.alerts.advisory_metrics import METRICS, SeriesMetric, metric

log = logging.getLogger(__name__)

ALL = ""                 # entity key of a whole-business series (level metrics are per item, so rarely used)
TZ_NAME = os.getenv("ALERT_TZ", "Asia/Kolkata")

_TABLE = """
CREATE TABLE IF NOT EXISTS daily_metrics (
    business_id    VARCHAR(64)    NOT NULL REFERENCES businesses(business_id) ON DELETE CASCADE,
    metric         VARCHAR(32)    NOT NULL,
    entity         VARCHAR(64)    NOT NULL DEFAULT '',
    day            DATE           NOT NULL,
    value          NUMERIC(14,3)  NOT NULL,
    updated_at     TIMESTAMPTZ    NOT NULL DEFAULT NOW(),
    PRIMARY KEY (business_id, metric, entity, day)
)"""
_table_ready = False


def connect():
    """Autocommit connection whose session time zone is the shop's, so timestamptz::date is the shop's day.
    Creates the readings table the first time a process needs it (no migration step)."""
    global _table_ready
    conn = get_conn(autocommit=True)
    conn.execute("SELECT set_config('TimeZone', %s, false)", (TZ_NAME,))
    if not _table_ready:
        conn.execute(_TABLE)
        _table_ready = True
    return conn


def available(conn, mt: SeriesMetric) -> bool:
    """False when the metric's source table isn't in this database (e.g. no shop data loaded)."""
    return conn.execute("SELECT to_regclass(%s) IS NOT NULL AS ok", (f"public.{mt.source}",)).fetchone()["ok"]


def _days(first: date, last: date):
    d = first
    while d <= last:
        yield d
        d += timedelta(days=1)


def _store(conn, business_id: str, mt: SeriesMetric, sku: Optional[str], day: date, value: float) -> None:
    conn.execute(
        """INSERT INTO daily_metrics (business_id, metric, entity, day, value) VALUES (%s, %s, %s, %s, %s)
           ON CONFLICT (business_id, metric, entity, day) DO UPDATE SET value = EXCLUDED.value, updated_at = now()""",
        (business_id, mt.name, sku or ALL, day, value))


def history(conn, mt: SeriesMetric, business_id: str, sku: Optional[str], first: date, today: date) -> dict:
    """{day: value} from `first` to `today`. Days with no reading (level metrics) are absent."""
    if mt.kind == "flow":
        got = mt.days(conn, business_id, sku, first, today)
        return {d: got.get(d, 0.0) for d in _days(first, today)}             # no rows that day = 0
    rows = conn.execute(
        """SELECT day, value FROM daily_metrics
           WHERE business_id = %s AND metric = %s AND entity = %s AND day BETWEEN %s AND %s""",
        (business_id, mt.name, sku or ALL, first, today)).fetchall()
    have = {r["day"]: float(r["value"]) for r in rows}
    value = mt.reading(conn, business_id, [sku]).get(sku)
    if value is not None:
        _store(conn, business_id, mt, sku, today, value)
        have[today] = value
    return have


def watched(conn, business_id: Optional[str] = None) -> dict:
    """{(business_id, metric name): {sku or None}} for every active advisory alert (items resolved to skus)."""
    from workflows.alerts.threshold import resolve_entity

    rows = conn.execute(
        """SELECT DISTINCT business_id, lower(trim(rule->>'metric')) AS metric, lower(trim(rule->>'entity')) AS entity
           FROM alerts WHERE is_active AND alert_type = 'advisory'
             AND (%(b)s::text IS NULL OR business_id = %(b)s)""", {"b": business_id}).fetchall()
    out: dict = defaultdict(set)
    for r in rows:
        mt = metric(r["metric"])
        if mt is None:
            continue
        sku = resolve_entity(r["business_id"], r["entity"]) if r["entity"] and mt.entity != "none" else None
        if sku is None and mt.entity == "required":
            continue
        out[(r["business_id"], mt.name)].add(sku)
    return out


def snapshot_levels(conn, today: date, business_id: Optional[str] = None) -> int:
    """Store today's reading of every watched level series (stock). Idempotent; returns how many were stored.
    Run once a night so weekly-evaluated alerts still get a reading for every day."""
    levels = {mt.name: mt for mt in METRICS if mt.kind == "level"}
    stored = 0
    for (b, name), skus in watched(conn, business_id).items():
        mt = levels.get(name)
        if mt is None or not available(conn, mt):
            continue
        for sku, value in mt.reading(conn, b, sorted(s for s in skus if s)).items():
            _store(conn, b, mt, sku, today, value)
            stored += 1
    return stored
